"""DecisionEngine modes, timeouts, cancellation, and ledger faults."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from sigma_kernel import (
    ABSTAIN,
    BooleanAnswer,
    BooleanQuestion,
    DecisionEngine,
    DecisionSpec,
    FakeJudgeProvider,
    JudgeError,
    JudgeQueue,
    JudgmentContext,
    MemoryLedger,
    ProviderResponse,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _Token:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def is_cancelled(self) -> bool:
        return self.cancelled


class _RecordingQueue(JudgeQueue):
    def __init__(self, concurrency: int, *, clock: Callable[[], float]) -> None:
        super().__init__(concurrency, clock=clock)
        self.latencies: list[str] = []

    async def enter(
        self,
        *,
        latency: str,
        payload_size: int,
        needed_by: float | None = None,
        signal: object = None,
    ) -> float:  # type: ignore[override]
        self.latencies.append(latency)
        return await super().enter(
            latency=latency,  # type: ignore[arg-type]
            payload_size=payload_size,
            needed_by=needed_by,
            signal=signal,  # type: ignore[arg-type]
        )


def _answer(probability: float, judge: str = "llm") -> BooleanAnswer:
    return BooleanAnswer(probability=probability, judge=judge)


def _provider(
    probability: float = 0.95,
    *,
    judge: str = "llm",
    gate: asyncio.Event | None = None,
    started: asyncio.Event | None = None,
    error: JudgeError | None = None,
) -> FakeJudgeProvider:
    async def respond(request: object, signal: object) -> ProviderResponse:
        if started is not None:
            started.set()
        if gate is not None:
            await gate.wait()
        token = signal
        if token is not None and token.is_cancelled():  # type: ignore[attr-defined]
            raise asyncio.CancelledError
        if error is not None:
            raise error
        answers = {
            question.id: _answer(probability, judge)
            for question in request.questions  # type: ignore[attr-defined]
        }
        return ProviderResponse(answers=answers, provider_id=judge, model_id=judge)

    return FakeJudgeProvider(respond)


def _spec(
    spec_id: str = "spec",
    *,
    acts_in_shadow: bool = False,
    policy: Callable[..., object] | None = None,
    fallback: Callable[[str], object] | None = None,
    build_state: Callable[[str], object] | None = None,
    questions_for: Callable[[str], tuple[BooleanQuestion, ...]] | None = None,
) -> DecisionSpec[str, object]:
    def default_policy(answers: dict[str, BooleanAnswer], item: str) -> object:
        del item
        if "q" not in answers:
            return ABSTAIN
        if answers["q"].probability >= 0.8:
            return "yes"
        if answers["q"].probability <= 0.2:
            return "no"
        return ABSTAIN

    return DecisionSpec(
        id=spec_id,
        build_state=build_state or (lambda item: {"text": item}),
        policy=policy or default_policy,
        fallback=fallback or (lambda item: "fallback"),
        questions=() if questions_for is not None else (BooleanQuestion(id="q", prompt="q"),),
        questions_for=questions_for,
        acts_in_shadow=acts_in_shadow,
        latency="inline",
    )


def test_mode_precedence_table() -> None:
    engine = DecisionEngine(
        _provider(),
        default_mode="off",
        modes={"a": "active"},
        built_in_modes={"a": "shadow", "b": "shadow"},
    )
    assert engine.get_mode("a") == "active"
    assert engine.get_mode("b") == "off"
    assert engine.get_mode("c") == "off"
    active = DecisionEngine(
        _provider(),
        default_mode="active",
        modes={"a": "active"},
        built_in_modes={"a": "shadow", "b": "shadow"},
    )
    assert active.get_mode("b") == "shadow"
    assert active.get_mode("c") == "active"


@pytest.mark.anyio
async def test_off_short_circuits_every_entrypoint_and_shadow_dispatch() -> None:
    def explode(item: str) -> str:
        raise AssertionError(item)

    spec = _spec(build_state=explode, questions_for=explode)  # type: ignore[arg-type]
    ledger = MemoryLedger()
    engine = DecisionEngine(_provider(), ledger=ledger, default_mode="off")
    context = JudgmentContext()
    assert (await engine.decide(spec, "x", context=context)).reason == "off"
    assert engine.decide_shadow_async(spec, "x", context=context).reason == "off"
    assert (await engine.decide_soft(spec, "x", context=context, wait_ms=0)).reason == "off"
    assert (await engine.decide_hard(spec, "x", context=context, wait_ms=0)).reason == "off"
    many = await engine.decide_many(spec, ["x", "y"], context=context)
    assert [item.reason for item in many] == ["off", "off"]
    assert ledger.records == ()
    active = DecisionEngine(_provider(), default_mode="active")
    with pytest.raises(ValueError):
        active.decide_shadow_async(_spec(), "x", context=context)
    shadow = DecisionEngine(_provider(), ledger=ledger, default_mode="shadow")
    with pytest.raises(ValueError):
        shadow.decide_shadow_async(_spec(acts_in_shadow=True), "x", context=context)
    immediate = shadow.decide_shadow_async(_spec(), "x", context=context)
    assert immediate.reason == "shadow"
    assert immediate.outcome == "fallback"
    await shadow.drain()
    assert ledger.decisions()
    await shadow.aclose()
    with pytest.raises(RuntimeError):
        shadow.decide_shadow_async(_spec(), "x", context=context)


def test_decide_shadow_async_requires_running_event_loop() -> None:
    engine = DecisionEngine(_provider(), default_mode="shadow")
    with pytest.raises(RuntimeError, match="running event loop"):
        engine.decide_shadow_async(_spec(), "x", context=JudgmentContext())


@pytest.mark.anyio
async def test_shadow_application_source_and_callback_isolation() -> None:
    clock = _Clock()
    queue = _RecordingQueue(2, clock=clock)
    ledger = MemoryLedger()
    engine = DecisionEngine(
        _provider(0.95),
        ledger=ledger,
        default_mode="shadow",
        queue=queue,
        clock=clock,
    )
    context = JudgmentContext()
    passive = await engine.decide(_spec(), "x", context=context)
    assert passive.outcome == "fallback"
    assert passive.reason == "shadow"
    assert passive.source == "fallback"
    assert queue.latencies == ["background"]
    applied = await engine.decide(_spec(acts_in_shadow=True), "x", context=context)
    assert applied.outcome == "yes"
    assert applied.source == "judge"
    assert applied.reason is None
    assert queue.latencies[-1] == "inline"

    async def mixed(request: object, signal: object) -> ProviderResponse:
        del signal
        answers: dict[str, BooleanAnswer] = {}
        for question in request.questions:  # type: ignore[attr-defined]
            judge = "rule" if question.id == "q1" else "llm"
            answers[question.id] = _answer(0.95, judge)
        return ProviderResponse(answers=answers, provider_id="mixed", model_id="mixed")

    mixed_spec = DecisionSpec(
        id="mixed",
        build_state=lambda item: item,
        policy=lambda answers, item: "yes",
        fallback=lambda item: "fallback",
        questions=(
            BooleanQuestion(id="q1", prompt="one"),
            BooleanQuestion(id="q2", prompt="two"),
        ),
    )
    active = DecisionEngine(FakeJudgeProvider(mixed), ledger=MemoryLedger(), default_mode="active")
    mixed_result = await active.decide(mixed_spec, "x", context=context)
    assert mixed_result.source == "judge"

    async def placeholders(request: object, signal: object) -> ProviderResponse:
        del signal
        from sigma_kernel import neutral_answer

        return ProviderResponse(
            answers={
                question.id: neutral_answer(question, judge="untrusted")
                for question in request.questions  # type: ignore[attr-defined]
            }
        )

    stand_in = DecisionSpec(
        id="stand-in",
        build_state=lambda item: item,
        policy=lambda answers, item: "unsure",
        fallback=lambda item: "fallback",
        questions=(BooleanQuestion(id="q", prompt="q"),),
    )
    stand_result = await DecisionEngine(
        FakeJudgeProvider(placeholders),
        default_mode="active",
    ).decide(stand_in, "x", context=context)
    assert stand_result.source == "judge"
    assert stand_result.outcome == "unsure"

    def boom(item: str) -> str:
        raise ValueError(item)

    bad_state = _spec(build_state=boom)
    state_result = await active.decide(bad_state, "x", context=context)
    assert state_result.reason == "error:bad_request"
    assert state_result.outcome == "fallback"

    def bad_policy(answers: object, item: str) -> str:
        del answers
        raise KeyError(item)

    policy_result = await active.decide(_spec(policy=bad_policy), "x", context=context)
    assert policy_result.reason == "error:policy_error"

    def bad_fallback(item: str) -> str:
        raise RuntimeError(item)

    with pytest.raises(RuntimeError):
        await active.decide(_spec(fallback=bad_fallback), "x", context=context)

    observed: list[str] = []

    def on_error(sink: object, exc: BaseException) -> None:
        del sink
        observed.append(type(exc).__name__)
        raise RuntimeError("callback failed")

    class _Boom:
        async def write(self, record: object) -> None:
            del record
            raise OSError("nope")

    warned = DecisionEngine(
        _provider(),
        ledger=_Boom(),  # type: ignore[arg-type]
        default_mode="shadow",
        on_ledger_error=on_error,
    )
    shadow_failure = await warned.decide(
        _spec(),
        "x",
        context=context,
    )
    assert shadow_failure.reason == "shadow"
    invalid = DecisionEngine(
        _provider(error=JudgeError("invalid_response", "bad json")),
        ledger=MemoryLedger(),
        default_mode="shadow",
    )
    invalid_result = await invalid.decide(_spec(), "x", context=context)
    assert invalid_result.reason == "error:invalid_response"
    assert invalid_result.differs is False
    nullable = DecisionSpec(
        id="nullable",
        build_state=lambda item: item,
        policy=lambda answers, item: None,
        fallback=lambda item: "keep",
        questions=(BooleanQuestion(id="q", prompt="q"),),
    )
    deny = DecisionSpec(
        id="deny",
        build_state=lambda item: item,
        policy=lambda answers, item: "deny",
        fallback=lambda item: "allow",
        questions=(BooleanQuestion(id="q", prompt="q"),),
    )
    active_nullable = DecisionEngine(_provider(), default_mode="active", ledger=MemoryLedger())
    null_result = await active_nullable.decide(nullable, "x", context=context)
    assert null_result.has_judged is True
    assert null_result.judged is None
    assert null_result.differs is True
    deny_result = await active_nullable.decide(deny, "x", context=context)
    assert deny_result.differs is True
    assert observed == ["OSError"]
    assert warned.stats.ledger_errors == 1
    assert any(warning.type == "ledger_write_failed" for warning in shadow_failure.warnings)


@pytest.mark.anyio
async def test_batch_aggregation_rules() -> None:
    async def respond(request: object, signal: object) -> ProviderResponse:
        del signal
        item = request.state["text"]  # type: ignore[attr-defined]
        if item == "timeout":
            raise JudgeError("timeout", "slow")
        if item == "abstain":
            return ProviderResponse(answers={"q": _answer(0.5, "llm")})
        return ProviderResponse(answers={"q": _answer(0.95, "rule")}, provider_id="rule")

    engine = DecisionEngine(
        FakeJudgeProvider(respond), ledger=MemoryLedger(), default_mode="active"
    )
    spec = _spec()
    context = JudgmentContext()
    mixed = await engine.decide_many(spec, ["rule", "timeout", "rule"], context=context)
    assert [item.reason for item in mixed] == [None, "error:timeout", None]
    assert mixed[1].outcome == "fallback"
    record = engine._ledger.decisions()[-1]  # type: ignore[union-attr]
    assert record.reason is None
    assert record.source == "rule"
    failed = await engine.decide_many(spec, ["timeout", "timeout"], context=context)
    assert all(item.outcome == "fallback" for item in failed)
    failed_record = engine._ledger.decisions()[-1]  # type: ignore[union-attr]
    assert failed_record.reason == "error:all"
    assert failed_record.source == "fallback"
    abstained = await engine.decide_many(spec, ["abstain", "timeout"], context=context)
    abstain_record = engine._ledger.decisions()[-1]  # type: ignore[union-attr]
    assert abstain_record.reason == "abstain"
    assert abstain_record.source == "fallback"
    assert abstained[0].reason == "abstain"


@pytest.mark.anyio
async def test_soft_and_hard_timeouts_are_single_write() -> None:
    clock = _Clock()
    ledger = MemoryLedger()
    gate = asyncio.Event()
    started = asyncio.Event()
    engine = DecisionEngine(
        _provider(gate=gate, started=started),
        ledger=ledger,
        default_mode="active",
        clock=clock,
    )
    context = JudgmentContext()
    missed = await engine.decide_soft(_spec(), "x", context=context, wait_ms=0)
    assert missed is None
    gate.set()
    await engine.drain()
    assert ledger.decisions()[-1].late is True
    gate.clear()
    started.clear()
    gate.set()
    caught = await engine.decide_soft(_spec(), "y", context=context, wait_ms=0)
    assert caught is not None
    assert ledger.decisions()[-1].late is False
    clock.advance(30)
    assert ledger.decisions()[-1].late is False

    same_tick_ledger = MemoryLedger()
    same_tick_engine = DecisionEngine(
        _provider(),
        ledger=same_tick_ledger,
        default_mode="active",
        clock=clock,
    )

    async def timeout_after_runner_finishes(event: asyncio.Event, timeout_s: float) -> None:
        del timeout_s
        await event.wait()
        raise TimeoutError

    same_tick_engine._wait_event = timeout_after_runner_finishes  # type: ignore[method-assign]
    same_tick = await same_tick_engine.decide_soft(_spec(), "race", context=context, wait_ms=5)
    assert same_tick is None
    await same_tick_engine.drain()
    assert len(same_tick_ledger.decisions()) == 1
    assert same_tick_ledger.decisions()[0].late is True

    hard_gate = asyncio.Event()
    hard_started = asyncio.Event()
    hard_ledger = MemoryLedger()
    hard = DecisionEngine(
        _provider(gate=hard_gate, started=hard_started),
        ledger=hard_ledger,
        default_mode="active",
        clock=clock,
    )

    async def release_after_timeout(task: asyncio.Task[object], timeout: float) -> object:
        del timeout
        await hard_started.wait()
        hard_gate.set()
        raise TimeoutError

    hard._wait_for_task = release_after_timeout  # type: ignore[method-assign]
    result = await hard.decide_hard(_spec(), "z", context=context, wait_ms=0)
    assert result.reason == "error:timeout"
    assert result.outcome == "fallback"
    assert len(hard_ledger.decisions()) == 1
    assert hard._background_tasks == set()


@pytest.mark.anyio
async def test_cancellation_batch_convergence_and_aclose() -> None:
    gate = asyncio.Event()
    started = asyncio.Event()
    ledger = MemoryLedger()
    engine = DecisionEngine(
        _provider(gate=gate, started=started),
        ledger=ledger,
        default_mode="active",
    )
    context = JudgmentContext()
    token = _Token()

    async def blocked_decide() -> object:
        return await engine.decide(_spec(), "x", context=context, signal=token)

    task = asyncio.create_task(blocked_decide())
    await started.wait()
    token.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ledger.records == ()

    started.clear()
    gate.clear()
    cancel_task = asyncio.create_task(engine.decide(_spec(), "x", context=context))
    await started.wait()
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task

    many_gate = asyncio.Event()
    entered = 0

    async def many_provider(request: object, signal: object) -> ProviderResponse:
        del request
        nonlocal entered
        entered += 1
        await many_gate.wait()
        if signal is not None and signal.is_cancelled():  # type: ignore[attr-defined]
            raise asyncio.CancelledError
        return ProviderResponse(answers={"q": _answer(0.95, "rule")})

    many_engine = DecisionEngine(FakeJudgeProvider(many_provider), default_mode="active")
    many_task = asyncio.create_task(
        many_engine.decide_many(_spec(), ["a", "b", "c", "d"], context=context, concurrency=2)
    )
    while entered < 2:
        await asyncio.sleep(0)
    many_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await many_task
    assert many_engine._background_tasks == set()

    shadow = DecisionEngine(
        _provider(gate=asyncio.Event()), ledger=MemoryLedger(), default_mode="shadow"
    )
    shadow.decide_shadow_async(_spec(), "x", context=context)
    await shadow.aclose(drain_timeout_s=0)
    await shadow.aclose(drain_timeout_s=0)
    assert shadow._background_tasks == set()
    with pytest.raises(RuntimeError):
        shadow.decide_shadow_async(_spec(), "x", context=context)
