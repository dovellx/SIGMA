"""Declarative decision-point specification and the result returned to callers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from sigma_kernel.policy import Abstain
from sigma_kernel.types import (
    Answer,
    BooleanQuestion,
    CacheImpact,
    Capability,
    ChoiceQuestion,
    DecisionMode,
    JSONValue,
    JudgeWarning,
    LatencyClass,
    Question,
    ScoreQuestion,
    SourceKind,
)


def _validate_questions(questions: Sequence[Question]) -> tuple[Question, ...]:
    if not questions:
        raise ValueError("questions must not be empty")
    ids = [question.id for question in questions]
    if len(ids) != len(set(ids)):
        raise ValueError("question ids must be unique")
    validated: list[Question] = []
    for question in questions:
        if not isinstance(question, BooleanQuestion | ChoiceQuestion | ScoreQuestion):
            raise TypeError("questions must be boolean, choice, or score questions")
        validated.append(question)
    return tuple(validated)


@dataclass(frozen=True, slots=True)
class DecisionSpec[InT, OutT]:
    """Immutable description of one decision point.

    Callbacks are synchronous. ``questions_for`` overrides ``questions`` at
    evaluation time when both are set.
    """

    id: str
    build_state: Callable[[InT], object]
    policy: Callable[[Mapping[str, Answer], InT], OutT | Abstain]
    fallback: Callable[[InT], OutT]
    version: int = 1
    questions: tuple[Question, ...] = ()
    questions_for: Callable[[InT], Sequence[Question]] | None = None
    capabilities: frozenset[Capability] = field(default_factory=frozenset)
    cache_impact: CacheImpact = "none"
    latency: LatencyClass = "parallel"
    acts_in_shadow: bool = False

    def __post_init__(self) -> None:
        if self.version < 1:
            raise ValueError("version must be >= 1")
        if not self.id:
            raise ValueError("spec id must be non-empty")
        if not self.questions and self.questions_for is None:
            raise ValueError("questions or questions_for is required")
        if self.questions:
            object.__setattr__(self, "questions", _validate_questions(self.questions))

    def resolve_questions(self, item: InT) -> tuple[Question, ...]:
        """Return the static questions or the dynamic set for ``item``."""
        if self.questions_for is not None:
            return _validate_questions(self.questions_for(item))
        return self.questions


@dataclass(frozen=True, slots=True)
class JudgmentContext:
    """Identity and origin captured when a decision is requested."""

    session_id: str | None = None
    agent_id: str | None = None
    parent_id: str | None = None
    run_id: str | None = None
    origin: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class DecisionResult[OutT]:
    """Caller-visible outcome of one decision or one batch item."""

    outcome: OutT
    source: SourceKind
    reason: str | None
    has_judged: bool
    judged: OutT | None
    differs: bool
    mode: DecisionMode
    warnings: tuple[JudgeWarning, ...] = ()
    late: bool = False
    provider_id: str | None = None
    model_id: str | None = None
    latency_ms: float = 0.0
    queued_ms: float = 0.0
    answers: dict[str, Answer] | None = None
    spec_id: str = ""
    ledger_id: str | None = None
    origin: dict[str, JSONValue] | None = None


def normalize_mode(value: str) -> DecisionMode:
    """Return ``value`` when it is a known decision mode."""
    if value == "off":
        return "off"
    if value == "shadow":
        return "shadow"
    if value == "active":
        return "active"
    raise ValueError(f"unknown decision mode: {value}")
