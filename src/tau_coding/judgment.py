"""Host adapters between tau_ai, coding sessions, and the judgment kernel."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from sigma_kernel.ledger import (
    CompositeLedger,
    JsonlLedger,
    JudgmentOutcomeRecord,
    JudgmentRecord,
    LedgerRecord,
    LedgerSink,
    MemoryLedger,
)
from sigma_kernel.providers import JudgeModelClient
from sigma_kernel.types import JudgeError, JudgeUsage, ModelCompletion
from tau_agent.events import JudgmentRecordedEvent
from tau_agent.harness import AgentHarness
from tau_agent.messages import TextContent, Usage, UserMessage
from tau_agent.provider import CancellationToken, ModelProvider
from tau_agent.provider_events import AssistantDoneEvent, AssistantErrorEvent
from tau_agent.session import JsonlSessionStorage, SessionStorage
from tau_ai.anthropic import AnthropicProvider
from tau_ai.google import GoogleGenerativeAIProvider
from tau_ai.mistral import MistralConversationsProvider
from tau_ai.openai_compatible import OpenAICompatibleProvider
from tau_coding.credentials import FileCredentialStore
from tau_coding.provider_config import (
    AnthropicProviderConfig,
    OpenAICompatibleProviderConfig,
    ProviderConfig,
    anthropic_config_from_provider,
    openai_compatible_config_from_provider,
)
from tau_coding.provider_runtime import ClosableModelProvider, create_model_provider

JUDGE_MAX_TOKENS = 384


def create_judge_provider(
    provider: ProviderConfig,
    *,
    model: str | None = None,
    credential_store: FileCredentialStore | None = None,
    max_tokens: int = JUDGE_MAX_TOKENS,
) -> ClosableModelProvider:
    """Build a lightweight judge provider with retries disabled."""
    credentials = credential_store or FileCredentialStore()
    selected_model = model or provider.default_model
    if isinstance(provider, AnthropicProviderConfig):
        config = replace(
            anthropic_config_from_provider(
                provider,
                credential_reader=credentials,
                model=selected_model,
            ),
            max_retries=0,
            max_tokens=max_tokens,
            thinking_mode="disabled",
            thinking_budget_tokens=None,
            thinking_effort=None,
        )
        return AnthropicProvider(config)
    if isinstance(provider, OpenAICompatibleProviderConfig):
        compatible = openai_compatible_config_from_provider(
            provider,
            credential_reader=credentials,
            model=selected_model,
        )
        if provider.api == "google-generative-ai":
            return GoogleGenerativeAIProvider(
                replace(
                    compatible,
                    max_retries=0,
                    max_tokens=max_tokens,
                    reasoning_effort="none",
                )
            )
        compatible = replace(
            compatible,
            max_retries=0,
            max_tokens=max_tokens,
            reasoning_effort="none",
            include_reasoning_effort_none=True,
        )
        if provider.api == "mistral-conversations":
            return MistralConversationsProvider(compatible)
        return OpenAICompatibleProvider(compatible)
    built = create_model_provider(provider, credential_store=credentials, model=selected_model)
    runtime = cast(Any, built)
    runtime_config = getattr(runtime, "_config", None)
    if runtime_config is not None and hasattr(runtime_config, "max_retries"):
        runtime._config = replace(runtime_config, max_retries=0)
    return built


class TauAiJudgeModelClient(JudgeModelClient):
    """Consume one tau_ai provider stream as a judge completion."""

    def __init__(self, provider: ModelProvider, *, model: str) -> None:
        self._provider = provider
        self._model = model

    async def complete(
        self,
        *,
        system: str,
        user: str,
        signal: CancellationToken | None = None,
    ) -> ModelCompletion:
        stream = self._provider.stream_response(
            model=self._model,
            system=system,
            messages=[UserMessage(content=user)],
            tools=[],
            signal=signal,
        )
        saw_terminal = False
        text = ""
        usage: JudgeUsage | None = None
        try:
            if signal is not None and signal.is_cancelled():
                raise asyncio.CancelledError
            async for event in stream:
                if signal is not None and signal.is_cancelled():
                    raise asyncio.CancelledError
                if isinstance(event, AssistantDoneEvent):
                    saw_terminal = True
                    text = _text_content(event.message.content)
                    usage = _usage(event.message.usage)
                elif isinstance(event, AssistantErrorEvent):
                    if signal is not None and signal.is_cancelled():
                        raise asyncio.CancelledError
                    raise _error_from_assistant(event)
        finally:
            close_stream = getattr(stream, "aclose", None)
            if close_stream is not None:
                await close_stream()
        if signal is not None and signal.is_cancelled():
            raise asyncio.CancelledError
        if not saw_terminal:
            raise JudgeError("invalid_response", "provider stream ended without a terminal event")
        return ModelCompletion(text=text, usage=usage)


class EventEmittingLedgerSink:
    """Forward decision records to the current harness as sanitized events."""

    def __init__(self, harness_getter: Callable[[], AgentHarness]) -> None:
        self._harness_getter = harness_getter

    async def write(self, record: LedgerRecord) -> None:
        if isinstance(record, JudgmentOutcomeRecord) or not isinstance(record, JudgmentRecord):
            return
        batch_size = None if record.batch is None else record.batch.size
        await self._harness_getter().emit_event(
            JudgmentRecordedEvent(
                ledger_id=record.id,
                spec_id=record.spec_id,
                spec_version=record.spec_version,
                mode=record.mode,
                outcome=record.outcome,
                source=record.source,
                reason=record.reason,
                judged=record.judged,
                differs=record.differs,
                provider_id=record.provider_id,
                model_id=record.model_id,
                latency_ms=record.latency_ms,
                queued_ms=record.queued_ms,
                late=record.late,
                batch_size=batch_size,
                agent_id=record.agent_id,
                parent_id=record.parent_id,
                run_id=record.run_id,
            )
        )


class SessionSidecarLedger:
    """Lazy memory or JSONL ledger derived from the live session storage."""

    def __init__(
        self,
        storage_getter: Callable[[], SessionStorage],
        explicit: LedgerSink | None = None,
    ) -> None:
        self._storage_getter = storage_getter
        self._explicit = explicit
        self._memory: MemoryLedger | None = None
        self._jsonl: JsonlLedger | None = None
        self._path: Path | None = None

    def current(self) -> LedgerSink:
        """Return the sink for the storage that is active right now."""
        if self._explicit is not None:
            return self._explicit
        path = sidecar_ledger_path_for_storage(self._storage_getter())
        if path is None:
            if self._memory is None:
                self._memory = MemoryLedger()
            return self._memory
        if self._jsonl is None or self._path != path:
            self._jsonl = JsonlLedger(path)
            self._path = path
        return self._jsonl

    async def write(self, record: LedgerRecord) -> None:
        await self.current().write(record)


def session_ledger(
    storage_getter: Callable[[], SessionStorage],
    harness_getter: Callable[[], AgentHarness],
    explicit: LedgerSink | None = None,
) -> CompositeLedger:
    """Pair the sidecar ledger with the harness event bridge."""
    return CompositeLedger(
        [
            SessionSidecarLedger(storage_getter, explicit),
            EventEmittingLedgerSink(harness_getter),
        ]
    )


def sidecar_ledger_path_for_storage(storage: SessionStorage) -> Path | None:
    """Derive ``<stem>.ledger.jsonl`` or return None for path-less storage."""
    if not isinstance(storage, JsonlSessionStorage):
        return None
    if storage.path.name.casefold().endswith(".ledger.jsonl"):
        raise ValueError("session storage path must not already be a ledger file")
    return storage.path.with_name(f"{storage.path.stem}.ledger.jsonl")


def _text_content(content: object) -> str:
    if not isinstance(content, list):
        return ""
    return "".join(block.text for block in content if isinstance(block, TextContent))


def _usage(usage: Usage | None) -> JudgeUsage | None:
    if usage is None:
        return None
    return JudgeUsage(
        input_tokens=usage.input,
        output_tokens=usage.output,
        total_tokens=usage.total_tokens,
    )


def _error_from_assistant(event: AssistantErrorEvent) -> JudgeError:
    message = event.error.error_message or "provider error"
    if event.reason == "aborted":
        return JudgeError("cancelled", message)
    if _looks_rate_limited(event.error.error_message, event.error.diagnostics):
        return JudgeError("rate_limit", message)
    return JudgeError("provider_error", message)


def _looks_rate_limited(message: str | None, diagnostics: object) -> bool:
    text = (message or "").lower()
    if "429" in text or "rate limit" in text or "too many requests" in text:
        return True
    if not isinstance(diagnostics, list):
        return False
    for diagnostic in diagnostics:
        details = getattr(diagnostic, "details", None)
        if isinstance(details, dict) and details.get("status_code") == 429:
            return True
    return False
