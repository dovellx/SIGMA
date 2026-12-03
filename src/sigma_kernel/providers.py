"""Judge provider protocol, rule fast-path, strict JSON model judge, and fakes."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from typing import Protocol, cast

from pydantic import ValidationError

from sigma_kernel.queue import JudgeQueue
from sigma_kernel.redact import canonical_json
from sigma_kernel.types import (
    Answer,
    BooleanAnswer,
    BooleanQuestion,
    CancellationToken,
    ChoiceAnswer,
    ChoiceQuestion,
    JudgeError,
    JudgeRequest,
    JudgeUsage,
    LatencyClass,
    ModelCompletion,
    ProviderResponse,
    Question,
    ScoreAnswer,
)

_FENCE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)


class JudgeProvider(Protocol):
    """One judge backend. Implementations must not import host agent packages."""

    async def judge(
        self,
        request: JudgeRequest,
        *,
        signal: CancellationToken | None = None,
    ) -> ProviderResponse:
        """Answer ``request`` or raise ``JudgeError``."""
        ...


class JudgeModelClient(Protocol):
    """Minimal completion port implemented by a host model adapter."""

    async def complete(
        self,
        *,
        system: str,
        user: str,
        signal: CancellationToken | None = None,
    ) -> ModelCompletion:
        """Return the model's text and optional usage."""
        ...


RuleFn = Callable[[JudgeRequest], Mapping[str, Answer]]


class RuleJudgeProvider:
    """In-process rules. Hits are marked ``judge='rule'``; misses are omitted."""

    def __init__(self, rule: RuleFn, *, provider_id: str = "rule") -> None:
        self._rule = rule
        self._provider_id = provider_id

    async def judge(
        self,
        request: JudgeRequest,
        *,
        signal: CancellationToken | None = None,
    ) -> ProviderResponse:
        if signal is not None and signal.is_cancelled():
            raise asyncio.CancelledError
        known = {question.id for question in request.questions}
        raw = self._rule(request)
        answers: dict[str, Answer] = {}
        for question_id, answer in raw.items():
            if question_id not in known:
                continue
            answers[question_id] = answer.model_copy(update={"judge": "rule"})
        return ProviderResponse(answers=answers, provider_id=self._provider_id, model_id="rule")


class FakeJudgeProvider:
    """Deterministic judge whose responder may be sync or async."""

    def __init__(
        self,
        responder: Callable[
            [JudgeRequest, CancellationToken | None],
            ProviderResponse | Awaitable[ProviderResponse],
        ],
        *,
        provider_id: str = "fake",
        model_id: str | None = "fake",
    ) -> None:
        self._responder = responder
        self._provider_id = provider_id
        self._model_id = model_id
        self.calls = 0

    async def judge(
        self,
        request: JudgeRequest,
        *,
        signal: CancellationToken | None = None,
    ) -> ProviderResponse:
        self.calls += 1
        if signal is not None and signal.is_cancelled():
            raise asyncio.CancelledError
        result = self._responder(request, signal)
        if isinstance(result, Awaitable):
            result = await result
        if result.provider_id is None:
            result.provider_id = self._provider_id
        if result.model_id is None:
            result.model_id = self._model_id
        return result


class LLMJudgeProvider:
    """Ask a model client for strict JSON and validate every requested question."""

    def __init__(
        self,
        client: JudgeModelClient,
        *,
        provider_id: str = "llm",
        model_id: str | None = None,
    ) -> None:
        self._client = client
        self._provider_id = provider_id
        self._model_id = model_id

    async def judge(
        self,
        request: JudgeRequest,
        *,
        signal: CancellationToken | None = None,
    ) -> ProviderResponse:
        if signal is not None and signal.is_cancelled():
            raise asyncio.CancelledError
        system, user = render_judge_prompt(request)
        try:
            completion = await self._client.complete(system=system, user=user, signal=signal)
        except asyncio.CancelledError:
            raise
        except JudgeError:
            raise
        except Exception as exc:
            raise JudgeError("provider_error", str(exc)) from exc
        if signal is not None and signal.is_cancelled():
            raise asyncio.CancelledError
        try:
            answers = parse_judge_json(completion.text, request.questions)
        except (JudgeError, ValidationError, ValueError, TypeError, KeyError) as exc:
            if isinstance(exc, JudgeError):
                raise
            raise JudgeError("invalid_response", str(exc)) from exc
        return ProviderResponse(
            answers=answers,
            provider_id=self._provider_id,
            model_id=self._model_id,
            usage=completion.usage,
        )


class Judge:
    """Optional shared-clock queue and timeout wrapped around a single provider."""

    def __init__(
        self,
        provider: JudgeProvider,
        *,
        timeout_s: float | None = None,
        queue: JudgeQueue | None = None,
        clock: Callable[[], float] = time.monotonic,
        latency: LatencyClass = "parallel",
    ) -> None:
        if timeout_s is not None and timeout_s < 0:
            raise ValueError("timeout_s must be >= 0")
        self._provider = provider
        self._timeout_s = timeout_s
        self._queue = queue
        self._clock = clock
        self._latency: LatencyClass = latency

    async def judge(
        self,
        request: JudgeRequest,
        *,
        signal: CancellationToken | None = None,
        latency: LatencyClass | None = None,
        needed_by: float | None = None,
    ) -> ProviderResponse:
        if signal is not None and signal.is_cancelled():
            raise asyncio.CancelledError
        deadline = None if self._timeout_s is None else self._clock() + self._timeout_s
        effective_needed_by = (
            deadline
            if needed_by is None
            else deadline
            if deadline is not None and deadline < needed_by
            else needed_by
        )
        entered = False
        try:
            if self._queue is not None:
                payload_size = len(canonical_json(request.state))
                effective_latency = self._latency if latency is None else latency
                enter_coro = self._queue.enter(
                    latency=effective_latency,
                    payload_size=payload_size,
                    needed_by=effective_needed_by,
                    signal=signal,
                )
                if deadline is None:
                    await enter_coro
                else:
                    await _await_with_deadline(enter_coro, deadline=deadline, clock=self._clock)
                entered = True
            if signal is not None and signal.is_cancelled():
                raise asyncio.CancelledError
            call_coro = self._provider.judge(request, signal=signal)
            if deadline is None:
                return await call_coro
            return await _await_with_deadline(call_coro, deadline=deadline, clock=self._clock)
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            raise JudgeError("timeout", "judge timed out") from exc
        finally:
            if entered and self._queue is not None:
                self._queue.leave()


