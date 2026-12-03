"""Decision engine: mode resolution, evaluation, ledger writes, and shutdown."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from sigma_kernel.decision import DecisionResult, DecisionSpec, JudgmentContext
from sigma_kernel.ledger import (
    BatchSummary,
    CompositeLedger,
    JudgmentRecord,
    LedgerSink,
    LedgerWriteError,
)
from sigma_kernel.policy import ABSTAIN, is_stand_in
from sigma_kernel.providers import JudgeProvider
from sigma_kernel.queue import JudgeQueue
from sigma_kernel.redact import (
    canonical_json,
    canonical_sha256,
    redact_known_json,
    redact_patterns_json,
    to_json_value,
)
from sigma_kernel.types import (
    Answer,
    BooleanQuestion,
    CancellationToken,
    ChoiceQuestion,
    DecisionMode,
    JSONValue,
    JudgeError,
    JudgeRequest,
    JudgeTierReport,
    JudgeUsage,
    JudgeWarning,
    LatencyClass,
    Question,
    ScoreQuestion,
    SourceKind,
)


class _LinkedCancellationToken:
    """Child token that can be cancelled without cancelling its parent."""

    def __init__(self, parent: CancellationToken | None) -> None:
        self._parent = parent
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def is_cancelled(self) -> bool:
        return self._cancelled or (self._parent is not None and self._parent.is_cancelled())

    def is_parent_cancelled(self) -> bool:
        return self._parent is not None and self._parent.is_cancelled()


@dataclass(slots=True)
class _ItemEval:
    spec_id: str
    spec_version: int
    mode: DecisionMode
    item_outcome: object
    source: SourceKind
    reason: str | None
    has_judged: bool
    judged: object | None
    differs: bool
    answers: dict[str, Answer] | None
    state_digest: str | None
    questions_digest: str | None
    state: JSONValue | None
    questions: JSONValue | None
    warnings: tuple[JudgeWarning, ...]
    tiers: tuple[JudgeTierReport, ...]
    usage: JudgeUsage | None
    provider_id: str | None
    model_id: str | None
    latency_ms: float
    queued_ms: float
    failure: bool
    origin: dict[str, JSONValue] | None
    session_id: str | None
    agent_id: str | None
    parent_id: str | None
    run_id: str | None


@dataclass(slots=True)
class _SoftState:
    outcome: _ItemEval | None = None
    error: BaseException | None = None
    cancelled: bool = False
    caller_timed_out: bool = False


@dataclass(slots=True)
class EngineStats:
    """Observable ledger-write failures."""

    ledger_errors: int = 0
    last_ledger_error: BaseException | None = None


_WaitFor = Callable[[asyncio.Task[_ItemEval], float], Awaitable[_ItemEval]]


class DecisionEngine:
    """Evaluate decision points and append the results to a ledger."""

    def __init__(
        self,
        judge: JudgeProvider,
        *,
        ledger: LedgerSink | None = None,
        default_mode: DecisionMode = "shadow",
        modes: Mapping[str, DecisionMode] | None = None,
        built_in_modes: Mapping[str, DecisionMode] | None = None,
        clock: Callable[[], float] | None = None,
        record_state: bool = False,
        on_ledger_error: Callable[[LedgerSink, BaseException], None] | None = None,
        queue: JudgeQueue | None = None,
        wait_for: _WaitFor | None = None,
    ) -> None:
        self._judge = judge
        self._ledger = ledger
        self._default_mode = default_mode
        self._modes = dict(modes or {})
        self._built_in_modes = dict(built_in_modes or {})
        self._clock = clock or time.monotonic
        self._record_state = record_state
        self._on_ledger_error = on_ledger_error
        self._queue = queue
        self._wait_for_task = wait_for or self._default_wait_for
        self._judges: dict[str, JudgeProvider] = {}
        self._background_tasks: set[asyncio.Task[object]] = set()
        self._stats = EngineStats()
        self._closed = False

    @property
    def stats(self) -> EngineStats:
        """Return the mutable ledger error counters."""
        return self._stats

    @property
    def record_state(self) -> bool:
        """Return whether fully redacted payloads are persisted."""
        return self._record_state

    def set_judge_for(self, spec_id: str, judge: JudgeProvider) -> None:
        """Route one decision point to a dedicated judge."""
        self._judges[spec_id] = judge

    def bind_ledger(self, sink: LedgerSink) -> None:
        """Attach ``sink``, fanning out beside an existing ledger."""
        if self._ledger is None or self._ledger is sink:
            self._ledger = sink
            return
        self._ledger = CompositeLedger([self._ledger, sink])

    def get_mode(self, spec_id: str) -> DecisionMode:
        """Resolve the effective mode. Explicit off default beats built-ins."""
        if spec_id in self._modes:
            return self._modes[spec_id]
        if self._default_mode == "off":
            return "off"
        if spec_id in self._built_in_modes:
            return self._built_in_modes[spec_id]
        return self._default_mode

    async def decide[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        item: InT,
        *,
        context: JudgmentContext,
        signal: CancellationToken | None = None,
        needed_by: float | None = None,
    ) -> DecisionResult[OutT]:
        """Evaluate and record one decision, waiting for both to finish."""
        if self.get_mode(spec.id) == "off":
            return self._off_result(spec, item)
        outcome = await self._evaluate(
            spec,
            item,
            context=context,
            signal=signal,
            needed_by=needed_by,
        )
        late = needed_by is not None and self._clock() > needed_by
        return await self._record(outcome, late=late)

    def decide_shadow_async[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        item: InT,
        *,
        context: JudgmentContext,
        signal: CancellationToken | None = None,
    ) -> DecisionResult[OutT]:
        """Return fallback immediately and record a non-blocking shadow decision."""
        mode = self.get_mode(spec.id)
        if mode == "off":
            return self._off_result(spec, item)
        if not (mode == "shadow" and not spec.acts_in_shadow):
            raise ValueError("decide_shadow_async requires shadow mode without acts_in_shadow")
        if self._closed:
            raise RuntimeError("DecisionEngine is closed")
        try:
            asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError("decide_shadow_async requires a running event loop") from exc
        fallback = spec.fallback(item)

        async def job() -> None:
            if self._closed:
                return
            outcome = await self._evaluate(spec, item, context=context, signal=signal)
            await self._record(outcome, late=False)

        self._track(asyncio.create_task(job()))
        return self._result(
            spec,
            outcome=fallback,
            source="fallback",
            reason="shadow",
            has_judged=False,
            judged=None,
            differs=False,
            mode="shadow",
        )

    async def decide_soft[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        item: InT,
        *,
        context: JudgmentContext,
        wait_ms: int,
        signal: CancellationToken | None = None,
    ) -> DecisionResult[OutT] | None:
        """Wait up to ``wait_ms``. A caller timeout returns None and records ``late``."""
        if wait_ms < 0:
            raise ValueError("wait_ms must be >= 0")
        if self.get_mode(spec.id) == "off":
            return self._off_result(spec, item)
        needed_by = self._clock() + wait_ms / 1000.0
        state = _SoftState()
        done = asyncio.Event()

        async def runner() -> None:
            try:
                outcome = await self._evaluate(
                    spec,
                    item,
                    context=context,
                    signal=signal,
                    needed_by=needed_by,
                )
            except asyncio.CancelledError:
                state.cancelled = True
                done.set()
                raise
            except Exception as exc:
                state.error = exc
                done.set()
                return
            if state.caller_timed_out:
                await self._record(outcome, late=True)
                return
            state.outcome = outcome
            done.set()

        task = asyncio.create_task(runner())
        try:
            await self._wait_event(done, wait_ms / 1000.0)
        except TimeoutError:
            state.caller_timed_out = True
            if self._closed:
                task.cancel()
                await _converge(task)
                return None
            if _parent_cancelled(signal) or _task_is_cancelling():
                task.cancel()
                await _converge(task)
                raise asyncio.CancelledError from None
            if state.outcome is not None:
                await _converge(task)
                captured = state.outcome

                async def record_late() -> None:
                    await self._record(captured, late=True)

                self._track(asyncio.create_task(record_late()))
                return None
            self._track(task)
            return None
        except asyncio.CancelledError:
            task.cancel()
            await _converge(task)
            raise
        await _converge(task)
        if state.cancelled or _parent_cancelled(signal):
            raise asyncio.CancelledError
        if state.error is not None:
            raise state.error
        if state.outcome is None:
            raise RuntimeError("soft decision finished without an outcome")
        return await self._record(state.outcome, late=False)

    async def decide_hard[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        item: InT,
        *,
        context: JudgmentContext,
        wait_ms: int,
        signal: CancellationToken | None = None,
    ) -> DecisionResult[OutT]:
        """Bound evaluation with a child token and write at most one timeout record."""
        if wait_ms < 0:
            raise ValueError("wait_ms must be >= 0")
        if self.get_mode(spec.id) == "off":
            return self._off_result(spec, item)
        child = _LinkedCancellationToken(signal)
        needed_by = self._clock() + wait_ms / 1000.0
        task = asyncio.create_task(
            self._evaluate(
                spec,
                item,
                context=context,
                signal=child,
                needed_by=needed_by,
            )
        )
        try:
            outcome = await self._wait_for_task(task, wait_ms / 1000.0)
        except TimeoutError:
            child.cancel()
            if not task.done():
                task.cancel()
            await _converge(task)
            if _parent_cancelled(signal) or _task_is_cancelling():
                raise asyncio.CancelledError from None
            return await self._record(self._timeout_eval(spec, item, context), late=False)
        except asyncio.CancelledError:
            child.cancel()
            if not task.done():
                task.cancel()
            await _converge(task)
            raise
        if _parent_cancelled(signal):
            raise asyncio.CancelledError
        return await self._record(outcome, late=False)

    async def decide_many[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        inputs: Sequence[InT],
        *,
        context: JudgmentContext,
        concurrency: int = 4,
        signal: CancellationToken | None = None,
        needed_by: float | None = None,
    ) -> list[DecisionResult[OutT]]:
        """Evaluate many inputs in order and write one aggregate record."""
        if self.get_mode(spec.id) == "off" or len(inputs) == 0:
            if len(inputs) == 0:
                return []
            return [self._off_result(spec, item) for item in inputs]
        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def one(item: InT) -> _ItemEval:
            async with semaphore:
                _raise_if_cancelled(signal)
                return await self._evaluate(
                    spec,
                    item,
                    context=context,
                    signal=signal,
                    needed_by=needed_by,
                )

        tasks = [asyncio.create_task(one(item)) for item in inputs]
        try:
            evaluated = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        late = needed_by is not None and self._clock() > needed_by
        return await self._record_batch(spec, list(evaluated), late=late)

    async def drain(self) -> None:
        """Wait until the current background tasks finish without closing."""
        while self._background_tasks:
            pending = set(self._background_tasks)
            if not pending:
                return
            await asyncio.wait(pending)

    async def aclose(self, drain_timeout_s: float = 0.0) -> None:
        """Stop new background work, then cancel anything still running."""
        self._closed = True
        if self._background_tasks and drain_timeout_s > 0:
            await asyncio.wait(set(self._background_tasks), timeout=drain_timeout_s)
        while self._background_tasks:
            current = list(self._background_tasks)
            for task in current:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*current, return_exceptions=True)
            for task in current:
                self._background_tasks.discard(task)

    async def _evaluate[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        item: InT,
        *,
        context: JudgmentContext,
        signal: CancellationToken | None,
        needed_by: float | None = None,
    ) -> _ItemEval:
        mode = self.get_mode(spec.id)
        applies = mode == "active" or (mode == "shadow" and spec.acts_in_shadow)
        _raise_if_cancelled(signal)
        try:
            origin = _freeze_origin(context.origin)
            raw_state = spec.build_state(item)
            questions = spec.resolve_questions(item)
            state_p1 = redact_patterns_json(to_json_value(raw_state))
            questions_p1 = redact_patterns_json(to_json_value(list(questions)))
            state_digest = canonical_sha256(state_p1)
            questions_digest = canonical_sha256(questions_p1)
            state_p2 = redact_known_json(state_p1)
            questions_p2 = redact_known_json(questions_p1)
            redacted_questions = _redacted_questions(questions, questions_p2)
        except asyncio.CancelledError:
            raise
        except Exception:
            return self._failed(
                spec,
                item,
                context,
                mode=mode,
                reason="error:bad_request",
                failure=True,
            )
        request = JudgeRequest(
            spec_id=spec.id,
            spec_version=spec.version,
            state=state_p2,
            questions=redacted_questions,
            state_digest=state_digest,
            questions_digest=questions_digest,
            capabilities=spec.capabilities,
        )
        persisted_state = state_p2 if self._record_state else None
        persisted_questions = questions_p2 if self._record_state else None
        started = self._clock()
        queued_ms = 0.0
        entered = False
        judge = self._judges.get(spec.id, self._judge)
        latency: LatencyClass = spec.latency if applies else "background"
        try:
            if self._queue is not None:
                payload_size = len(canonical_json(state_p2))
                queued_ms = await self._queue.enter(
                    latency=latency,
                    payload_size=payload_size,
                    needed_by=needed_by,
                    signal=signal,
                )
                entered = True
            _raise_if_cancelled(signal)
            try:
                response = await judge.judge(request, signal=signal)
            except asyncio.CancelledError:
                raise
            except JudgeError as exc:
                return self._failed(
                    spec,
                    item,
                    context,
                    mode=mode,
                    reason=f"error:{exc.kind}",
                    failure=True,
                    state_digest=state_digest,
                    questions_digest=questions_digest,
                    state=persisted_state,
                    questions=persisted_questions,
                    queued_ms=queued_ms,
                    latency_ms=_elapsed_ms(self._clock, started),
                    origin=origin,
                )
            except Exception:
                return self._failed(
                    spec,
                    item,
                    context,
                    mode=mode,
                    reason="error:provider_error",
                    failure=True,
                    state_digest=state_digest,
                    questions_digest=questions_digest,
                    state=persisted_state,
                    questions=persisted_questions,
                    queued_ms=queued_ms,
                    latency_ms=_elapsed_ms(self._clock, started),
                    origin=origin,
                )
        finally:
            if entered and self._queue is not None:
                self._queue.leave()
        _raise_if_cancelled(signal)
        try:
            decided = spec.policy(response.answers, item)
        except asyncio.CancelledError:
            raise
        except Exception:
            return self._failed(
                spec,
                item,
                context,
                mode=mode,
                reason="error:policy_error",
                failure=True,
                state_digest=state_digest,
                questions_digest=questions_digest,
                state=persisted_state,
                questions=persisted_questions,
                queued_ms=queued_ms,
                latency_ms=_elapsed_ms(self._clock, started),
                origin=origin,
                answers=response.answers,
                warnings=response.warnings,
                tiers=response.tiers,
                usage=response.usage,
                provider_id=response.provider_id,
                model_id=response.model_id,
            )
        fallback = spec.fallback(item)
        if decided is ABSTAIN:
            has_judged = False
            judged: object | None = None
            failure_reason: str | None = "abstain"
        else:
            has_judged = True
            judged = decided
            failure_reason = None
        source, reason = _resolve_source(
            answers=response.answers,
            applies=applies,
            has_judged=has_judged,
            mode=mode,
            failure_reason=failure_reason,
        )
        differs = False
        if has_judged:
            try:
                differs = canonical_json(judged) != canonical_json(fallback)
            except Exception:
                return self._failed(
                    spec,
                    item,
                    context,
                    mode=mode,
                    reason="error:policy_error",
                    failure=True,
                    state_digest=state_digest,
                    questions_digest=questions_digest,
                    state=persisted_state,
                    questions=persisted_questions,
                    queued_ms=queued_ms,
                    latency_ms=_elapsed_ms(self._clock, started),
                    origin=origin,
                )
        outcome_value: object = judged if applies and has_judged else fallback
        return _ItemEval(
            spec_id=spec.id,
            spec_version=spec.version,
            mode=mode,
            item_outcome=outcome_value,
            source=source,
            reason=reason,
            has_judged=has_judged,
            judged=judged,
            differs=differs,
            answers=dict(response.answers),
            state_digest=state_digest,
            questions_digest=questions_digest,
            state=persisted_state,
            questions=persisted_questions,
            warnings=response.warnings,
            tiers=response.tiers,
            usage=response.usage,
            provider_id=response.provider_id,
            model_id=response.model_id,
            latency_ms=_elapsed_ms(self._clock, started),
            queued_ms=queued_ms,
            failure=False,
            origin=origin,
            session_id=context.session_id,
            agent_id=context.agent_id,
            parent_id=context.parent_id,
            run_id=context.run_id,
        )

    async def _record[OutT](self, outcome: _ItemEval, *, late: bool) -> DecisionResult[OutT]:
        record = _decision_record(outcome, late=late)
        warnings = list(outcome.warnings)
        warnings.extend(await self._write(record))
        return _result_from_eval(outcome, warnings=tuple(warnings), late=late, ledger_id=record.id)

    async def _record_batch[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        items: list[_ItemEval],
        *,
        late: bool,
    ) -> list[DecisionResult[OutT]]:
        size = len(items)
        failures = sum(1 for item in items if item.failure)
        differs_count = sum(1 for item in items if item.differs)
        applies = bool(items) and (
            items[0].mode == "active" or (items[0].mode == "shadow" and spec.acts_in_shadow)
        )
        if failures == size and size > 0:
            reason: str | None = "error:all"
            source: SourceKind = "fallback"
        elif all(not item.has_judged for item in items):
            reason = "abstain"
            source = "fallback"
        elif not applies:
            reason = "shadow"
            source = "fallback"
        else:
            reason = None
            judged_items = [item for item in items if item.has_judged]
            if judged_items and all(item.source == "rule" for item in judged_items):
                source = "rule"
            else:
                source = "judge"
        keep = size <= 8
        first = items[0]
        record = JudgmentRecord(
            session_id=first.session_id,
            agent_id=first.agent_id,
            parent_id=first.parent_id,
            run_id=first.run_id,
            origin=first.origin,
            spec_id=spec.id,
            spec_version=spec.version,
            mode=first.mode,
            provider_id=_shared_provider(items),
            model_id=_shared_model(items),
            outcome=[to_json_value(item.item_outcome) for item in items],
            source=source,
            reason=reason,
            has_judged=any(item.has_judged for item in items),
            judged=[to_json_value(item.judged) if item.has_judged else None for item in items],
            differs=differs_count > 0,
            latency_ms=max(item.latency_ms for item in items),
            queued_ms=sum(item.queued_ms for item in items),
            late=late,
            warnings=tuple(warning for item in items for warning in item.warnings),
            batch=BatchSummary(
                size=size,
                failures=failures,
                differs=differs_count,
                state_digests=[item.state_digest for item in items] if keep else None,
                questions_digests=[item.questions_digest for item in items] if keep else None,
                answers=[item.answers for item in items] if keep else None,
                states=[item.state if item.state is not None else None for item in items]
                if keep and self._record_state
                else None,
                questions=[item.questions if item.questions is not None else None for item in items]
                if keep and self._record_state
                else None,
            ),
        )
        write_warnings = await self._write(record)
        results: list[DecisionResult[OutT]] = []
        for item in items:
            results.append(
                _result_from_eval(
                    item,
                    warnings=item.warnings + tuple(write_warnings),
                    late=late,
                    ledger_id=record.id,
                )
            )
        return results

    async def _write(self, record: JudgmentRecord) -> list[JudgeWarning]:
        if self._ledger is None:
            return []
        try:
            await self._ledger.write(record)
        except LedgerWriteError as exc:
            warnings: list[JudgeWarning] = []
            for sink, error in exc.failures:
                self._note_ledger_error(sink, error)
                warnings.append(JudgeWarning(type="ledger_write_failed", message=str(error)))
            return warnings
        except Exception as exc:
            self._note_ledger_error(self._ledger, exc)
            return [JudgeWarning(type="ledger_write_failed", message=str(exc))]
        return []

    def _note_ledger_error(self, sink: LedgerSink, error: BaseException) -> None:
        self._stats.ledger_errors += 1
        self._stats.last_ledger_error = error
        if self._on_ledger_error is None:
            return
        try:
            self._on_ledger_error(sink, error)
        except Exception:
            return

    def _failed[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        item: InT,
        context: JudgmentContext,
        *,
        mode: DecisionMode,
        reason: str,
        failure: bool,
        state_digest: str | None = None,
        questions_digest: str | None = None,
        state: JSONValue | None = None,
        questions: JSONValue | None = None,
        queued_ms: float = 0.0,
        latency_ms: float = 0.0,
        origin: dict[str, JSONValue] | None = None,
        answers: dict[str, Answer] | None = None,
        warnings: tuple[JudgeWarning, ...] = (),
        tiers: tuple[JudgeTierReport, ...] = (),
        usage: JudgeUsage | None = None,
        provider_id: str | None = None,
        model_id: str | None = None,
    ) -> _ItemEval:
        fallback = spec.fallback(item)
        frozen = origin
        if frozen is None:
            try:
                frozen = _freeze_origin(context.origin)
            except Exception:
                frozen = None
        return _ItemEval(
            spec_id=spec.id,
            spec_version=spec.version,
            mode=mode,
            item_outcome=fallback,
            source="fallback",
            reason=reason,
            has_judged=False,
            judged=None,
            differs=False,
            answers=None if reason == "error:bad_request" else answers,
            state_digest=None if reason == "error:bad_request" else state_digest,
            questions_digest=None if reason == "error:bad_request" else questions_digest,
            state=None if reason == "error:bad_request" else state,
            questions=None if reason == "error:bad_request" else questions,
            warnings=warnings,
            tiers=tiers,
            usage=usage,
            provider_id=provider_id,
            model_id=model_id,
            latency_ms=latency_ms,
            queued_ms=queued_ms,
            failure=failure,
            origin=frozen,
            session_id=context.session_id,
            agent_id=context.agent_id,
            parent_id=context.parent_id,
            run_id=context.run_id,
        )

    def _timeout_eval[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        item: InT,
        context: JudgmentContext,
    ) -> _ItemEval:
        return self._failed(
            spec,
            item,
            context,
            mode=self.get_mode(spec.id),
            reason="error:timeout",
            failure=True,
        )

    def _off_result[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        item: InT,
    ) -> DecisionResult[OutT]:
        return self._result(
            spec,
            outcome=spec.fallback(item),
            source="fallback",
            reason="off",
            has_judged=False,
            judged=None,
            differs=False,
            mode="off",
        )

    def _result[InT, OutT](
        self,
        spec: DecisionSpec[InT, OutT],
        *,
        outcome: OutT,
        source: SourceKind,
        reason: str | None,
        has_judged: bool,
        judged: OutT | None,
        differs: bool,
        mode: DecisionMode,
    ) -> DecisionResult[OutT]:
        return DecisionResult(
            outcome=outcome,
            source=source,
            reason=reason,
            has_judged=has_judged,
            judged=judged,
            differs=differs,
            mode=mode,
            spec_id=spec.id,
        )

    def _track(self, task: asyncio.Task[object]) -> None:
        if self._closed:
            task.cancel()
            return
        self._background_tasks.add(task)
        task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task[object]) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        try:
            task.exception()
        except asyncio.CancelledError:
            return

    async def _default_wait_for(self, task: asyncio.Task[_ItemEval], timeout_s: float) -> _ItemEval:
        if timeout_s <= 0:
            await asyncio.sleep(0)
            if task.done():
                return task.result()
            raise TimeoutError
        return await asyncio.wait_for(task, timeout_s)

    async def _wait_event(self, event: asyncio.Event, timeout_s: float) -> None:
        if event.is_set():
            return
        if timeout_s <= 0:
            await asyncio.sleep(0)
            if event.is_set():
                return
            raise TimeoutError
        await asyncio.wait_for(event.wait(), timeout_s)


def _decision_record(outcome: _ItemEval, *, late: bool) -> JudgmentRecord:
    judged: JSONValue = None
    if outcome.has_judged:
        judged = to_json_value(outcome.judged)
    return JudgmentRecord(
        session_id=outcome.session_id,
        agent_id=outcome.agent_id,
        parent_id=outcome.parent_id,
        run_id=outcome.run_id,
        origin=outcome.origin,
        spec_id=outcome.spec_id,
        spec_version=outcome.spec_version,
        mode=outcome.mode,
        provider_id=outcome.provider_id,
        model_id=outcome.model_id,
        outcome=to_json_value(outcome.item_outcome),
        source=outcome.source,
        reason=outcome.reason,
        has_judged=outcome.has_judged,
        judged=judged,
        differs=outcome.differs,
        answers=outcome.answers,
        state_digest=outcome.state_digest,
        questions_digest=outcome.questions_digest,
        state=outcome.state,
        questions=outcome.questions,
        latency_ms=outcome.latency_ms,
        queued_ms=outcome.queued_ms,
        late=late,
        usage=outcome.usage,
        warnings=outcome.warnings,
        tiers=outcome.tiers,
    )


def _result_from_eval[OutT](
    outcome: _ItemEval,
    *,
    warnings: tuple[JudgeWarning, ...],
    late: bool,
    ledger_id: str,
) -> DecisionResult[OutT]:
    return DecisionResult(
        outcome=cast(OutT, outcome.item_outcome),
        source=outcome.source,
        reason=outcome.reason,
        has_judged=outcome.has_judged,
        judged=cast(OutT | None, outcome.judged),
        differs=outcome.differs,
        mode=outcome.mode,
        warnings=warnings,
        late=late,
        provider_id=outcome.provider_id,
        model_id=outcome.model_id,
        latency_ms=outcome.latency_ms,
        queued_ms=outcome.queued_ms,
        answers=outcome.answers,
        spec_id=outcome.spec_id,
        ledger_id=ledger_id,
        origin=outcome.origin,
    )


def _resolve_source(
    *,
    answers: Mapping[str, Answer],
    applies: bool,
    has_judged: bool,
    mode: DecisionMode,
    failure_reason: str | None,
) -> tuple[SourceKind, str | None]:
    if failure_reason is not None or not has_judged:
        return "fallback", failure_reason or "abstain"
    if not applies and mode == "shadow":
        return "fallback", "shadow"
    if not applies:
        return "fallback", None
    concrete = [answer for answer in answers.values() if not is_stand_in(answer)]
    if concrete and all(answer.judge == "rule" for answer in concrete):
        return "rule", None
    return "judge", None


def _freeze_origin(origin: Mapping[str, object] | None) -> dict[str, JSONValue] | None:
    if origin is None:
        return None
    return {str(key): to_json_value(value) for key, value in origin.items()}


def _redacted_questions(
    questions: tuple[Question, ...], payload: JSONValue
) -> tuple[Question, ...]:
    if not isinstance(payload, list) or len(payload) != len(questions):
        raise ValueError("redacted questions did not round-trip")
    redacted: list[Question] = []
    for question, item in zip(questions, payload, strict=True):
        if not isinstance(item, dict):
            raise ValueError("redacted question must be an object")
        if isinstance(question, BooleanQuestion):
            redacted.append(BooleanQuestion.model_validate(item))
        elif isinstance(question, ChoiceQuestion):
            redacted.append(ChoiceQuestion.model_validate(item))
        elif isinstance(question, ScoreQuestion):
            redacted.append(ScoreQuestion.model_validate(item))
        else:
            raise TypeError("unknown question type")
    return tuple(redacted)


def _raise_if_cancelled(signal: CancellationToken | None) -> None:
    if isinstance(signal, _LinkedCancellationToken):
        if signal.is_parent_cancelled():
            raise asyncio.CancelledError
        return
    if signal is not None and signal.is_cancelled():
        raise asyncio.CancelledError


def _parent_cancelled(signal: CancellationToken | None) -> bool:
    if isinstance(signal, _LinkedCancellationToken):
        return signal.is_parent_cancelled()
    return signal is not None and signal.is_cancelled()


def _task_is_cancelling() -> bool:
    current = asyncio.current_task()
    return current is not None and current.cancelling() > 0


def _elapsed_ms(clock: Callable[[], float], started: float) -> float:
    return max(0.0, (clock() - started) * 1000.0)


def _shared_provider(items: Sequence[_ItemEval]) -> str | None:
    ids = {item.provider_id for item in items if item.provider_id is not None}
    if len(ids) == 1:
        return next(iter(ids))
    return None


def _shared_model(items: Sequence[_ItemEval]) -> str | None:
    ids = {item.model_id for item in items if item.model_id is not None}
    if len(ids) == 1:
        return next(iter(ids))
    return None


async def _converge(task: asyncio.Task[object]) -> None:
    if task.done():
        if task.cancelled():
            return
        try:
            task.exception()
        except asyncio.CancelledError:
            return
        return
    try:
        await task
    except asyncio.CancelledError:
        if _task_is_cancelling():
            raise
    except Exception:
        return
