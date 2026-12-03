"""Capability-only cascade and monotonic probability calibration."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from sigma_kernel.policy import neutral_answer
from sigma_kernel.providers import JudgeProvider
from sigma_kernel.types import (
    Answer,
    BooleanAnswer,
    CancellationToken,
    ChoiceAnswer,
    JudgeError,
    JudgeErrorKind,
    JudgeRequest,
    JudgeTierReport,
    JudgeWarning,
    ProviderResponse,
    Question,
)

_ERROR_PRIORITY: tuple[JudgeErrorKind, ...] = (
    "bad_request",
    "invalid_response",
    "rate_limit",
    "timeout",
    "unavailable",
    "provider_error",
)


@dataclass(frozen=True, slots=True)
class CalibrationCurve:
    """Monotonic piecewise-linear map from a reported probability to a calibrated one."""

    points: tuple[tuple[float, float], ...]

    def __post_init__(self) -> None:
        if len(self.points) < 2:
            raise ValueError("calibration curve requires at least two points")
        previous_x = -1.0
        previous_y = -1.0
        for index, (x_value, y_value) in enumerate(self.points):
            if not (0.0 <= x_value <= 1.0 and 0.0 <= y_value <= 1.0):
                raise ValueError("calibration points must lie in [0, 1]")
            if index and (x_value < previous_x or y_value < previous_y):
                raise ValueError("calibration curve must be monotonic")
            previous_x = x_value
            previous_y = y_value

    def map(self, value: float) -> float:
        """Map ``value``, clamping outside the first and last anchors."""
        first_x, first_y = self.points[0]
        last_x, last_y = self.points[-1]
        if value <= first_x:
            return first_y
        if value >= last_x:
            return last_y
        for (left_x, left_y), (right_x, right_y) in zip(self.points, self.points[1:], strict=False):
            if left_x <= value <= right_x:
                if right_x == left_x:
                    return right_y
                weight = (value - left_x) / (right_x - left_x)
                return left_y + weight * (right_y - left_y)
        return last_y


@dataclass(frozen=True, slots=True)
class JudgeProfile:
    """Trust and calibration for one cascade tier."""

    capabilities: Mapping[str, bool] = field(default_factory=dict)
    trust_all: bool = False
    calibration: Mapping[tuple[str, str, str], CalibrationCurve] = field(default_factory=dict)
    provider_id: str = ""
    model_id: str | None = None

    def trusts(self, needed: frozenset[str]) -> bool:
        """Return whether this profile trusts every capability in ``needed``."""
        if self.trust_all:
            return True
        return all(self.capabilities.get(capability, False) for capability in needed)

    def curve_for(
        self, model_id: str | None, spec_id: str, question_id: str
    ) -> CalibrationCurve | None:
        """Return the most specific calibration curve, including ``*`` wildcards."""
        model = model_id or "*"
        for key in (
            (model, spec_id, question_id),
            ("*", spec_id, question_id),
            ("*", "*", question_id),
            ("*", "*", "*"),
        ):
            curve = self.calibration.get(key)
            if curve is not None:
                return curve
        return None


@dataclass(frozen=True, slots=True)
class CascadeTier:
    """One provider plus the capabilities it is trusted to judge."""

    provider: JudgeProvider
    profile: JudgeProfile


def _needed_capabilities(question: Question, spec_capabilities: frozenset[str]) -> frozenset[str]:
    if question.capability is not None:
        return frozenset({question.capability})
    return spec_capabilities


def _apply_curve(
    answer: Answer,
    curve: CalibrationCurve | None,
) -> Answer:
    if curve is None:
        return answer
    if isinstance(answer, BooleanAnswer):
        original = answer.probability
        return answer.model_copy(update={"probability": curve.map(original), "said": original})
    if isinstance(answer, ChoiceAnswer) and answer.probabilities is not None:
        said = answer.probabilities.get(answer.choice)
        mapped = {key: curve.map(probability) for key, probability in answer.probabilities.items()}
        update: dict[str, object] = {"probabilities": mapped}
        if said is not None:
            update["said"] = said
        return answer.model_copy(update=update)
    return answer


class CascadeJudge:
    """Route each question to trusted tiers and stop at the first real answer.

    A trusted tier's uncertain probability is final. Low confidence never promotes
    the question to a later tier.
    """

    def __init__(self, tiers: Sequence[CascadeTier | JudgeProvider]) -> None:
        normalized: list[CascadeTier] = []
        for tier in tiers:
            if isinstance(tier, CascadeTier):
                normalized.append(tier)
                continue
            normalized.append(
                CascadeTier(
                    provider=tier,
                    profile=JudgeProfile(trust_all=True, provider_id="tier"),
                )
            )
        if not normalized:
            raise ValueError("cascade requires at least one tier")
        self._tiers = tuple(normalized)

    async def judge(
        self,
        request: JudgeRequest,
        *,
        signal: CancellationToken | None = None,
    ) -> ProviderResponse:
        if signal is not None and signal.is_cancelled():
            raise asyncio.CancelledError
        pending = {question.id: question for question in request.questions}
        answers: dict[str, Answer] = {}
        reports: list[JudgeTierReport] = []
        errors: list[JudgeError] = []
        failed_ids: set[str] = set()
        provider_id: str | None = None
        model_id: str | None = None
        usage = None
        for tier in self._tiers:
            if signal is not None and signal.is_cancelled():
                raise asyncio.CancelledError
            selected = [
                question
                for question in pending.values()
                if tier.profile.trusts(_needed_capabilities(question, request.capabilities))
            ]
            if not selected:
                reports.append(
                    JudgeTierReport(
                        provider_id=tier.profile.provider_id or "tier",
                        model_id=tier.profile.model_id,
                        status="skipped",
                    )
                )
                continue
            subset = JudgeRequest(
                spec_id=request.spec_id,
                spec_version=request.spec_version,
                state=request.state,
                questions=tuple(selected),
                state_digest=request.state_digest,
                questions_digest=request.questions_digest,
                capabilities=request.capabilities,
            )
            try:
                response = await tier.provider.judge(subset, signal=signal)
            except asyncio.CancelledError:
                raise
            except JudgeError as exc:
                errors.append(exc)
                failed_ids.update(question.id for question in selected)
                reports.append(
                    JudgeTierReport(
                        provider_id=response_provider(tier, None),
                        model_id=tier.profile.model_id,
                        status="error",
                        error_kind=exc.kind,
                        message=exc.message,
                    )
                )
                continue
            except Exception as exc:
                wrapped = JudgeError("provider_error", str(exc))
                errors.append(wrapped)
                failed_ids.update(question.id for question in selected)
                reports.append(
                    JudgeTierReport(
                        provider_id=response_provider(tier, None),
                        model_id=tier.profile.model_id,
                        status="error",
                        error_kind="provider_error",
                        message=str(exc),
                    )
                )
                continue
            reports.append(
                JudgeTierReport(
                    provider_id=response.provider_id or tier.profile.provider_id or "tier",
                    model_id=response.model_id
                    if response.model_id is not None
                    else tier.profile.model_id,
                    status="ok",
                )
            )
            reports.extend(response.tiers)
            if response.usage is not None:
                usage = response.usage
            for question in selected:
                answer = response.answers.get(question.id)
                if answer is None:
                    continue
                calibrated = _apply_curve(
                    answer,
                    tier.profile.curve_for(
                        response.model_id or tier.profile.model_id,
                        request.spec_id,
                        question.id,
                    ),
                )
                answers[question.id] = calibrated
                pending.pop(question.id, None)
                failed_ids.discard(question.id)
                provider_id = response.provider_id or tier.profile.provider_id or provider_id
                model_id = (
                    response.model_id if response.model_id is not None else tier.profile.model_id
                )
        warnings: list[JudgeWarning] = []
        if not answers and errors:
            raise _preferred_error(errors)
        saw_real_answer = False
        saw_failed_placeholder = False
        for question_id, question in list(pending.items()):
            trusted = any(
                tier.profile.trusts(_needed_capabilities(question, request.capabilities))
                for tier in self._tiers
            )
            if trusted:
                answers[question_id] = neutral_answer(question, judge="unavailable")
                if question_id in failed_ids:
                    saw_failed_placeholder = True
            else:
                answers[question_id] = neutral_answer(question, judge="untrusted")
        if any(not _is_placeholder(answer) for answer in answers.values()):
            saw_real_answer = True
        if saw_real_answer and saw_failed_placeholder:
            warnings.append(
                JudgeWarning(
                    type="partial_tier_failure",
                    message="one or more trusted tiers failed before every question was answered",
                )
            )
        return ProviderResponse(
            answers=answers,
            provider_id=provider_id,
            model_id=model_id,
            usage=usage,
            warnings=tuple(warnings),
            tiers=tuple(reports),
        )


def _is_placeholder(answer: Answer) -> bool:
    return answer.judge in {"untrusted", "unavailable"}


def response_provider(tier: CascadeTier, response: ProviderResponse | None) -> str:
    if response is not None and response.provider_id:
        return response.provider_id
    return tier.profile.provider_id or "tier"


def _preferred_error(errors: Sequence[JudgeError]) -> JudgeError:
    best = errors[0]
    best_rank = _rank(best.kind)
    for error in errors[1:]:
        rank = _rank(error.kind)
        if rank < best_rank:
            best = error
            best_rank = rank
    return best


def _rank(kind: JudgeErrorKind) -> int:
    try:
        return _ERROR_PRIORITY.index(kind)
    except ValueError:
        return len(_ERROR_PRIORITY)