async def _run_awaitable[ResultT](awaitable: Awaitable[ResultT]) -> ResultT:
    return await awaitable


async def _await_with_deadline[ResultT](
    awaitable: Awaitable[ResultT],
    *,
    deadline: float,
    clock: Callable[[], float],
) -> ResultT:
    now = clock()
    if now > deadline:
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        raise TimeoutError
    remaining = deadline - now
    if remaining <= 0:
        task: asyncio.Task[ResultT] = asyncio.create_task(_run_awaitable(awaitable))
        await asyncio.sleep(0)
        if task.done():
            return task.result()
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
        raise TimeoutError
    return await asyncio.wait_for(awaitable, remaining)


def render_judge_prompt(request: JudgeRequest) -> tuple[str, str]:
    """Return the system and user prompts for a strict JSON judgment."""
    system = (
        "You are a strict JSON judge. Reply with one JSON object and no other text. "
        'The object must be {"answers": {<question id>: <answer>}}. '
        'Boolean answers use {"probability": <number 0..1>}. '
        'Choice answers use {"choice": <criterion>, "probabilities": {<criterion>: <number>}}. '
        'Score answers use {"score": <number>}. Do not include markdown.'
    )
    payload = {
        "spec_id": request.spec_id,
        "state": request.state,
        "questions": [
            question.model_dump(mode="json", by_alias=False, exclude_none=True)
            for question in request.questions
        ],
    }
    return system, json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)


def parse_judge_json(text: str, questions: tuple[Question, ...]) -> dict[str, Answer]:
    """Parse a model reply into answers for every requested question."""
    stripped = _strip_fence(text.strip())
    try:
        loaded = json.loads(stripped, parse_constant=_reject_non_finite)
    except json.JSONDecodeError as exc:
        raise JudgeError("invalid_response", "judge response is not JSON") from exc
    if not isinstance(loaded, dict):
        raise JudgeError("invalid_response", "judge response must be an object")
    raw_answers = loaded.get("answers")
    if not isinstance(raw_answers, dict):
        raise JudgeError("invalid_response", "judge response is missing answers")
    by_id = {question.id: question for question in questions}
    answers: dict[str, Answer] = {}
    for question_id, question in by_id.items():
        if question_id not in raw_answers:
            raise JudgeError("invalid_response", f"missing answer for {question_id}")
        raw = raw_answers[question_id]
        if not isinstance(raw, dict):
            raise JudgeError("invalid_response", f"answer for {question_id} must be an object")
        answers[question_id] = _parse_answer(question, cast(dict[str, object], raw))
    return answers


def _strip_fence(text: str) -> str:
    match = _FENCE.fullmatch(text)
    if match is not None:
        return match.group(1).strip()
    return text


def _reject_non_finite(value: str) -> float:
    raise ValueError(f"non-finite JSON number: {value}")


def _parse_answer(question: Question, raw: dict[str, object]) -> Answer:
    judge = "llm"
    confidence = raw.get("confidence")
    if isinstance(question, BooleanQuestion):
        probability = _required_unit(raw.get("probability"), "probability")
        return BooleanAnswer(
            probability=probability, judge=judge, confidence=_optional_unit(confidence)
        )
    if isinstance(question, ChoiceQuestion):
        choice = raw.get("choice")
        if not isinstance(choice, str) or choice not in question.criteria:
            raise JudgeError("invalid_response", "choice is not in criteria")
        probabilities = _parse_probabilities(raw.get("probabilities"), question)
        said = None
        return ChoiceAnswer(
            choice=choice,
            probabilities=probabilities,
            judge=judge,
            confidence=_optional_unit(confidence),
            said=said,
        )
    upper = len(question.levels) - 1
    score = _required_number(raw.get("score"), "score")
    if not 0.0 <= score <= float(upper):
        raise JudgeError("invalid_response", "score is outside the declared levels")
    return ScoreAnswer(score=score, judge=judge, confidence=_optional_unit(confidence))


def _parse_probabilities(
    value: object,
    question: ChoiceQuestion,
) -> dict[str, float] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise JudgeError("invalid_response", "probabilities must be an object")
    parsed: dict[str, float] = {}
    for key, item in value.items():
        if not isinstance(key, str) or key not in question.criteria:
            raise JudgeError("invalid_response", "probability key is not in criteria")
        parsed[key] = _required_unit(item, "probability")
    return parsed


def _required_unit(value: object, label: str) -> float:
    number = _required_number(value, label)
    if not 0.0 <= number <= 1.0:
        raise JudgeError("invalid_response", f"{label} must be in [0, 1]")
    return number


def _required_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise JudgeError("invalid_response", f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise JudgeError("invalid_response", f"{label} must be a finite number")
    return number


def _optional_unit(value: object) -> float | None:
    if value is None:
        return None
    return _required_unit(value, "confidence")


def coerce_usage(input_tokens: int, output_tokens: int, total_tokens: int) -> JudgeUsage:
    """Build a usage record from host token counts."""
    return JudgeUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )
