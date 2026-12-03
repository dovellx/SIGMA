"""Pi-compatible coding-session events consumed by frontends and SDK users."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from tau_agent.events import AgentEvent, BaseAgentEvent
from tau_agent.messages import AgentMessage
from tau_agent.session.entries import SessionEntry


class SessionAgentEndEvent(BaseAgentEvent):
    type: Literal["agent_end"] = "agent_end"
    messages: list[AgentMessage] = Field(default_factory=list)
    will_retry: bool = Field(False)


class AgentSettledEvent(BaseAgentEvent):
    type: Literal["agent_settled"] = "agent_settled"


class QueueUpdateEvent(BaseAgentEvent):
    type: Literal["queue_update"] = "queue_update"
    steering: tuple[str, ...] = ()
    follow_up: tuple[str, ...] = Field(())


CompactionReason = Literal["manual", "threshold", "overflow"]


class CompactionStartEvent(BaseAgentEvent):
    type: Literal["compaction_start"] = "compaction_start"
    reason: CompactionReason


class CompactionEndEvent(BaseAgentEvent):
    type: Literal["compaction_end"] = "compaction_end"
    reason: CompactionReason
    result: object | None = None
    aborted: bool = False
    will_retry: bool = Field(False)
    error_message: str | None = Field(None)


class EntryAppendedEvent(BaseAgentEvent):
    type: Literal["entry_appended"] = "entry_appended"
    entry: SessionEntry


class SessionInfoChangedEvent(BaseAgentEvent):
    type: Literal["session_info_changed"] = "session_info_changed"
    name: str | None = None


class ThinkingLevelChangedEvent(BaseAgentEvent):
    type: Literal["thinking_level_changed"] = "thinking_level_changed"
    level: str


class AutoRetryStartEvent(BaseAgentEvent):
    type: Literal["auto_retry_start"] = "auto_retry_start"
    attempt: int
    max_attempts: int
    delay_ms: int
    error_message: str


class AutoRetryEndEvent(BaseAgentEvent):
    type: Literal["auto_retry_end"] = "auto_retry_end"
    success: bool
    attempt: int
    final_error: str | None = Field(None)


type SessionOwnEvent = Annotated[
    SessionAgentEndEvent
    | AgentSettledEvent
    | QueueUpdateEvent
    | CompactionStartEvent
    | CompactionEndEvent
    | EntryAppendedEvent
    | SessionInfoChangedEvent
    | ThinkingLevelChangedEvent
    | AutoRetryStartEvent
    | AutoRetryEndEvent,
    Field(discriminator="type"),
]
type CodingSessionEvent = AgentEvent | SessionOwnEvent
type AgentSessionEvent = CodingSessionEvent
