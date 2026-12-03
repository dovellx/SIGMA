"""Identity stamping, judgment events, sidecar ledgers, and RPC null handling."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from io import StringIO
from pathlib import Path

import pytest
import typer
from pydantic import ValidationError

from pi_event_helpers import assistant_done, assistant_error, assistant_start, tool_call_end
from sigma_kernel import (
    BooleanAnswer,
    BooleanQuestion,
    DecisionEngine,
    DecisionSpec,
    FakeJudgeProvider,
    JudgmentContext,
    JudgmentOutcomeRecord,
    JudgmentRecord,
    ProviderResponse,
)
from tau_agent.events import (
    AgentStartEvent,
    MessageEndEvent,
    MessageStartEvent,
    ToolExecutionStartEvent,
)
from tau_agent.events import JudgmentRecordedEvent as AgentJudgmentEvent
from tau_agent.harness import AgentHarness, AgentHarnessConfig
from tau_agent.messages import AssistantMessage, ToolCall, ToolResultMessage, UserMessage
from tau_agent.provider_events import AssistantDoneEvent
from tau_agent.session import InMemorySessionStorage, JsonlSessionStorage
from tau_agent.tools import AgentTool, AgentToolResult
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_coding import BuiltInExtension
from tau_coding.events import (
    AgentSettledEvent,
    AutoRetryEndEvent,
    AutoRetryStartEvent,
    CompactionEndEvent,
    CompactionStartEvent,
    QueueUpdateEvent,
    SessionAgentEndEvent,
    ThinkingLevelChangedEvent,
)
from tau_coding.extensions import ExtensionAPI, ExtensionRuntime
from tau_coding.extensions.api import TurnEndEvent, TurnStartEvent
from tau_coding.paths import TauPaths
from tau_coding.project_trust import ProjectTrustRequest, TrustChoice
from tau_coding.provider_config import OpenAICompatibleProviderConfig, ProviderSettings
from tau_coding.rendering import FinalTextRenderer, JsonEventRenderer, TranscriptRenderer
from tau_coding.resources import TauResourcePaths
from tau_coding.rpc import RpcServer, _jsonable
from tau_coding.session import CodingSession, CodingSessionConfig
from tau_coding.session_manager import SessionManager, validate_session_id


class _Token:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def is_cancelled(self) -> bool:
        return self.cancelled


def test_identity_fields_and_judgment_event_schema_are_backward_compatible() -> None:
    assert AgentStartEvent().agent_id is None
    assert AgentStartEvent().run_id is None
    assert TurnStartEvent(turn_index=0, timestamp=1).parent_id is None
    event = AgentJudgmentEvent(
        ledger_id="led-1",
        spec_id="tool.risk",
        spec_version=1,
        mode="shadow",
        outcome="allow",
        source="judge",
        differs=False,
        latency_ms=1.5,
    )
    payload = event.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert payload["type"] == "judgment_recorded"
    assert "state" not in payload
    assert "questions" not in payload
    assert set(JudgmentRecord.model_fields) >= {
        "source",
        "mode",
        "outcome",
        "judged",
        "differs",
        "reason",
    }
    with pytest.raises(ValidationError):
        AgentJudgmentEvent(
            ledger_id="led-1",
            spec_id="tool.risk",
            spec_version=1,
            mode="shadow",
            outcome="allow",
            source="judge",
            differs=False,
            latency_ms=1.0,
            state={"secret": "no"},  # type: ignore[call-arg]
        )


def test_rpc_jsonable_omits_event_nulls_and_keeps_response_nulls() -> None:
    dumped = _jsonable(AgentStartEvent(agent_id="main", run_id="r-1"))
    assert isinstance(dumped, dict)
    assert dumped["agentId"] == "main"
    assert dumped["runId"] == "r-1"
    assert "parentId" not in dumped
    assert _jsonable({"value": None, "ok": True}) == {"value": None, "ok": True}


def test_validate_session_id_rejects_ledger_suffix_and_archive() -> None:
    with pytest.raises(ValueError):
        validate_session_id("foo.ledger")
    with pytest.raises(ValueError):
        validate_session_id("Default.LEDGER")
    with pytest.raises(ValueError):
        validate_session_id("archive")


@pytest.mark.anyio
async def test_harness_stamps_run_id_and_merges_emit_once() -> None:
    provider = FakeProvider([[assistant_start(), assistant_done(AssistantMessage(content="ok"))]])
    harness = AgentHarness(
        AgentHarnessConfig(
            provider=provider,
            model="fake",
            system="s",
            agent_id="worker-2",
            parent_id="main",
        )
    )
    stream = harness.prompt("go", run_id="run-fixed")
    assert harness._active_run_id == "run-fixed"
    notifications: list[str] = []

    async def listener(event: object) -> None:
        if getattr(event, "type", None) == "judgment_recorded":
            notifications.append("judgment")
        if getattr(event, "type", None) == "message_end" and notifications == []:
            await harness.emit_event(
                AgentJudgmentEvent(
                    ledger_id="l1",
                    spec_id="spec",
                    spec_version=1,
                    mode="active",
                    outcome="yes",
                    source="rule",
                    differs=False,
                    latency_ms=0.0,
                    run_id="run-fixed",
                )
            )

    harness.subscribe(listener)
    events = [event async for event in stream]
    judgments = [event for event in events if isinstance(event, AgentJudgmentEvent)]
    assert len(judgments) == 1
    assert notifications == ["judgment"]
    assert judgments[0].run_id == "run-fixed"
    assert events[0].agent_id == "worker-2"
    assert events[0].parent_id == "main"
    assert events[0].run_id == "run-fixed"

    late_seen: list[str | None] = []

    def remember(event: object) -> None:
        if isinstance(event, AgentJudgmentEvent):
            late_seen.append(event.run_id)

    exploding = harness.subscribe(lambda event: (_ for _ in ()).throw(RuntimeError("boom")))
    del exploding
    harness.subscribe(remember)
    await harness.emit_event(
        AgentJudgmentEvent(
            ledger_id="late",
            spec_id="spec",
            spec_version=1,
            mode="shadow",
            outcome="yes",
            source="judge",
            differs=False,
            latency_ms=0.0,
            run_id="run_1",
        )
    )
    assert late_seen == ["run_1"]


@pytest.mark.anyio
async def test_coding_session_run_identity_sidecar_and_engine_ownership(tmp_path: Path) -> None:
    tau_home = tmp_path / "tau-home"
    tau_home.mkdir()
    manager = SessionManager(TauPaths(home=tau_home, agents_home=tmp_path / "agents"))
    record = manager.create_session(cwd=tmp_path, model="fake")
    provider = FakeProvider([[assistant_start(), assistant_done(AssistantMessage(content="done"))]])

    async def respond(request: object, signal: object) -> ProviderResponse:
        del signal
        return ProviderResponse(
            answers={
                question.id: BooleanAnswer(probability=0.9, judge="llm")
                for question in request.questions  # type: ignore[attr-defined]
            },
            provider_id="fake",
            model_id="fake",
        )

    engine = DecisionEngine(FakeJudgeProvider(respond), default_mode="active")
    session = await CodingSession.load(
        CodingSessionConfig(
            provider=provider,
            model="fake",
            storage=JsonlSessionStorage(record.path),
            cwd=tmp_path,
            session_id=record.id,
            session_manager=manager,
            resource_paths=TauResourcePaths(root=tau_home, agents_root=None),
            decision_engine=engine,
            owns_decision_engine=False,
            agent_id="main",
        )
    )
    captured: list[object] = []

    def snapshot(event: object) -> None:
        if getattr(event, "type", None) == "turn_start":
            captured.append(session.build_judgment_context())

    session._harness.subscribe(snapshot)
    events = [event async for event in session.prompt("hello")]
    run_ids = {event.run_id for event in events if isinstance(event, SessionAgentEndEvent)}
    assert len(run_ids) == 1
    run_id = next(iter(run_ids))
    assert run_id
    assert all(event.run_id == run_id for event in events if getattr(event, "run_id", None))
    assert captured and captured[0].run_id == run_id  # type: ignore[attr-defined]
    assert captured[0].origin == {"turn_index": 0}  # type: ignore[attr-defined]

    spec = DecisionSpec(
        id="spec",
        build_state=lambda item: {"text": item},
        policy=lambda answers, item: "yes",
        fallback=lambda item: "fallback",
        questions=(BooleanQuestion(id="q", prompt="q"),),
    )
    await engine.decide(spec, "hello", context=session.build_judgment_context())
    ledger_path = record.path.with_name(f"{record.path.stem}.ledger.jsonl")
    assert ledger_path.is_file()
    assert "hello" in ledger_path.read_text(encoding="utf-8") or ledger_path.stat().st_size > 0

    assert session._active_run_id is None

    isolated_dir = tmp_path / "isolated-memory"
    isolated_dir.mkdir()
    isolated_engine = DecisionEngine(FakeJudgeProvider(respond), default_mode="active")
    memory = await CodingSession.load(
        CodingSessionConfig(
            provider=FakeProvider([]),
            model="fake",
            storage=InMemorySessionStorage(),
            cwd=isolated_dir,
            decision_engine=isolated_engine,
            owns_decision_engine=False,
        )
    )
    await isolated_engine.decide(spec, "memory", context=memory.build_judgment_context())
    assert list(isolated_dir.rglob("*.ledger.jsonl")) == []
    assert memory.sidecar_ledger() is not None
    await memory.aclose()
    await isolated_engine.decide(spec, "still-open", context=JudgmentContext())
    await session.aclose()


@pytest.mark.anyio
async def test_default_sidecar_session_switch_and_candidate_rollback(tmp_path: Path) -> None:
    tau_home = tmp_path / "home"
    tau_home.mkdir()
    main_cwd = tmp_path / "main-cwd"
    main_cwd.mkdir()
    paths = TauPaths(home=tau_home, agents_home=tmp_path / "agents")
    manager = SessionManager(paths)
    default_record = manager.get_or_create_default_session(cwd=main_cwd, model="fake")
    other_cwd = tmp_path / "untrusted-other"
    other_cwd.mkdir()
    other_record = manager.create_session(cwd=other_cwd, model="fake")

    async def respond(request: object, signal: object) -> ProviderResponse:
        del signal
        return ProviderResponse(
            answers={
                question.id: BooleanAnswer(probability=0.9, judge="llm")
                for question in request.questions  # type: ignore[attr-defined]
            },
            provider_id="fake",
            model_id="fake",
        )

    spec = DecisionSpec(
        id="switch.spec",
        build_state=lambda item: {"item": item},
        policy=lambda answers, item: "yes",
        fallback=lambda item: "fallback",
        questions=(BooleanQuestion(id="q", prompt="q"),),
    )
    engine = DecisionEngine(FakeJudgeProvider(respond), default_mode="active")
    session = await CodingSession.load(
        CodingSessionConfig(
            provider=FakeProvider([]),
            model="fake",
            storage=JsonlSessionStorage(default_record.path),
            cwd=main_cwd,
            session_id=default_record.id,
            session_manager=manager,
            resource_paths=TauResourcePaths(root=tau_home, agents_root=None),
            decision_engine=engine,
            owns_decision_engine=False,
            trust_override="trusted",
        )
    )
    default_before = (
        default_record.path.read_text(encoding="utf-8") if default_record.path.exists() else ""
    )
    await engine.decide(spec, "on-default", context=session.build_judgment_context())
    default_ledger = default_record.path.with_name("default.ledger.jsonl")
    assert default_ledger.is_file()
    assert (
        default_record.path.read_text(encoding="utf-8") if default_record.path.exists() else ""
    ) == default_before

    await session.new_session()
    new_session_id = session.session_id
    assert new_session_id is not None and new_session_id != default_record.id
    switched_events: list[AgentJudgmentEvent] = []
    session._harness.subscribe(
        lambda ev: switched_events.append(ev) if isinstance(ev, AgentJudgmentEvent) else None
    )
    await engine.decide(spec, "on-new", context=session.build_judgment_context())
    new_storage = session.storage
    assert isinstance(new_storage, JsonlSessionStorage)
    new_ledger = new_storage.path.with_name(f"{new_storage.path.stem}.ledger.jsonl")
    assert new_ledger.is_file()
    assert len(switched_events) == 1

    await session.resume(other_record.id)
    resumed_events: list[AgentJudgmentEvent] = []
    session._harness.subscribe(
        lambda ev: resumed_events.append(ev) if isinstance(ev, AgentJudgmentEvent) else None
    )
    await engine.decide(spec, "on-resumed", context=session.build_judgment_context())
    other_ledger = other_record.path.with_name(f"{other_record.path.stem}.ledger.jsonl")
    assert other_ledger.is_file()
    assert len(resumed_events) == 1

    rollback_cwd = tmp_path / "rollback-cwd"
    rollback_cwd.mkdir()
    (rollback_cwd / ".sigma" / "extensions").mkdir(parents=True)
    (rollback_cwd / ".sigma" / "extensions" / "ext.py").write_text(
        "def setup(tau):\n    pass\n",
        encoding="utf-8",
    )
    rollback_record = manager.create_session(cwd=rollback_cwd, model="fake")

    async def cancel_trust(request: ProjectTrustRequest) -> TrustChoice | None:
        del request
        return None

    rollback_session = await CodingSession.load(
        CodingSessionConfig(
            provider=FakeProvider([]),
            model="fake",
            storage=JsonlSessionStorage(default_record.path),
            cwd=main_cwd,
            session_id=default_record.id,
            session_manager=manager,
            resource_paths=TauResourcePaths(root=tau_home, agents_root=None),
            decision_engine=engine,
            owns_decision_engine=False,
            project_extensions_enabled=True,
            trust_interactive=True,
            trust_prompt=cancel_trust,
        )
    )
    with pytest.raises(ValueError, match="cancelled"):
        await rollback_session.resume(rollback_record.id)
    assert not engine._closed
    after_rollback = await engine.decide(spec, "still-alive", context=JudgmentContext())
    assert after_rollback.outcome == "yes"
    await rollback_session.aclose()
    await session.aclose()


@pytest.mark.anyio
async def test_extension_turn_hooks_and_harness_cancel_repair_carry_triad(tmp_path: Path) -> None:
    seen_turns: list[TurnStartEvent | TurnEndEvent] = []

    def setup(tau: ExtensionAPI) -> None:
        tau.on("turn_start", lambda ev, _ctx: seen_turns.append(ev))
        tau.on("turn_end", lambda ev, _ctx: seen_turns.append(ev))

    runtime = ExtensionRuntime(
        built_in_extensions=(BuiltInExtension(name="turn-triad", setup=setup),),
        paths=TauPaths(home=tmp_path / "home", agents_home=tmp_path / "agents"),
    )
    runtime.load(
        TauResourcePaths(root=tmp_path / "home", cwd=tmp_path, agents_root=tmp_path / "agents"),
        include_resource_dirs=False,
        include_user_dir=False,
    )
    harness = AgentHarness(
        AgentHarnessConfig(
            provider=FakeProvider(
                [[assistant_start(), assistant_done(AssistantMessage(content="ok"))]]
            ),
            model="fake",
            system="s",
            agent_id="worker-1",
            parent_id="main",
        )
    )
    runtime.attach_harness_listener(harness.subscribe)
    _ = [event async for event in harness.prompt("check", run_id="run-ext")]
    await runtime.aclose()
    assert len(seen_turns) == 2
    assert isinstance(seen_turns[0], TurnStartEvent)
    assert isinstance(seen_turns[1], TurnEndEvent)
    for turn_event in seen_turns:
        assert turn_event.agent_id == "worker-1"
        assert turn_event.parent_id == "main"
        assert turn_event.run_id == "run-ext"

    tool_started = asyncio.Event()
    release = asyncio.Event()

    async def hang_tool(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: object = None,
        on_update: object = None,
    ) -> AgentToolResult:
        del tool_call_id, arguments, signal, on_update
        tool_started.set()
        await release.wait()
        return AgentToolResult(content="done")

    tool = AgentTool(
        name="hang",
        label="Hang",
        description="Hang until cancelled.",
        parameters={"type": "object"},
        execute_fn=hang_tool,
    )
    call = ToolCall(id="call-1", name="hang", arguments={})
    cancel_harness = AgentHarness(
        AgentHarnessConfig(
            provider=FakeProvider(
                [
                    [
                        assistant_start(),
                        tool_call_end(call),
                        assistant_done(AssistantMessage(content=[call]), "toolUse"),
                    ]
                ]
            ),
            model="fake",
            system="s",
            tools=[tool],
            agent_id="worker-2",
            parent_id="main",
        )
    )
    notified: list[object] = []
    cancel_harness.subscribe(notified.append)

    async def consume() -> None:
        async for _event in cancel_harness.prompt("go", run_id="run-cancel"):
            pass

    task = asyncio.create_task(consume())
    await tool_started.wait()
    cancel_harness.cancel()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    repairs = [
        ev
        for ev in notified
        if isinstance(ev, MessageStartEvent | MessageEndEvent)
        and isinstance(ev.message, ToolResultMessage)
    ]
    assert len(repairs) == 2
    for repair_ev in repairs:
        assert repair_ev.agent_id == "worker-2"
        assert repair_ev.parent_id == "main"
        assert repair_ev.run_id == "run-cancel"


@pytest.mark.anyio
async def test_coding_session_overflow_turns_mid_run_guards_and_idle_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    tau_home = tmp_path / "home"
    tau_home.mkdir()
    call = ToolCall(id="t1", name="echo", arguments={})

    async def echo_exec(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: object = None,
        on_update: object = None,
    ) -> AgentToolResult:
        del tool_call_id, arguments, signal, on_update
        return AgentToolResult(content="ok")

    echo_tool = AgentTool(
        name="echo",
        label="Echo",
        description="Echo.",
        parameters={"type": "object"},
        execute_fn=echo_exec,
    )
    large_prompt = "Collect context.\n" + ("old context " * 12_000)
    provider = FakeProvider(
        [
            [
                assistant_start(model="gpt"),
                tool_call_end(call),
                assistant_done(AssistantMessage(content=[call]), "toolUse"),
            ],
            [assistant_start(model="gpt"), assistant_done(AssistantMessage(content="First done"))],
            [assistant_start(model="gpt"), assistant_done(AssistantMessage(content="Second done"))],
            [assistant_error(message="This model's maximum context length was exceeded.")],
            [
                assistant_start(model="gpt"),
                assistant_done(AssistantMessage(content="Summary text")),
            ],
            [assistant_start(model="gpt"), assistant_done(AssistantMessage(content="Recovered"))],
            [assistant_start(model="gpt"), assistant_done(AssistantMessage(content="More old"))],
            [assistant_start(model="gpt"), assistant_done(AssistantMessage(content="Recent"))],
            [
                assistant_start(model="gpt"),
                assistant_done(AssistantMessage(content="Manual summary")),
            ],
        ]
    )
    openai_cfg = OpenAICompatibleProviderConfig(
        name="openai",
        models=("gpt",),
        default_model="gpt",
        thinking_levels=("off", "low"),
        thinking_models=("gpt",),
    )
    settings = ProviderSettings(default_provider="openai", providers=(openai_cfg,))
    session = await CodingSession.load(
        CodingSessionConfig(
            provider=provider,
            model="gpt",
            provider_name="openai",
            provider_settings=settings,
            runtime_provider_config=openai_cfg,
            storage=JsonlSessionStorage(tmp_path / "turns.jsonl"),
            cwd=tmp_path,
            tools=[echo_tool],
            resource_paths=TauResourcePaths(root=tau_home, agents_root=None),
            agent_id="worker-a",
            parent_id="coord",
        )
    )
    session._harness.config.provider = provider
    turn_indices: list[int] = []
    mid_run_queue_events: list[QueueUpdateEvent] = []

    async def observe_mid_run() -> None:
        async for ev in session.prompt(large_prompt):
            if isinstance(ev, ToolExecutionStartEvent):
                turn_indices.append(
                    int(session.build_judgment_context().origin["turn_index"])  # type: ignore[index, arg-type]
                )
                active_before = session._active_run_id
                assert active_before is not None
                with pytest.raises(RuntimeError, match="already running"):
                    async for _ in session.continue_():
                        pass
                assert session._active_run_id == active_before
                async for q_ev in session.prompt("steer note", streaming_behavior="steer"):
                    if isinstance(q_ev, QueueUpdateEvent):
                        mid_run_queue_events.append(q_ev)
                async for q_ev in session.prompt("follow note", streaming_behavior="follow_up"):
                    if isinstance(q_ev, QueueUpdateEvent):
                        mid_run_queue_events.append(q_ev)
                session.clear_queued_messages()
            elif (
                isinstance(ev, MessageEndEvent) and getattr(ev.message, "text", "") == "First done"
            ):
                turn_indices.append(
                    int(session.build_judgment_context().origin["turn_index"])  # type: ignore[index, arg-type]
                )

    await observe_mid_run()
    assert turn_indices == [0, 1]
    assert len(mid_run_queue_events) == 2
    assert mid_run_queue_events[0].run_id == mid_run_queue_events[1].run_id
    assert mid_run_queue_events[0].agent_id == "worker-a"
    assert mid_run_queue_events[0].parent_id == "coord"

    _ = [ev async for ev in session.prompt("Keep recent context.")]
    overflow_events = [ev async for ev in session.prompt("Trigger overflow.")]
    session_own = [
        ev
        for ev in overflow_events
        if isinstance(
            ev,
            SessionAgentEndEvent
            | CompactionStartEvent
            | CompactionEndEvent
            | AutoRetryStartEvent
            | AutoRetryEndEvent
            | AgentSettledEvent,
        )
    ]
    assert any(isinstance(ev, CompactionStartEvent) for ev in session_own)
    assert any(isinstance(ev, AutoRetryStartEvent) for ev in session_own)
    overflow_run_ids = {ev.run_id for ev in session_own}
    assert len(overflow_run_ids) == 1
    overflow_run_id = next(iter(overflow_run_ids))
    assert overflow_run_id is not None
    assert all(ev.agent_id == "worker-a" and ev.parent_id == "coord" for ev in session_own)

    idle_ext_events: list[ThinkingLevelChangedEvent] = []
    orig_emit = session._extension_runtime.emit_event

    async def spy_emit(event: object) -> None:
        if isinstance(event, ThinkingLevelChangedEvent):
            idle_ext_events.append(event)
        await orig_emit(event)

    session._extension_runtime.emit_event = spy_emit  # type: ignore[method-assign]
    session._harness.config.provider = provider
    orig_refresh = session._refresh_runtime_provider
    session._refresh_runtime_provider = lambda: None  # type: ignore[method-assign]
    try:
        await session.set_thinking_level("low", persist_preference=False)
    finally:
        session._refresh_runtime_provider = orig_refresh  # type: ignore[method-assign]
    assert len(idle_ext_events) == 1
    assert idle_ext_events[0].run_id is None
    assert idle_ext_events[0].agent_id == "worker-a"
    assert idle_ext_events[0].parent_id == "coord"

    _ = [ev async for ev in session.prompt(large_prompt)]
    _ = [ev async for ev in session.prompt("Keep newest turn.")]
    diag_run_ids: list[str] = []
    orig_diag = session._diagnostic_context

    def spy_diag(run_id: str | None = None) -> object:
        ctx = orig_diag(run_id=run_id)
        diag_run_ids.append(ctx.run_id)
        return ctx

    session._diagnostic_context = spy_diag  # type: ignore[method-assign]
    compacted_msg = await session.compact()
    assert "Compacted" in compacted_msg
    assert diag_run_ids and diag_run_ids[-1] != overflow_run_id
    await session.aclose()


@pytest.mark.anyio
async def test_mid_run_bridge_sanitization_and_json_rpc_wire_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JUDGE_SECRET_TOKEN", "secret-token-value-12345")

    async def respond(request: object, signal: object) -> ProviderResponse:
        del signal
        return ProviderResponse(
            answers={
                question.id: BooleanAnswer(probability=0.9, judge="rule")
                for question in request.questions  # type: ignore[attr-defined]
            },
            provider_id="rule",
            model_id="rule",
        )

    spec = DecisionSpec(
        id="tool.risk",
        build_state=lambda item: {"cmd": item},
        policy=lambda answers, item: "allow",
        fallback=lambda item: "ask",
        questions=(BooleanQuestion(id="q", prompt="safe?"),),
    )

    async def build_and_attach(name: str) -> tuple[CodingSession, DecisionEngine]:
        eng = DecisionEngine(FakeJudgeProvider(respond), default_mode="active", record_state=True)
        prov = FakeProvider(
            [
                [
                    assistant_start(model="fake"),
                    assistant_done(AssistantMessage(content="ok", model="fake")),
                ]
            ]
        )
        sess = await CodingSession.load(
            CodingSessionConfig(
                provider=prov,
                model="fake",
                system="s",
                storage=JsonlSessionStorage(tmp_path / f"{name}.jsonl"),
                cwd=tmp_path,
                decision_engine=eng,
                owns_decision_engine=False,
                agent_id="main",
            )
        )

        async def trigger_on_start(event: object) -> None:
            if getattr(event, "type", None) == "turn_start":
                res = await eng.decide(
                    spec,
                    "run secret-token-value-12345",
                    context=sess.build_judgment_context(),
                )
                assert eng._ledger is not None
                await eng._ledger.write(
                    JudgmentOutcomeRecord(
                        ledger_id=res.ledger_id or "led-1",
                        spec_id="tool.risk",
                        outcome_kind="followed",
                        followed="ended",
                        calls=0,
                    )
                )

        sess._harness.subscribe(trigger_on_start)
        return sess, eng

    json_lines: list[str] = []
    monkeypatch.setattr(typer, "echo", lambda line, **kwargs: json_lines.append(str(line)))
    json_session, _ = await build_and_attach("json-mode")
    json_renderer = JsonEventRenderer()
    plain_renderer = FinalTextRenderer()
    transcript_renderer = TranscriptRenderer()
    async for ev in json_session.prompt("hi"):
        json_renderer.render(ev)
        plain_renderer.render(ev)
        transcript_renderer.render(ev)
    assert json_renderer.finish() is True
    await json_session.aclose()

    rpc_session, _ = await build_and_attach("rpc-mode")
    stdin = StringIO('{"id":"1","type":"get_state"}\n{"id":"2","type":"prompt","message":"hi"}\n')
    stdout = StringIO()
    await RpcServer(rpc_session, stdin=stdin, stdout=stdout).run()

    json_events = [json.loads(line) for line in json_lines]
    rpc_records = [json.loads(line) for line in stdout.getvalue().splitlines() if line]
    state_resp = next(rec for rec in rpc_records if rec.get("id") == "1")
    assert "sessionName" in state_resp["data"]
    assert state_resp["data"]["sessionName"] is None

    rpc_events = [rec for rec in rpc_records if rec.get("type") != "response"]
    assert [ev["type"] for ev in json_events] == [ev["type"] for ev in rpc_events]
    judgment_json = [ev for ev in json_events if ev["type"] == "judgment_recorded"]
    judgment_rpc = [ev for ev in rpc_events if ev["type"] == "judgment_recorded"]
    assert len(judgment_json) == 1 and len(judgment_rpc) == 1
    for j_ev in (judgment_json[0], judgment_rpc[0]):
        assert j_ev["agentId"] == "main"
        assert "runId" in j_ev
        assert "parentId" not in j_ev
        assert "state" not in j_ev
        assert "questions" not in j_ev
        assert "reason" not in j_ev
        assert "batchSize" not in j_ev
    for j_item, r_item in zip(json_events, rpc_events, strict=True):
        assert set(j_item.keys()) == set(r_item.keys())
        assert j_item["agentId"] == r_item["agentId"] == "main"


async def _collect(stream: object) -> list[object]:
    return [event async for event in stream]  # type: ignore[attr-defined]


class _BoomSession:
    def __init__(self) -> None:
        self.closed = False

    async def emit_pending_session_start(self) -> None:
        raise RuntimeError("boom")

    async def aclose(self) -> None:
        self.closed = True

    def cancel(self) -> None:
        return None


@pytest.mark.anyio
async def test_rpc_server_closes_session_when_startup_fails() -> None:
    session = _BoomSession()
    with pytest.raises(RuntimeError, match="boom"):
        await RpcServer(session).run()  # type: ignore[arg-type]
    assert session.closed is True


def test_queue_update_import_remains_constructible() -> None:
    assert QueueUpdateEvent().agent_id is None
    assert UserMessage(content="hi").role == "user"
    done = AssistantDoneEvent(reason="stop", message=AssistantMessage(content="ok"))
    assert done.reason == "stop"
