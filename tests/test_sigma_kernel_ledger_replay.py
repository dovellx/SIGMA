"""Ledger schema, atomic JSONL writes, and digest-pair replay."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from sigma_kernel import (
    BooleanAnswer,
    BooleanQuestion,
    DecisionEngine,
    DecisionSpec,
    FakeJudgeProvider,
    JsonlLedger,
    JudgeError,
    JudgmentContext,
    JudgmentOutcomeRecord,
    JudgmentRecord,
    LedgerWriteError,
    MemoryLedger,
    ProviderResponse,
    ReplayJudgeProvider,
)
from sigma_kernel.ledger import utc_timestamp


def _record(**overrides: object) -> JudgmentRecord:
    payload: dict[str, object] = {
        "spec_id": "spec",
        "spec_version": 1,
        "mode": "active",
        "outcome": "allow",
        "source": "judge",
        "has_judged": True,
        "judged": "allow",
        "differs": False,
        "state_digest": "a" * 64,
        "questions_digest": "b" * 64,
    }
    payload.update(overrides)
    return JudgmentRecord.model_validate(payload)


def _spec(prompt: str = "safe?") -> DecisionSpec[str, str]:
    return DecisionSpec(
        id="spec",
        build_state=lambda item: {"text": item},
        policy=lambda answers, item: "yes" if answers["q"].probability >= 0.5 else "no",  # type: ignore[attr-defined]
        fallback=lambda item: "fallback",
        questions=(BooleanQuestion(id="q", prompt=prompt),),
    )


def test_outcome_records_enforce_invariants() -> None:
    permission = JudgmentOutcomeRecord(
        ledger_id="dec-1",
        spec_id="spec",
        outcome_kind="permission",
        tool_call_id="call-1",
        tool_name="bash",
        answer="once",
        waited_ms=12,
        late=False,
    )
    mark = JudgmentOutcomeRecord(
        ledger_id="dec-1",
        spec_id="spec",
        outcome_kind="mark",
        spec_version=1,
        mark="wrong",
        note="too broad",
    )
    followed = JudgmentOutcomeRecord(
        ledger_id="dec-1",
        spec_id="spec",
        outcome_kind="followed",
        followed="acted",
        calls=2,
    )
    refetch = JudgmentOutcomeRecord(
        ledger_id="dec-1",
        spec_id="spec",
        outcome_kind="refetch",
        source="archive",
        tool_name="bash",
        chars=1200,
    )
    for record in (permission, mark, followed, refetch):
        line = json.loads(record.model_dump_json())
        assert line["ledger_id"] == "dec-1"
        assert line["kind"] == "sigma.outcome"
    with pytest.raises(ValidationError):
        JudgmentOutcomeRecord(
            ledger_id="dec-1",
            spec_id="spec",
            outcome_kind="permission",
            tool_call_id="call-1",
            tool_name="bash",
            answer="once",
            waited_ms=-1,
        )
    with pytest.raises(ValidationError):
        JudgmentOutcomeRecord(
            ledger_id="dec-1",
            spec_id="spec",
            outcome_kind="followed",
            followed="ended",
            calls=2,
        )
    with pytest.raises(ValidationError):
        JudgmentOutcomeRecord(
            ledger_id="dec-1",
            spec_id="spec",
            outcome_kind="refetch",
            source="archive",
            tool_name="bash",
            chars=-5,
        )


@pytest.mark.anyio
async def test_memory_fifo_and_jsonl_append_are_atomic(tmp_path: Path) -> None:
    memory = MemoryLedger(capacity=3)
    for index in range(4):
        await memory.write(_record(outcome=f"row-{index}"))
    outcome = JudgmentOutcomeRecord(
        ledger_id="dec-1",
        spec_id="spec",
        outcome_kind="mark",
        spec_version=1,
        mark="wrong",
    )
    await memory.write(outcome)
    assert len(memory.records) == 3
    assert memory.records[0].outcome == "row-2"  # type: ignore[union-attr]
    assert [record.outcome for record in memory.decisions()] == ["row-2", "row-3"]

    path = tmp_path / "nested" / "session.ledger.jsonl"
    ledger = JsonlLedger(path)
    assert not path.exists()
    records = [_record(outcome=f"n-{index}") for index in range(20)]
    await asyncio.gather(*(ledger.write(record) for record in records))
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 20
    assert [json.loads(line)["outcome"] for line in lines] == [f"n-{index}" for index in range(20)]


@pytest.mark.anyio
async def test_records_capture_identity_redaction_and_batch_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "custom-token-987654321"
    monkeypatch.setenv("MY_API_KEY", secret)
    script = {"value": 0.9}
    gate = asyncio.Event()

    async def provider(request: object, signal: object) -> ProviderResponse:
        del signal
        if script["value"] < 0:
            await gate.wait()
            raise JudgeError("timeout", "slow")
        return ProviderResponse(
            answers={"q": BooleanAnswer(probability=float(script["value"]), judge="llm")},
            provider_id="fake",
            model_id="m",
        )

    ledger = MemoryLedger()
    origin = {"turn_index": 2}
    engine = DecisionEngine(
        FakeJudgeProvider(provider),
        ledger=ledger,
        default_mode="active",
        record_state=False,
    )
    task = asyncio.create_task(
        engine.decide(
            _spec(),
            secret,
            context=JudgmentContext(
                session_id="sess-9",
                agent_id="sub-1",
                parent_id="main",
                run_id="run-42",
                origin=origin,
            ),
        )
    )
    await asyncio.sleep(0)
    origin["turn_index"] = 3
    result = await task
    record = ledger.decisions()[-1]
    assert result.outcome == "yes"
    assert UUID(record.id).version == 4
    assert record.timestamp.endswith("Z")
    assert len(record.timestamp) == len(utc_timestamp())
    assert record.origin == {"turn_index": 2}
    assert record.agent_id == "sub-1"
    assert record.run_id == "run-42"
    assert record.state is None
    assert record.state_digest and len(record.state_digest) == 64
    assert secret not in (record.state_digest or "")

    visible = DecisionEngine(
        FakeJudgeProvider(provider),
        ledger=MemoryLedger(),
        default_mode="active",
        record_state=True,
    )
    script["value"] = -1
    timed = asyncio.create_task(
        visible.decide(
            _spec(), f"prefix {secret}", context=JudgmentContext(origin={"turn_index": 1})
        )
    )
    await asyncio.sleep(0)
    gate.set()
    timed_result = await timed
    timed_record = visible_ledger(visible)
    assert timed_result.reason == "error:timeout"
    assert timed_record.state_digest
    assert timed_record.state is not None
    assert secret not in json.dumps(timed_record.state)

    async def unused(request: object, signal: object) -> ProviderResponse:
        del request, signal
        raise AssertionError("nan state must fail before the judge")

    nan_ledger = JsonlLedger(tmp_path / "nan.ledger.jsonl")
    nan_engine = DecisionEngine(FakeJudgeProvider(unused), ledger=nan_ledger, record_state=True)

    def nan_state(item: str) -> float:
        del item
        return float("nan")

    nan_spec = DecisionSpec(
        id="nan",
        build_state=nan_state,
        policy=lambda answers, item: "no",
        fallback=lambda item: "fallback",
        questions=(BooleanQuestion(id="q", prompt="q"),),
    )
    nan_result = await nan_engine.decide(nan_spec, "x", context=JudgmentContext())
    line = (tmp_path / "nan.ledger.jsonl").read_text(encoding="utf-8").strip()
    payload = json.loads(line)
    assert nan_result.reason == "error:bad_request"
    assert payload["reason"] == "error:bad_request"
    assert "state" not in payload
    assert "state_digest" not in payload


def visible_ledger(engine: DecisionEngine) -> JudgmentRecord:
    ledger = engine._ledger
    assert isinstance(ledger, MemoryLedger)
    return ledger.decisions()[-1]


@pytest.mark.anyio
async def test_batch_boundaries_and_replay_fifo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = iter([0.9, 0.1, 0.4])

    async def respond(request: object, signal: object) -> ProviderResponse:
        del signal
        probability = next(values)
        judge = "rule" if probability == 0.9 else "llm"
        return ProviderResponse(
            answers={"q": BooleanAnswer(probability=probability, judge=judge)},
            provider_id="recorded",
            model_id="m",
        )

    secret = "custom-token-987654321"
    monkeypatch.setenv("APP_TOKEN", secret)
    ledger = MemoryLedger()
    engine = DecisionEngine(FakeJudgeProvider(respond), ledger=ledger, default_mode="active")
    context = JudgmentContext(origin={"turn_index": 1})
    await engine.decide(_spec(), secret, context=context)
    await engine.decide(_spec(), secret, context=context)
    await engine.decide(_spec("other?"), "other-state", context=context)
    await ledger.write(
        JudgmentOutcomeRecord(
            ledger_id="ignored",
            spec_id="spec",
            outcome_kind="followed",
            followed="ended",
            calls=0,
        )
    )
    monkeypatch.delenv("APP_TOKEN", raising=False)
    replay = ReplayJudgeProvider(ledger.records)
    replay_engine = DecisionEngine(replay, ledger=MemoryLedger(), default_mode="active")
    second = await replay_engine.decide(_spec("other?"), "other-state", context=context)
    first = await replay_engine.decide(_spec(), secret, context=context)
    third = await replay_engine.decide(_spec(), secret, context=context)
    exhausted = await replay_engine.decide(_spec(), secret, context=context)
    changed = await replay_engine.decide(_spec("rewritten?"), secret, context=context)
    assert second.outcome == "no"
    assert first.outcome == "yes"
    assert first.source == "rule"
    assert first.answers is not None
    assert first.answers["q"].judge == "rule"
    assert third.outcome == "no"
    assert exhausted.answers is not None
    assert exhausted.answers["q"].judge == "unavailable"
    assert changed.answers is not None
    assert changed.answers["q"].judge == "unavailable"
    reasons = [miss.reason for miss in replay.misses()]
    assert reasons == ["exhausted", "unmatched"]
    assert replay.unused() == []

    batch_ledger = MemoryLedger()
    batch_engine = DecisionEngine(
        FakeJudgeProvider(respond),
        ledger=batch_ledger,
        default_mode="active",
    )

    async def constant(request: object, signal: object) -> ProviderResponse:
        del signal
        return ProviderResponse(
            answers={"q": BooleanAnswer(probability=0.9, judge="rule")},
            provider_id="rule",
            model_id="rule",
        )

    batch_engine = DecisionEngine(
        FakeJudgeProvider(constant), ledger=batch_ledger, default_mode="active"
    )
    small = DecisionSpec(
        id="batch",
        build_state=lambda item: {"item": item},
        policy=lambda answers, item: "yes",
        fallback=lambda item: "fallback",
        questions=(BooleanQuestion(id="q", prompt="q"),),
    )
    await batch_engine.decide_many(small, [f"item-{index}" for index in range(4)], context=context)
    small_record = batch_ledger.decisions()[-1]
    assert small_record.batch is not None
    assert small_record.batch.size == 4
    assert small_record.batch.state_digests is not None
    assert small_record.state_digest is None
    assert small_record.differs == (small_record.batch.differs > 0)
    await batch_engine.decide_many(small, [f"big-{index}" for index in range(20)], context=context)
    large_record = batch_ledger.decisions()[-1]
    assert large_record.batch is not None
    assert large_record.batch.size == 20
    assert large_record.batch.state_digests is None
    assert large_record.batch.answers is None
    off_engine = DecisionEngine(
        FakeJudgeProvider(constant), ledger=batch_ledger, default_mode="off"
    )
    before = len(batch_ledger.records)
    await off_engine.decide_many(small, ["a", "b", "c"], context=context)
    assert len(batch_ledger.records) == before


@pytest.mark.anyio
async def test_composite_ledger_isolates_failing_sinks() -> None:
    from sigma_kernel import CompositeLedger, DecisionEngine

    class _Boom:
        async def write(self, record: object) -> None:
            del record
            raise OSError("disk full")

    memory = MemoryLedger()
    composite = CompositeLedger([_Boom(), memory])
    engine = DecisionEngine(
        FakeJudgeProvider(
            lambda request, signal: ProviderResponse(
                answers={"q": BooleanAnswer(probability=0.9, judge="llm")},
                provider_id="fake",
            )
        ),
        ledger=composite,
        default_mode="active",
    )
    result = await engine.decide(_spec(), "ok", context=JudgmentContext())
    assert result.outcome == "yes"
    assert engine.stats.ledger_errors == 1
    assert isinstance(engine.stats.last_ledger_error, OSError)
    assert any(warning.type == "ledger_write_failed" for warning in result.warnings)
    assert memory.decisions()
    with pytest.raises(LedgerWriteError):
        await composite.write(_record())
