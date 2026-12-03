"""Priority queue, rule short-circuit, and capability-only cascade."""

from __future__ import annotations

import asyncio

import pytest

from sigma_kernel import (
    BooleanAnswer,
    BooleanQuestion,
    CalibrationCurve,
    CascadeJudge,
    CascadeTier,
    ChoiceQuestion,
    DecisionEngine,
    DecisionSpec,
    FakeJudgeProvider,
    Judge,
    JudgeError,
    JudgeProfile,
    JudgeQueue,
    JudgmentContext,
    LLMJudgeProvider,
    ModelCompletion,
    ProviderResponse,
    RuleJudgeProvider,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _bool_answer(probability: float, judge: str = "llm") -> BooleanAnswer:
    return BooleanAnswer(probability=probability, judge=judge)


def _response(request: object, probability: float, *, judge: str = "llm") -> ProviderResponse:
    answers = {
        question.id: _bool_answer(probability, judge)
        for question in request.questions  # type: ignore[attr-defined]
    }
    return ProviderResponse(answers=answers, provider_id=judge, model_id=judge)


@pytest.mark.anyio
async def test_queue_prefers_inline_and_downgrades_expired_deadlines() -> None:
    clock = _Clock()
    queue = JudgeQueue(1, clock=clock)
    release = asyncio.Event()
    order: list[str] = []

    async def hold() -> None:
        await queue.enter(latency="inline", payload_size=1)
        order.append("hold")
        await release.wait()
        queue.leave()

    async def background() -> None:
        await queue.enter(latency="background", payload_size=500)
        order.append("background")
        queue.leave()

    async def inline() -> None:
        await queue.enter(latency="inline", payload_size=1)
        order.append("inline")
        queue.leave()

    holder = asyncio.create_task(hold())
    await asyncio.sleep(0)
    queued_background = asyncio.create_task(background())
    await asyncio.sleep(0)
    queued_inline = asyncio.create_task(inline())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(holder, queued_background, queued_inline)
    assert order == ["hold", "inline", "background"]

    clock.now = 0.0
    release.clear()
    expired = JudgeQueue(1, clock=clock)

    async def hold_again() -> None:
        await expired.enter(latency="inline", payload_size=1)
        await release.wait()
        expired.leave()

    async def soon() -> None:
        await expired.enter(latency="inline", payload_size=1, needed_by=5.0)
        order.append("expired")
        expired.leave()

    async def fresh() -> None:
        await expired.enter(latency="inline", payload_size=10)
        order.append("fresh")
        expired.leave()

    order.clear()
    first = asyncio.create_task(hold_again())
    await asyncio.sleep(0)
    asyncio.create_task(soon())
    await asyncio.sleep(0)
    asyncio.create_task(fresh())
    await asyncio.sleep(0)
    clock.advance(6)
    release.set()
    await first
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert order[0] == "fresh"


@pytest.mark.anyio
async def test_cancelled_waiter_does_not_leak_a_slot() -> None:
    queue = JudgeQueue(1, clock=lambda: 0.0)
    release = asyncio.Event()

    async def hold() -> None:
        await queue.enter(latency="parallel", payload_size=1)
        await release.wait()
        queue.leave()

    async def waiter() -> None:
        await queue.enter(latency="inline", payload_size=1)
        queue.leave()

    holder = asyncio.create_task(hold())
    await asyncio.sleep(0)
    waiting = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    release.set()
    await holder
    entered = asyncio.Event()

    async def again() -> None:
        await queue.enter(latency="inline", payload_size=1)
        entered.set()
        queue.leave()

    follow = asyncio.create_task(again())
    await asyncio.sleep(0)
    assert entered.is_set()
    await follow


@pytest.mark.anyio
async def test_rule_short_circuit_uncertain_probability_and_capability_skip() -> None:
    llm_calls = {"count": 0}

    def rule(request: object) -> dict[str, BooleanAnswer]:
        return {
            question.id: _bool_answer(0.95, "temp")
            for question in request.questions  # type: ignore[attr-defined]
        }

    async def llm(request: object, signal: object) -> ProviderResponse:
        del signal
        llm_calls["count"] += 1
        return _response(request, 0.2)

    hit = CascadeJudge([RuleJudgeProvider(rule), FakeJudgeProvider(llm)])
    question = BooleanQuestion(id="q", prompt="safe?")
    from sigma_kernel import JudgeRequest

    request = JudgeRequest(
        spec_id="tool.risk",
        spec_version=1,
        state={"ok": True},
        questions=(question,),
        state_digest="s",
        questions_digest="q",
    )
    hit_response = await hit.judge(request)
    assert hit_response.answers["q"].judge == "rule"
    assert llm_calls["count"] == 0

    def miss_rule(request: object) -> dict[str, BooleanAnswer]:
        del request
        return {}

    miss = CascadeJudge([RuleJudgeProvider(miss_rule), FakeJudgeProvider(llm)])
    miss_response = await miss.judge(request)
    assert llm_calls["count"] == 1
    assert miss_response.tiers

    tier2_calls = {"count": 0}

    async def tier1(request: object, signal: object) -> ProviderResponse:
        del signal
        return _response(request, 0.52, judge="tier1")

    async def tier2(request: object, signal: object) -> ProviderResponse:
        del signal
        tier2_calls["count"] += 1
        return _response(request, 0.99, judge="tier2")

    cascade = CascadeJudge(
        [
            CascadeTier(FakeJudgeProvider(tier1), JudgeProfile(trust_all=True, provider_id="t1")),
            CascadeTier(FakeJudgeProvider(tier2), JudgeProfile(trust_all=True, provider_id="t2")),
        ]
    )
    uncertain = await cascade.judge(request)
    assert uncertain.answers["q"].probability == 0.52
    assert tier2_calls["count"] == 0

    skipped = {"count": 0}

    async def relate_tier(request: object, signal: object) -> ProviderResponse:
        del request, signal
        skipped["count"] += 1
        raise AssertionError("untrusted tier should be skipped")

    async def classify_tier(request: object, signal: object) -> ProviderResponse:
        del signal
        return _response(request, 0.7, judge="classify")

    routed = CascadeJudge(
        [
            CascadeTier(
                FakeJudgeProvider(relate_tier),
                JudgeProfile(capabilities={"relate": False}, provider_id="relate"),
            ),
            CascadeTier(
                FakeJudgeProvider(classify_tier),
                JudgeProfile(capabilities={"classify": True, "relate": True}, provider_id="next"),
            ),
        ]
    )
    relate_question = BooleanQuestion(id="q", prompt="relate?", capability="relate")
    relate_request = JudgeRequest(
        spec_id="other",
        spec_version=1,
        state={},
        questions=(relate_question,),
        state_digest="s",
        questions_digest="q",
    )
    routed_response = await routed.judge(relate_request)
    assert skipped["count"] == 0
    assert routed_response.answers["q"].judge == "classify"


@pytest.mark.anyio
async def test_partial_failure_error_priority_calibration_and_routing() -> None:
    def rule(request: object) -> dict[str, BooleanAnswer]:
        return {
            question.id: _bool_answer(0.99, "temp")
            for question in request.questions  # type: ignore[attr-defined]
            if question.id == "q1"
        }

    async def failing(request: object, signal: object) -> ProviderResponse:
        del request, signal
        raise JudgeError("timeout", "model timed out")

    cascade = CascadeJudge([RuleJudgeProvider(rule), FakeJudgeProvider(failing, provider_id="llm")])
    from sigma_kernel import JudgeRequest

    request = JudgeRequest(
        spec_id="pair",
        spec_version=1,
        state={},
        questions=(
            BooleanQuestion(id="q1", prompt="one"),
            BooleanQuestion(id="q2", prompt="two"),
        ),
        state_digest="s",
        questions_digest="q",
    )
    partial = await cascade.judge(request)
    assert partial.answers["q1"].judge == "rule"
    assert partial.answers["q2"].judge == "unavailable"
    assert any(warning.type == "partial_tier_failure" for warning in partial.warnings)

    async def bad(request: object, signal: object) -> ProviderResponse:
        del request, signal
        raise JudgeError("bad_request", "bad")

    async def slow(request: object, signal: object) -> ProviderResponse:
        del request, signal
        raise JudgeError("timeout", "slow")

    failing_cascade = CascadeJudge([FakeJudgeProvider(slow), FakeJudgeProvider(bad)])
    with pytest.raises(JudgeError) as raised:
        await failing_cascade.judge(
            JudgeRequest(
                spec_id="all",
                spec_version=1,
                state={},
                questions=(BooleanQuestion(id="q", prompt="q"),),
                state_digest="s",
                questions_digest="q",
            )
        )
    assert raised.value.kind == "bad_request"

    miss_then_fail = CascadeJudge(
        [
            RuleJudgeProvider(lambda req: {}),
            FakeJudgeProvider(slow, provider_id="llm"),
        ]
    )
    with pytest.raises(JudgeError) as miss_raised:
        await miss_then_fail.judge(
            JudgeRequest(
                spec_id="miss-fail",
                spec_version=1,
                state={},
                questions=(BooleanQuestion(id="q", prompt="q"),),
                state_digest="s",
                questions_digest="q",
            )
        )
    assert miss_raised.value.kind == "timeout"

    curve = CalibrationCurve(points=((0.0, 0.0), (0.5, 0.1), (1.0, 1.0)))

    async def raw(request: object, signal: object) -> ProviderResponse:
        del signal
        return _response(request, 0.5, judge="model")

    calibrated = CascadeJudge(
        [
            CascadeTier(
                FakeJudgeProvider(raw, provider_id="model", model_id="m1"),
                JudgeProfile(
                    trust_all=True,
                    provider_id="model",
                    model_id="m1",
                    calibration={("*", "*", "*"): curve},
                ),
            )
        ]
    )
    mapped = await calibrated.judge(
        JudgeRequest(
            spec_id="spec",
            spec_version=1,
            state={},
            questions=(BooleanQuestion(id="q", prompt="q"),),
            state_digest="s",
            questions_digest="q",
        )
    )
    assert mapped.answers["q"].probability == pytest.approx(0.1)
    assert mapped.answers["q"].said == pytest.approx(0.5)

    special_calls = {"count": 0}
    shared_calls = {"count": 0}

    async def special(request: object, signal: object) -> ProviderResponse:
        del signal
        special_calls["count"] += 1
        return _response(request, 0.4, judge="special")

    async def shared(request: object, signal: object) -> ProviderResponse:
        del signal
        shared_calls["count"] += 1
        return _response(request, 0.8, judge="shared")

    engine = DecisionEngine(FakeJudgeProvider(shared), default_mode="active")
    engine.set_judge_for("tool.risk", FakeJudgeProvider(special))
    spec = DecisionSpec(
        id="tool.risk",
        build_state=lambda item: {"item": item},
        policy=lambda answers, item: "judged",
        fallback=lambda item: "fallback",
        questions=(BooleanQuestion(id="q", prompt="risk"),),
    )
    other = DecisionSpec(
        id="other",
        build_state=lambda item: {"item": item},
        policy=lambda answers, item: "judged",
        fallback=lambda item: "fallback",
        questions=(ChoiceQuestion(id="q", prompt="choice", criteria=("alpha", "none")),),
    )

    async def choice_shared(request: object, signal: object) -> ProviderResponse:
        del signal
        shared_calls["count"] += 1
        from sigma_kernel import ChoiceAnswer

        return ProviderResponse(
            answers={"q": ChoiceAnswer(choice="alpha", judge="shared")},
            provider_id="shared",
        )

    engine.set_judge_for("other", FakeJudgeProvider(choice_shared))
    await engine.decide(spec, "x", context=JudgmentContext())
    await engine.decide(other, "y", context=JudgmentContext())
    assert special_calls["count"] == 1
    assert shared_calls["count"] == 1


class _ScriptClient:
    def __init__(self, text: str) -> None:
        self.text = text

    async def complete(self, *, system: str, user: str, signal: object = None) -> ModelCompletion:
        del system, user, signal
        return ModelCompletion(text=self.text)


@pytest.mark.anyio
async def test_llm_parser_accepts_fences_and_rejects_bad_numbers() -> None:
    question = BooleanQuestion(id="q", prompt="q")
    from sigma_kernel import JudgeRequest

    request = JudgeRequest(
        spec_id="s",
        spec_version=1,
        state={},
        questions=(question,),
        state_digest="s",
        questions_digest="q",
    )
    provider = LLMJudgeProvider(
        _ScriptClient('```json\n{"answers": {"q": {"probability": 0.25}, "extra": {}}}\n```')
    )
    parsed = await provider.judge(request)
    assert parsed.answers["q"].probability == pytest.approx(0.25)
    invalid = LLMJudgeProvider(_ScriptClient('{"answers": {"q": {"probability": true}}}'))
    with pytest.raises(JudgeError) as raised:
        await invalid.judge(request)
    assert raised.value.kind == "invalid_response"
    poisoned = LLMJudgeProvider(_ScriptClient('{"answers": {"q": {"probability": NaN}}}'))
    with pytest.raises(JudgeError) as nan_raised:
        await poisoned.judge(request)
    assert nan_raised.value.kind == "invalid_response"


@pytest.mark.anyio
async def test_judge_wrapper_enforces_shared_clock_queue_and_timeout() -> None:
    from sigma_kernel import JudgeRequest

    clock = _Clock()
    queue = JudgeQueue(1, clock=clock)
    release = asyncio.Event()
    entered = asyncio.Event()
    order: list[str] = []

    async def responder(request: JudgeRequest, signal: object) -> ProviderResponse:
        del signal
        tag = str(request.state)
        order.append(tag)
        if tag == "hold":
            entered.set()
            await release.wait()
        return _response(request, 0.9)

    wrapped = Judge(
        FakeJudgeProvider(responder),
        timeout_s=5.0,
        queue=queue,
        clock=clock,
        latency="inline",
    )

    def make_request(tag: str) -> JudgeRequest:
        return JudgeRequest(
            spec_id="wrapped",
            spec_version=1,
            state=tag,
            questions=(BooleanQuestion(id="q", prompt="q"),),
            state_digest="s",
            questions_digest="q",
        )

    holder = asyncio.create_task(wrapped.judge(make_request("hold")))
    await entered.wait()
    queued_expired = asyncio.create_task(wrapped.judge(make_request("expired")))
    await asyncio.sleep(0)
    clock.advance(6.0)
    release.set()
    await holder
    with pytest.raises(JudgeError) as expired_err:
        await queued_expired
    assert expired_err.value.kind == "timeout"
    assert order == ["hold"]

    never = asyncio.Event()
    zero_timeout = Judge(
        FakeJudgeProvider(lambda req, sig: never.wait()),  # type: ignore[arg-type, return-value]
        timeout_s=0.0,
        queue=queue,
        clock=clock,
    )
    with pytest.raises(JudgeError) as provider_timeout:
        await zero_timeout.judge(make_request("slow"))
    assert provider_timeout.value.kind == "timeout"
    ok = await wrapped.judge(make_request("after-timeout"))
    assert ok.answers["q"].probability == pytest.approx(0.9)
