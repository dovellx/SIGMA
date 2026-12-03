"""Append-only judgment records, sinks, and whole-cascade digest replay."""

from __future__ import annotations

import asyncio
import os
import threading
from collections import deque
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sigma_kernel.policy import neutral_answer
from sigma_kernel.types import (
    Answer,
    CancellationToken,
    DecisionMode,
    JSONValue,
    JudgeRequest,
    JudgeTierReport,
    JudgeUsage,
    JudgeWarning,
    ProviderResponse,
    Question,
    SourceKind,
)

_MODEL_CONFIG = ConfigDict(frozen=True, extra="forbid")
_PERMISSION_ANSWERS = ("once", "session", "deny", "dismissed", "none", "timeout")


def new_record_id() -> str:
    """Return a new UUIDv4 string."""
    return str(uuid4())


def utc_timestamp() -> str:
    """Return the current UTC time as ``YYYY-MM-DDTHH:MM:SS.mmmZ``."""
    now = datetime.now(UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


class BatchSummary(BaseModel):
    """Frozen per-batch counters and optional per-item replay material."""

    model_config = _MODEL_CONFIG

    size: int
    failures: int
    differs: int
    state_digests: list[str | None] | None = None
    questions_digests: list[str | None] | None = None
    answers: list[dict[str, Answer] | None] | None = None
    states: list[JSONValue] | None = None
    questions: list[JSONValue] | None = None


class JudgmentRecord(BaseModel):
    """One persisted decision or aggregated batch (``sigma.decision`` v1)."""

    model_config = _MODEL_CONFIG

    schema_version: int = 1
    kind: str = "sigma.decision"
    id: str = Field(default_factory=new_record_id)
    timestamp: str = Field(default_factory=utc_timestamp)
    session_id: str | None = None
    agent_id: str | None = None
    parent_id: str | None = None
    run_id: str | None = None
    origin: dict[str, JSONValue] | None = None
    spec_id: str
    spec_version: int
    mode: DecisionMode
    provider_id: str | None = None
    model_id: str | None = None
    outcome: JSONValue
    source: SourceKind
    reason: str | None = None
    has_judged: bool
    judged: JSONValue = None
    differs: bool
    answers: dict[str, Answer] | None = None
    state_digest: str | None = None
    questions_digest: str | None = None
    state: JSONValue = None
    questions: JSONValue = None
    latency_ms: float = 0.0
    queued_ms: float = 0.0
    late: bool = False
    usage: JudgeUsage | None = None
    warnings: tuple[JudgeWarning, ...] = ()
    tiers: tuple[JudgeTierReport, ...] = ()
    batch: BatchSummary | None = None

    @model_validator(mode="after")
    def _identity(self) -> JudgmentRecord:
        if self.schema_version != 1 or self.kind != "sigma.decision":
            raise ValueError("unsupported judgment record schema")
        return self


class JudgmentOutcomeRecord(BaseModel):
    """Closed-loop feedback joined to a decision by ``ledger_id``."""

    model_config = _MODEL_CONFIG

    schema_version: int = 1
    kind: str = "sigma.outcome"
    id: str = Field(default_factory=new_record_id)
    timestamp: str = Field(default_factory=utc_timestamp)
    ledger_id: str
    spec_id: str
    session_id: str | None = None
    agent_id: str | None = None
    parent_id: str | None = None
    run_id: str | None = None
    outcome_kind: str
    tool_call_id: str | None = None
    tool_name: str | None = None
    answer: str | None = None
    waited_ms: int | None = None
    reason: str | None = None
    late: bool | None = None
    spec_version: int | None = None
    mark: str | None = None
    note: str | None = None
    followed: str | None = None
    calls: int | None = None
    source: str | None = None
    chars: int | None = None

    @model_validator(mode="after")
    def _invariants(self) -> JudgmentOutcomeRecord:
        if self.schema_version != 1 or self.kind != "sigma.outcome":
            raise ValueError("unsupported outcome record schema")
        if self.outcome_kind == "permission":
            if self.answer not in _PERMISSION_ANSWERS:
                raise ValueError("permission answer is invalid")
            if self.tool_call_id is None or self.tool_name is None:
                raise ValueError("permission outcome requires tool_call_id and tool_name")
            if self.waited_ms is None or self.waited_ms < 0:
                raise ValueError("waited_ms must be >= 0")
            return self
        if self.outcome_kind == "mark":
            if self.mark != "wrong":
                raise ValueError("mark must be 'wrong'")
            if self.spec_version is None or self.spec_version < 1:
                raise ValueError("spec_version must be >= 1")
            return self
        if self.outcome_kind == "followed":
            if self.followed == "ended" and self.calls == 0:
                return self
            if self.followed == "acted" and self.calls is not None and self.calls >= 1:
                return self
            raise ValueError("followed outcome violates calls invariant")
        if self.outcome_kind == "refetch":
            if self.source not in {"archive", "page", "session"}:
                raise ValueError("refetch source is invalid")
            if not self.tool_name:
                raise ValueError("refetch requires tool_name")
            if self.chars is None or self.chars < 0:
                raise ValueError("chars must be >= 0")
            return self
        raise ValueError(f"unknown outcome_kind: {self.outcome_kind}")


type LedgerRecord = JudgmentRecord | JudgmentOutcomeRecord


class LedgerSink(Protocol):
    """One consumer of judgment and outcome records."""

    async def write(self, record: LedgerRecord) -> None:
        """Persist ``record`` or raise if this sink fails."""
        ...


class LedgerWriteError(Exception):
    """One or more sinks failed after every sink was attempted."""

    def __init__(self, failures: list[tuple[LedgerSink, BaseException]]) -> None:
        self.failures = failures
        super().__init__("; ".join(str(exc) for _, exc in failures) or "ledger write failed")


class MemoryLedger:
    """Bounded FIFO of the newest records."""

    def __init__(self, capacity: int = 500) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._records: deque[LedgerRecord] = deque(maxlen=capacity)

    async def write(self, record: LedgerRecord) -> None:
        self._records.append(record)

    @property
    def records(self) -> tuple[LedgerRecord, ...]:
        return tuple(self._records)

    def decisions(self) -> list[JudgmentRecord]:
        """Return retained decision records, omitting outcome feedback."""
        return [record for record in self._records if isinstance(record, JudgmentRecord)]


class JsonlLedger:
    """Line-delimited ledger that creates its file on the first write."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    async def write(self, record: LedgerRecord) -> None:
        line = record.model_dump_json(exclude_none=True).encode("utf-8") + b"\n"
        await asyncio.to_thread(self._append_line, line)

    def _append_line(self, line: bytes) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with suppress(OSError):
                self.path.parent.chmod(0o700)
            with self.path.open("ab") as handle:
                try:
                    _lock_file(handle)
                    handle.write(line)
                    handle.flush()
                finally:
                    _unlock_file(handle)
            with suppress(OSError):
                self.path.chmod(0o600)


class CompositeLedger:
    """Fan a record out to every sink and report the failures together."""

    def __init__(self, sinks: Sequence[LedgerSink]) -> None:
        self._sinks = tuple(sinks)

    async def write(self, record: LedgerRecord) -> None:
        failures = await self.write_all(record)
        if failures:
            raise LedgerWriteError(failures)

    async def write_all(self, record: LedgerRecord) -> list[tuple[LedgerSink, BaseException]]:
        failures: list[tuple[LedgerSink, BaseException]] = []
        for sink in self._sinks:
            try:
                await sink.write(record)
            except Exception as exc:
                failures.append((sink, exc))
        return failures


class ReplayCall:
    """One recorded judge response restored by digest."""

    def __init__(
        self,
        *,
        answers: dict[str, Answer],
        provider_id: str | None,
        model_id: str | None,
        usage: JudgeUsage | None,
        tiers: tuple[JudgeTierReport, ...],
    ) -> None:
        self.answers = answers
        self.provider_id = provider_id
        self.model_id = model_id
        self.usage = usage
        self.tiers = tiers


class ReplayMiss:
    """A replay lookup that found nothing left for a digest pair."""

    def __init__(self, *, reason: str, state_digest: str, questions_digest: str) -> None:
        self.reason = reason
        self.state_digest = state_digest
        self.questions_digest = questions_digest


class ReplayJudgeProvider:
    """Replay whole-cascade answers keyed by stage-one digests, FIFO per key."""

    def __init__(self, records: Sequence[LedgerRecord]) -> None:
        self._queues: dict[tuple[str, str], deque[ReplayCall]] = {}
        self._misses: list[ReplayMiss] = []
        for record in records:
            if isinstance(record, JudgmentOutcomeRecord):
                continue
            if record.batch is None:
                self._push_single(record)
                continue
            self._push_batch(record)

    async def judge(
        self,
        request: JudgeRequest,
        *,
        signal: CancellationToken | None = None,
    ) -> ProviderResponse:
        del signal
        key = (request.state_digest, request.questions_digest)
        queue = self._queues.get(key)
        if queue is None:
            self._misses.append(
                ReplayMiss(
                    reason="unmatched",
                    state_digest=request.state_digest,
                    questions_digest=request.questions_digest,
                )
            )
            return self._unavailable(request.questions)
        if not queue:
            self._misses.append(
                ReplayMiss(
                    reason="exhausted",
                    state_digest=request.state_digest,
                    questions_digest=request.questions_digest,
                )
            )
            return self._unavailable(request.questions)
        call = queue.popleft()
        return ProviderResponse(
            answers=dict(call.answers),
            provider_id=call.provider_id,
            model_id=call.model_id,
            usage=call.usage,
            tiers=call.tiers,
        )

    def misses(self) -> tuple[ReplayMiss, ...]:
        """Return replay misses in the order they were observed."""
        return tuple(self._misses)

    def unused(self) -> list[ReplayCall]:
        """Return recorded calls that have not been consumed."""
        remaining: list[ReplayCall] = []
        for queue in self._queues.values():
            remaining.extend(queue)
        return remaining

    def _push_single(self, record: JudgmentRecord) -> None:
        if record.state_digest is None or record.questions_digest is None or record.answers is None:
            return
        self._append(
            (record.state_digest, record.questions_digest),
            ReplayCall(
                answers=dict(record.answers),
                provider_id=record.provider_id,
                model_id=record.model_id,
                usage=record.usage,
                tiers=tuple(record.tiers),
            ),
        )

    def _push_batch(self, record: JudgmentRecord) -> None:
        batch = record.batch
        if batch is None or batch.size > 8:
            return
        state_digests = batch.state_digests or []
        question_digests = batch.questions_digests or []
        answers = batch.answers or []
        for index in range(
            min(batch.size, len(state_digests), len(question_digests), len(answers))
        ):
            state_digest = state_digests[index]
            questions_digest = question_digests[index]
            item_answers = answers[index]
            if state_digest is None or questions_digest is None or item_answers is None:
                continue
            self._append(
                (state_digest, questions_digest),
                ReplayCall(
                    answers=dict(item_answers),
                    provider_id=record.provider_id,
                    model_id=record.model_id,
                    usage=record.usage,
                    tiers=tuple(record.tiers),
                ),
            )

    def _append(self, key: tuple[str, str], call: ReplayCall) -> None:
        self._queues.setdefault(key, deque()).append(call)

    def _unavailable(self, questions: tuple[Question, ...]) -> ProviderResponse:
        return ProviderResponse(
            answers={
                question.id: neutral_answer(question, judge="unavailable") for question in questions
            },
            provider_id="replay",
            model_id="replay",
        )


def _lock_file(handle: BinaryIO) -> None:
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def _unlock_file(handle: BinaryIO) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
