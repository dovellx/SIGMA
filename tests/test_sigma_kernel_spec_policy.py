"""Decision-spec validation and policy threshold boundaries."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from sigma_kernel import (
    ABSTAIN,
    BooleanAnswer,
    BooleanQuestion,
    ChoiceAnswer,
    ChoiceQuestion,
    DecisionEngine,
    DecisionSpec,
    FakeJudgeProvider,
    JudgmentContext,
    MemoryLedger,
    ProviderResponse,
    ScoreAnswer,
    ScoreQuestion,
    is_stand_in,
    neutral_answer,
    pick_choice,
    score_at_least,
    score_level,
    three_zone,
)


def test_invalid_specs_and_choice_questions_are_rejected() -> None:
    def build(item: str) -> str:
        return item

    def policy(answers: object, item: str) -> str:
        del answers, item
        return "ok"

    def fallback(item: str) -> str:
        return item

    with pytest.raises(ValueError, match="version"):
        DecisionSpec(
            id="bad-version",
            version=0,
            build_state=build,
            policy=policy,
            fallback=fallback,
            questions=(BooleanQuestion(id="q", prompt="?"),),
        )
    with pytest.raises(ValueError, match="questions"):
        DecisionSpec(id="empty", build_state=build, policy=policy, fallback=fallback)
    with pytest.raises(ValueError, match="unique"):
        DecisionSpec(
            id="dup",
            build_state=build,
            policy=policy,
            fallback=fallback,
            questions=(
                BooleanQuestion(id="q", prompt="one"),
                BooleanQuestion(id="q", prompt="two"),
            ),
        )
    with pytest.raises(ValidationError):
        ChoiceQuestion(id="c", prompt="pick", criteria=("alpha", "beta"))
    ChoiceQuestion(
        id="c",
        prompt="pick",
        criteria=("alpha", "beta"),
        allow_choices_without_escape=True,
    )
    with pytest.raises(ValidationError):
        ScoreQuestion(id="s", prompt="score", levels=("only",))


def test_three_zone_and_pick_choice_use_closed_thresholds() -> None:
    assert three_zone(BooleanAnswer(probability=0.2, judge="llm")) == "no"
    assert three_zone(BooleanAnswer(probability=0.8, judge="llm")) == "yes"
    assert three_zone(BooleanAnswer(probability=0.5, judge="llm")) == "unsure"
    chosen = ChoiceAnswer(
        choice="alpha",
        probabilities={"alpha": 0.6, "none": 0.4},
        judge="llm",
    )
    below = ChoiceAnswer(
        choice="alpha",
        probabilities={"alpha": 0.599, "none": 0.401},
        judge="llm",
    )
    assert pick_choice(chosen) == "alpha"
    assert pick_choice(below) is None
    assert pick_choice(ChoiceAnswer(choice="none", judge="llm")) is None
    assert pick_choice(ChoiceAnswer(choice="alpha", judge="llm")) == "alpha"
    with pytest.raises(TypeError):
        three_zone(chosen)
    with pytest.raises(TypeError):
        pick_choice(BooleanAnswer(probability=0.9, judge="llm"))


def test_score_helpers_abstain_and_stand_ins() -> None:
    score = ScoreAnswer(score=1.5, judge="llm")
    assert score_level(score, max_level=2) == 2
    assert score_level(ScoreAnswer(score=3.8, judge="llm"), max_level=2) == 2
    assert score_at_least(score, 1.5) is True
    with pytest.raises(ValueError, match="max_level"):
        score_level(score, max_level=0)
    with pytest.raises(TypeError):
        score_level(BooleanAnswer(probability=0.2, judge="llm"), max_level=2)
    with pytest.raises(TypeError):
        score_at_least(ChoiceAnswer(choice="none", judge="llm"), 1.0)
    assert ABSTAIN.value == "abstain"
    assert is_stand_in(neutral_answer(BooleanQuestion(id="q", prompt="?"), judge="untrusted"))
    assert not is_stand_in(BooleanAnswer(probability=0.9, judge="rule"))

    def narrow(value: str | object) -> str:
        if value is ABSTAIN:
            return "abstained"
        assert isinstance(value, str)
        return value

    assert narrow(ABSTAIN) == "abstained"
    assert narrow("keep") == "keep"


@pytest.mark.anyio
async def test_dynamic_questions_and_pick_choice_do_not_imply_abstain() -> None:
    seen: list[str] = []

    def build(item: str) -> dict[str, str]:
        seen.append("build")
        return {"item": item}

    def questions_for(item: str) -> tuple[ChoiceQuestion, ...]:
        return (
            ChoiceQuestion(id=f"{item}-a", prompt="a", criteria=("alpha", "none")),
            ChoiceQuestion(id=f"{item}-b", prompt="b", criteria=("beta", "other")),
        )

    def policy(answers: dict[str, object], item: str) -> str:
        del item
        picked = [pick_choice(answer) for answer in answers.values()]  # type: ignore[arg-type]
        assert None in picked
        return "unsure"

    spec = DecisionSpec(
        id="dynamic",
        build_state=build,
        questions_for=questions_for,
        policy=policy,
        fallback=lambda item: "fallback",
    )

    async def respond(request: object, signal: object) -> ProviderResponse:
        del signal
        from sigma_kernel import ChoiceAnswer

        answers = {
            question.id: ChoiceAnswer(choice="none", judge="llm")
            for question in request.questions  # type: ignore[attr-defined]
        }
        return ProviderResponse(answers=answers, provider_id="fake", model_id="fake")

    engine = DecisionEngine(
        FakeJudgeProvider(respond),
        ledger=MemoryLedger(),
        default_mode="active",
    )
    result = await engine.decide(spec, "row", context=JudgmentContext())
    assert seen == ["build"]
    assert result.outcome == "unsure"
    assert result.reason is None
    assert result.source == "judge"
    assert result.has_judged is True

    def bad_questions(item: str) -> list[ChoiceQuestion]:
        del item
        return []

    bad = DecisionSpec(
        id="bad-dynamic",
        build_state=build,
        questions_for=bad_questions,
        policy=lambda answers, item: "no",
        fallback=lambda item: "fallback",
    )
    failed = await engine.decide(bad, "row", context=JudgmentContext())
    assert failed.outcome == "fallback"
    assert failed.reason == "error:bad_request"


@pytest.mark.anyio
async def test_explicit_abstain_is_distinct_from_a_business_value() -> None:
    def policy(answers: dict[str, ChoiceAnswer], item: str) -> str | object:
        del item
        if pick_choice(answers["q"]) is None:
            return ABSTAIN
        return "alpha"

    spec = DecisionSpec(
        id="choice",
        build_state=lambda item: item,
        policy=policy,
        fallback=lambda item: "fallback",
        questions=(ChoiceQuestion(id="q", prompt="pick", criteria=("alpha", "none")),),
    )

    async def respond(request: object, signal: object) -> ProviderResponse:
        del request, signal
        return ProviderResponse(
            answers={"q": ChoiceAnswer(choice="none", judge="llm")},
            provider_id="fake",
        )

    engine = DecisionEngine(FakeJudgeProvider(respond), default_mode="active")
    result = await engine.decide(spec, "row", context=JudgmentContext())
    assert result.outcome == "fallback"
    assert result.reason == "abstain"
    assert result.has_judged is False
    assert result.judged is None
    assert result.differs is False
