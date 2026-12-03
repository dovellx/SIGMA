"""Pi-compatible events emitted by Tau's portable agent layer."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from tau_agent.messages import AgentMessage, ToolResultMessage, WireModel
from tau_agent.provider_events import AssistantMessageEvent
from tau_agent.tools import AgentToolResult
from tau_agent.types import JSONValue


class BaseAgentEvent(WireModel):
    """Identity fields shared by every agent and session event."""

    agent_id: str | None = None
    parent_id: str | None = None
    run_id: str | None = None


class AgentStartEvent(BaseAgentEvent):
    type: Literal["agent_start"] = "agent_start"


class AgentEndEvent(BaseAgentEvent):
    type: Literal["agent_end"] = "agent_end"
    messages: list[AgentMessage] = Field(default_factory=list)


class TurnStartEvent(BaseAgentEvent):
    type: Literal["turn_start"] = "turn_start"


class TurnEndEvent(BaseAgentEvent):
    type: Literal["turn_end"] = "turn_end"
    message: AgentMessage
    tool_results: list[ToolResultMessage] = Field(default_factory=list)


class MessageStartEvent(BaseAgentEvent):
    type: Literal["message_start"] = "message_start"
    message: AgentMessage


class MessageUpdateEvent(BaseAgentEvent):
    type: Literal["message_update"] = "message_update"
    message: AgentMessage
    assistant_message_event: AssistantMessageEvent = Field(
        serialization_alias="assistantMessageEvent"
    )


class MessageEndEvent(BaseAgentEvent):
    type: Literal["message_end"] = "message_end"
    message: AgentMessage


class ToolExecutionStartEvent(BaseAgentEvent):
    type: Literal["tool_execution_start"] = "tool_execution_start"
    tool_call_id: str
    tool_name: str
    args: dict[str, JSONValue] = Field(default_factory=dict)


class ToolExecutionUpdateEvent(BaseAgentEvent):
    type: Literal["tool_execution_update"] = "tool_execution_update"
    tool_call_id: str
    tool_name: str
    args: dict[str, JSONValue] = Field(default_factory=dict)
    partial_result: AgentToolResult


class ToolExecutionEndEvent(BaseAgentEvent):
    type: Literal["tool_execution_end"] = "tool_execution_end"
    tool_call_id: str
    tool_name: str
    result: AgentToolResult
    is_error: bool


class JudgmentRecordedEvent(BaseAgentEvent):
    """Sanitized decision summary. State and question payloads are never included."""

    type: Literal["judgment_recorded"] = "judgment_recorded"
    ledger_id: str
    spec_id: str
    spec_version: int
    mode: Literal["off", "shadow", "active"]
    outcome: JSONValue
    source: Literal["rule", "judge", "fallback"]
    reason: str | None = None
    judged: JSONValue = None
    differs: bool
    provider_id: str | None = None
    model_id: str | None = None
    latency_ms: float
    queued_ms: float = 0.0
    late: bool = False
    batch_size: int | None = None


type AgentEvent = Annotated[
    AgentStartEvent
    | AgentEndEvent
    | TurnStartEvent
    | TurnEndEvent
    | MessageStartEvent
    | MessageUpdateEvent
    | MessageEndEvent
    | ToolExecutionStartEvent
    | ToolExecutionUpdateEvent
    | ToolExecutionEndEvent
    | JudgmentRecordedEvent,
    Field(discriminator="type"),
]
