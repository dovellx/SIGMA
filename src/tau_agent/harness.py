"""Stateful reusable agent harness built on the Pi-compatible loop."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from inspect import isawaitable
from typing import Literal
from uuid import uuid4

from tau_agent.events import AgentEvent, MessageEndEvent, MessageStartEvent
from tau_agent.loop import AfterToolCall, BeforeToolCall, run_agent_loop
from tau_agent.messages import (
    AgentMessage,
    AssistantMessage,
    TextContent,
    ToolResultMessage,
    UserMessage,
)
from tau_agent.provider import ModelProvider
from tau_agent.tools import AgentTool
from tau_agent.turns import FinishTurn

EventListener = Callable[[AgentEvent], Awaitable[None] | None]
QueueMode = Literal["one_at_a_time", "all"]


@dataclass(frozen=True, slots=True)
class QueuedMessages:
    steering: tuple[AgentMessage, ...] = ()
    follow_up: tuple[AgentMessage, ...] = ()

    @property
    def count(self) -> int:
        return len(self.steering) + len(self.follow_up)


@dataclass(slots=True)
class AgentHarnessConfig:
    provider: ModelProvider
    model: str
    system: str
    tools: list[AgentTool] = field(default_factory=list)
    max_turns: int | None = None
    queue_mode: QueueMode = "one_at_a_time"
    session_id: str | None = None
    before_tool_call: BeforeToolCall | None = None
    after_tool_call: AfterToolCall | None = None
    finish_turn: FinishTurn | None = None
    agent_id: str = "main"
    parent_id: str | None = None


class SimpleCancellationToken:
    def __init__(self) -> None:
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def is_cancelled(self) -> bool:
        return self._cancelled


class AgentHarness:
    """Reusable stateful agent brain independent of coding/UI policy."""

    def __init__(
        self,
        config: AgentHarnessConfig,
        *,
        messages: Sequence[AgentMessage] = (),
    ) -> None:
        self._config = config
        self._messages = list(messages)
        self._listeners: list[EventListener] = []
        self._current_signal: SimpleCancellationToken | None = None
        self._running = False
        self._active_run_id: str | None = None
        self._active_run_queue: asyncio.Queue[AgentEvent] | None = None
        self._steering_queue: deque[AgentMessage] = deque()
        self._follow_up_queue: deque[AgentMessage] = deque()

    @property
    def messages(self) -> tuple[AgentMessage, ...]:
        return tuple(self._messages)

    @property
    def config(self) -> AgentHarnessConfig:
        return self._config

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def queued_messages(self) -> QueuedMessages:
        return QueuedMessages(tuple(self._steering_queue), tuple(self._follow_up_queue))

    @property
    def pending_message_count(self) -> int:
        return self.queued_messages.count

    def has_queued_messages(self) -> bool:
        return bool(self._steering_queue or self._follow_up_queue)

    def append_message(self, message: AgentMessage) -> None:
        self._messages.append(message)

    def replace_messages(self, messages: Sequence[AgentMessage]) -> None:
        self._messages = list(messages)

    def subscribe(self, listener: EventListener) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            with suppress(ValueError):
                self._listeners.remove(listener)

        return unsubscribe

    def cancel(self) -> None:
        if self._current_signal is not None:
            self._current_signal.cancel()

    def steer(self, content: str) -> QueuedMessages:
        return self.steer_message(UserMessage(content=content))

    def steer_message(self, message: AgentMessage) -> QueuedMessages:
        self._steering_queue.append(message)
        return self.queued_messages

    def follow_up(self, content: str) -> QueuedMessages:
        return self.follow_up_message(UserMessage(content=content))

    def follow_up_message(self, message: AgentMessage) -> QueuedMessages:
        self._follow_up_queue.append(message)
        return self.queued_messages

    def clear_queues(self) -> QueuedMessages:
        snapshot = self.queued_messages
        self._steering_queue.clear()
        self._follow_up_queue.clear()
        return snapshot

    def pop_latest_follow_up(self) -> AgentMessage | None:
        return self._follow_up_queue.pop() if self._follow_up_queue else None

    def pop_latest_steering(self) -> AgentMessage | None:
        return self._steering_queue.pop() if self._steering_queue else None

    def prompt_message(
        self,
        message: AgentMessage,
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        self._ensure_not_running()
        effective_run_id = run_id or uuid4().hex
        self._active_run_id = effective_run_id
        self._running = True
        return self._run(prompts=(message,), run_id=effective_run_id)

    def prompt(self, content: str, *, run_id: str | None = None) -> AsyncIterator[AgentEvent]:
        return self.prompt_message(UserMessage(content=content), run_id=run_id)

    def continue_(self, *, run_id: str | None = None) -> AsyncIterator[AgentEvent]:
        self._ensure_not_running()
        effective_run_id = run_id or uuid4().hex
        self._active_run_id = effective_run_id
        self._running = True
        return self._run(run_id=effective_run_id)

    async def emit_event(self, event: AgentEvent) -> AgentEvent:
        """Stamp a missing identity and fan the event out without stopping on one listener."""
        stamped = self._stamp(event, self._active_run_id)
        await self._notify_isolated(stamped)
        if self._active_run_queue is not None:
            self._active_run_queue.put_nowait(stamped)
        return stamped

    def _run(
        self,
        *,
        prompts: Sequence[AgentMessage] = (),
        run_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        return _HarnessRun(self, prompts, run_id)

    async def _notify(self, event: AgentEvent) -> None:
        for listener in list(self._listeners):
            result = listener(event)
            if isawaitable(result):
                await result

    async def _notify_isolated(self, event: AgentEvent) -> None:
        for listener in list(self._listeners):
            try:
                result = listener(event)
                if isawaitable(result):
                    await result
            except Exception:
                continue

    def _stamp(self, event: AgentEvent, run_id: str | None) -> AgentEvent:
        updates: dict[str, str | None] = {}
        if event.agent_id is None:
            updates["agent_id"] = self._config.agent_id
        if event.parent_id is None:
            updates["parent_id"] = self._config.parent_id
        if event.run_id is None and run_id is not None:
            updates["run_id"] = run_id
        if not updates:
            return event
        return event.model_copy(update=updates)

    def _ensure_not_running(self) -> None:
        if self._running:
            raise RuntimeError(
                "AgentHarness is already running; use steer() or follow_up() to queue messages."
            )

    def _drain_steering_messages(self) -> tuple[AgentMessage, ...]:
        return self._drain_queue(self._steering_queue)

    def _drain_follow_up_messages(self) -> tuple[AgentMessage, ...]:
        return self._drain_queue(self._follow_up_queue)

    def _drain_queue(self, queue: deque[AgentMessage]) -> tuple[AgentMessage, ...]:
        if not queue:
            return ()
        if self._config.queue_mode == "all":
            messages = tuple(queue)
            queue.clear()
            return messages
        return (queue.popleft(),)

    def append_interrupted_tool_results(self) -> int:
        before = len(self._messages)
        self._append_interrupted_tool_results()
        return len(self._messages) - before

    def _append_interrupted_tool_results(self) -> None:
        returned_ids = {
            message.tool_call_id
            for message in self._messages
            if isinstance(message, ToolResultMessage)
        }
        for message in tuple(self._messages):
            if not isinstance(message, AssistantMessage):
                continue
            for call in message.tool_calls:
                if call.id in returned_ids:
                    continue
                returned_ids.add(call.id)
                self._messages.append(
                    ToolResultMessage(
                        tool_call_id=call.id,
                        tool_name=call.name,
                        content=[TextContent(text="Tool call interrupted by user")],
                        is_error=True,
                    )
                )


class _HarnessRun:
    """Async iterator so cancellation stays on a normal coroutine, not an async generator."""

    def __init__(
        self,
        harness: AgentHarness,
        prompts: Sequence[AgentMessage],
        run_id: str | None,
    ) -> None:
        self._harness = harness
        self._prompts = prompts
        self._run_id = run_id
        self._started = False
        self._closed = False
        self._signal: SimpleCancellationToken | None = None
        self._loop_task: asyncio.Task[None] | None = None
        self._outgoing: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        self._emit_queue: asyncio.Queue[AgentEvent] | None = None
        self._loop_get: asyncio.Task[AgentEvent | None] | None = None
        self._emit_get: asyncio.Task[AgentEvent] | None = None
        self._error: BaseException | None = None
        self._hold = asyncio.Event()
        self._delivered = False

    def __aiter__(self) -> _HarnessRun:
        return self

    async def __anext__(self) -> AgentEvent:
        if self._closed:
            raise StopAsyncIteration
        if not self._started:
            self._start()
        try:
            event = await self._pull()
        except asyncio.CancelledError:
            await self.aclose()
            raise
        if event is None:
            error = self._capture_pump_error()
            await self.aclose()
            if error is not None:
                raise error
            raise StopAsyncIteration
        return event

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._stop()

    def _capture_pump_error(self) -> BaseException | None:
        if self._error is not None:
            return self._error
        task = self._loop_task
        if task is not None and task.done() and task.cancelled():
            return asyncio.CancelledError()
        return None

    def _start(self) -> None:
        self._started = True
        signal = SimpleCancellationToken()
        self._signal = signal
        self._harness._current_signal = signal
        emit_queue: asyncio.Queue[AgentEvent] = asyncio.Queue()
        self._emit_queue = emit_queue
        self._harness._active_run_queue = emit_queue
        self._loop_task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        harness = self._harness
        try:
            repaired_from = len(harness._messages)
            harness._append_interrupted_tool_results()
            repairs = harness._messages[repaired_from:]
            async for event in run_agent_loop(
                provider=harness._config.provider,
                model=harness._config.model,
                system=harness._config.system,
                messages=harness._messages,
                prompts=self._prompts,
                prelude_messages=repairs,
                tools=harness._config.tools,
                max_turns=harness._config.max_turns,
                signal=self._signal,
                session_id=harness._config.session_id,
                get_steering_messages=harness._drain_steering_messages,
                get_follow_up_messages=harness._drain_follow_up_messages,
                before_tool_call=harness._config.before_tool_call,
                after_tool_call=harness._config.after_tool_call,
                finish_turn=harness._config.finish_turn,
            ):
                stamped = harness._stamp(event, self._run_id)
                await harness._notify(stamped)
                self._hold.clear()
                await self._outgoing.put(stamped)
                await self._hold.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error = exc
        finally:
            await self._outgoing.put(None)

    async def _pull(self) -> AgentEvent | None:
        if self._emit_queue is None:
            raise RuntimeError("harness run is not started")
        if not self._emit_queue.empty():
            return self._emit_queue.get_nowait()
        if self._delivered:
            self._delivered = False
            self._hold.set()
        if self._loop_get is None:
            self._loop_get = asyncio.create_task(self._outgoing.get())
        if self._emit_get is None:
            self._emit_get = asyncio.create_task(self._emit_queue.get())
        waiting: set[asyncio.Task[AgentEvent | None] | asyncio.Task[AgentEvent]] = {
            self._loop_get,
            self._emit_get,
        }
        done, _pending = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        if self._loop_get in done:
            event = self._loop_get.result()
            self._loop_get = None
            await _discard_task(self._emit_get if self._emit_get not in done else None)
            if self._emit_get in done:
                # Keep the emitted event for the next pull.
                queued = self._emit_get.result()
                self._emit_get = None
                self._emit_queue.put_nowait(queued)
            else:
                self._emit_get = None
            self._delivered = event is not None
            return event
        queued_event = self._emit_get.result()
        self._emit_get = None
        await _discard_task(self._loop_get if self._loop_get not in done else None)
        if self._loop_get not in done:
            self._loop_get = None
        return queued_event

    async def _stop(self) -> None:
        harness = self._harness
        signal = self._signal
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            await asyncio.wait({self._loop_task})
        if self._loop_task is not None and not self._loop_task.cancelled():
            self._loop_task.exception()
        self._loop_task = None
        await _discard_task(self._loop_get)
        await _discard_task(self._emit_get)
        self._loop_get = None
        self._emit_get = None
        if signal is not None and signal.is_cancelled():
            repaired_from = len(harness._messages)
            harness._append_interrupted_tool_results()
            for message in harness._messages[repaired_from:]:
                with suppress(Exception):
                    await harness._notify(
                        harness._stamp(MessageStartEvent(message=message), self._run_id)
                    )
                    await harness._notify(
                        harness._stamp(MessageEndEvent(message=message), self._run_id)
                    )
        if signal is not None and harness._current_signal is signal:
            harness._current_signal = None
            harness._active_run_id = None
            harness._active_run_queue = None
            harness._running = False


async def _discard_task(task: asyncio.Task[object] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
        await asyncio.wait({task})
    if task.cancelled():
        return
    task.exception()
