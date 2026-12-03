"""tau_ai judge adapter, lightweight provider factory, and ledger replay."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from sigma_kernel import (
    BooleanAnswer,
    BooleanQuestion,
    CascadeJudge,
    ChoiceQuestion,
    DecisionEngine,
    DecisionSpec,
    JsonlLedger,
    JudgmentContext,
    LLMJudgeProvider,
    ReplayJudgeProvider,
    RuleJudgeProvider,
    pick_choice,
)
from tau_agent.messages import AssistantMessage, TextContent, ThinkingContent, Usage
from tau_agent.provider_events import AssistantDoneEvent, AssistantErrorEvent
from tau_ai.fake import FakeProvider
from tau_coding.judgment import TauAiJudgeModelClient, create_judge_provider
from tau_coding.provider_config import (
    AnthropicProviderConfig,
    OpenAICompatibleProviderConfig,
)


class _Token:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def is_cancelled(self) -> bool:
        return self.cancelled


class _ClosingStream:
    def __init__(self, events: list[object], on_close: list[bool]) -> None:
        self._events = iter(events)
        self._on_close = on_close

    def __aiter__(self) -> _ClosingStream:
        return self

    async def __anext__(self) -> object:
        try:
            return next(self._events)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def aclose(self) -> None:
        self._on_close.append(True)


class _ClosingProvider:
    def __init__(self, events: list[object]) -> None:
        self.events = events
        self.closed: list[bool] = []

    def stream_response(self, **kwargs: object) -> _ClosingStream:
        del kwargs
        return _ClosingStream(self.events, self.closed)


def _done(
    text: str,
    *,
    thinking: str | None = None,
    usage: Usage | None = None,
) -> AssistantDoneEvent:
    content: list[TextContent | ThinkingContent] = []
    if thinking is not None:
        content.append(ThinkingContent(thinking=thinking))
    content.append(TextContent(text=text))
    return AssistantDoneEvent(
        reason="stop",
        message=AssistantMessage(
            content=content,
            usage=usage or Usage(),
        ),
    )


def test_create_judge_provider_disables_retries_and_thinking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    anthropic = create_judge_provider(AnthropicProviderConfig(), model="claude-sonnet-4-6")
    google = create_judge_provider(
        OpenAICompatibleProviderConfig(
            name="google",
            api="google-generative-ai",
            api_key_env="GOOGLE_API_KEY",
            models=("gemini",),
            default_model="gemini",
        ),
        model="gemini",
    )
    chat = create_judge_provider(
        OpenAICompatibleProviderConfig(name="openai", models=("gpt",), default_model="gpt"),
        model="gpt",
    )
    assert anthropic._config.max_retries == 0
    assert anthropic._config.max_tokens == 384
    assert anthropic._config.thinking_mode == "disabled"
    assert google._config.max_retries == 0
    assert google._config.max_tokens == 384
    assert google._config.reasoning_effort == "none"
    assert chat._config.max_retries == 0
    assert chat._config.reasoning_effort == "none"
    assert chat._config.include_reasoning_effort_none is True


@pytest.mark.anyio
async def test_tau_ai_client_filters_thinking_and_maps_failures() -> None:
    provider = FakeProvider(
        [
            [_done('{"answers":{"q":{"probability":0.4}}}', thinking="hidden")],
        ]
    )
    client = TauAiJudgeModelClient(provider, model="fake")
    completion = await client.complete(system="sys", user="user")
    assert "hidden" not in completion.text
    assert "0.4" in completion.text

    fenced = FakeProvider([[_done('```json\n{"answers":{"q":{"probability":0.2}}}\n```')]])
    fenced_text = await TauAiJudgeModelClient(fenced, model="fake").complete(system="s", user="u")
    assert fenced_text.text.startswith("```")

    bad = _ClosingProvider(
        [
            AssistantErrorEvent(
                reason="error",
                error=AssistantMessage(stop_reason="error", error_message="probability true"),
            )
        ]
    )
    with pytest.raises(Exception, match="probability true"):
        await TauAiJudgeModelClient(bad, model="fake").complete(system="s", user="u")
    assert bad.closed == [True]

    token = _Token()
    token.cancel()
    cancelled = _ClosingProvider([_done('{"answers":{"q":{"probability":1}}}')])
    with pytest.raises(asyncio.CancelledError):
        await TauAiJudgeModelClient(cancelled, model="fake").complete(
            system="s",
            user="u",
            signal=token,
        )
    assert cancelled.closed == [True]

    choice_spec: DecisionSpec[str, str] = DecisionSpec(
        id="choice.spec",
        build_state=lambda item: {"item": item},
        policy=lambda answers, item: pick_choice(answers["c"]) or "fallback",
        fallback=lambda item: "fallback",
        questions=(ChoiceQuestion(id="c", prompt="pick", criteria=("alpha", "none")),),
    )
    scripted = FakeProvider(
        [
            [
                _done(
                    '{"answers":{"c":{"choice":"alpha","probabilities":{"alpha":0.9,"none":0.1}}}}',
                    thinking="internal reasoning",
                    usage=Usage(input=12, output=5, total_tokens=17),
                )
            ],
            [
                _done(
                    '```json\n{"answers":{"c":{"choice":"alpha","probabilities":{"alpha":0.8,"none":0.2}}}}\n```'
                )
            ],
            [_done('{"answers":{"c":{"choice":"undeclared_option"}}}')],
            [],
        ]
    )
    ledger_path = Path(await asyncio.to_thread(lambda: "adapter-check.ledger.jsonl"))
    del ledger_path
    from sigma_kernel import MemoryLedger

    mem = MemoryLedger()
    engine = DecisionEngine(
        LLMJudgeProvider(TauAiJudgeModelClient(scripted, model="fake"), model_id="fake"),
        ledger=mem,
        default_mode="active",
    )
    ok_thinking = await engine.decide(choice_spec, "one", context=JudgmentContext())
    assert ok_thinking.source == "judge"
    assert ok_thinking.outcome == "alpha"
    assert mem.decisions()[-1].usage is not None
    assert mem.decisions()[-1].usage.total_tokens == 17

    ok_fenced = await engine.decide(choice_spec, "two", context=JudgmentContext())
    assert ok_fenced.source == "judge"
    assert ok_fenced.outcome == "alpha"

    bad_choice = await engine.decide(choice_spec, "three", context=JudgmentContext())
    assert bad_choice.source == "fallback"
    assert bad_choice.reason == "error:invalid_response"

    empty_eof = await engine.decide(choice_spec, "four", context=JudgmentContext())
    assert empty_eof.source == "fallback"
    assert empty_eof.reason == "error:invalid_response"


@pytest.mark.anyio
async def test_rule_then_llm_replays_with_rule_source(tmp_path: Path) -> None:
    def rule(request: object) -> dict[str, BooleanAnswer]:
        return {"q": BooleanAnswer(probability=0.95, judge="temp")}

    provider = FakeProvider([[_done('{"answers":{"q":{"probability":0.1}}}')]])
    from sigma_kernel import LLMJudgeProvider

    cascade = CascadeJudge(
        [
            RuleJudgeProvider(rule),
            LLMJudgeProvider(TauAiJudgeModelClient(provider, model="fake"), model_id="fake"),
        ]
    )
    ledger = JsonlLedger(tmp_path / "session.ledger.jsonl")
    engine = DecisionEngine(cascade, ledger=ledger, default_mode="active", record_state=True)
    spec = DecisionSpec(
        id="spec",
        build_state=lambda item: {"text": item},
        policy=lambda answers, item: "yes" if answers["q"].probability >= 0.5 else "no",  # type: ignore[attr-defined]
        fallback=lambda item: "fallback",
        questions=(BooleanQuestion(id="q", prompt="safe?"),),
    )
    result = await engine.decide(spec, "ship it", context=JudgmentContext())
    assert result.source == "rule"
    assert result.outcome == "yes"
    assert provider.calls == []
    text = (tmp_path / "session.ledger.jsonl").read_text(encoding="utf-8")
    assert "ship it" not in text or "state" in text
    replay = ReplayJudgeProvider(ledger_records(tmp_path / "session.ledger.jsonl"))
    replay_engine = DecisionEngine(replay, default_mode="active")
    replayed = await replay_engine.decide(spec, "ship it", context=JudgmentContext())
    assert replayed.source == "rule"
    assert replayed.outcome == "yes"


def ledger_records(path: Path) -> list[object]:
    from sigma_kernel.ledger import JudgmentRecord

    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(JudgmentRecord.model_validate_json(line))
    return records
