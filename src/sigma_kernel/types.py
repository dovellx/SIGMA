"""Typed question, answer, and judge contracts for the judgment kernel."""

from __future__ import annotations

import math
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

type JSONPrimitive = str | int | float | bool | None
type JSONValue = JSONPrimitive | list[JSONValue] | dict[str, JSONValue]

type Capability = str
type CacheImpact = Literal["none", "read", "write", "read_write"]
type LatencyClass = Literal["inline", "parallel", "background"]
type DecisionMode = Literal["off", "shadow", "active"]
type SourceKind = Literal["rule", "judge", "fallback"]
type JudgeErrorKind = Literal[
    "bad_request",
    "timeout",
    "cancelled",
    "rate_limit",
    "unavailable",
    "provider_error",
    "invalid_response",
    "policy_error",
]

ESCAPE_CHOICES: frozenset[str] = frozenset({"none", "other", "unclear", "unknown"})
_MODEL_CONFIG = ConfigDict(frozen=True, extra="forbid")


class CancellationToken(Protocol):
    """Structural token shared with host runtimes. Only cancellation is observed."""

    def is_cancelled(self) -> bool:
        """Return whether the caller has cancelled this evaluation."""
        ...


def _finite_number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("expected a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("expected a finite number")
    return number


class BooleanQuestion(BaseModel):
    """Yes/no question scored by a probability in ``[0, 1]``."""

    model_config = _MODEL_CONFIG

    id: str
    type: Literal["boolean"] = "boolean"
    prompt: str
    capability: Capability | None = None

    @model_validator(mode="after")
    def _id_present(self) -> BooleanQuestion:
        if not self.id:
            raise ValueError("question id must be non-empty")
        return self


class ChoiceQuestion(BaseModel):
    """Categorical question. Escape options are required unless explicitly waived."""

    model_config = _MODEL_CONFIG

    id: str
    type: Literal["choice"] = "choice"
    prompt: str
    criteria: tuple[str, ...]
    allow_choices_without_escape: bool = False
    capability: Capability | None = None

    @model_validator(mode="after")
    def _criteria_valid(self) -> ChoiceQuestion:
        if not self.id:
            raise ValueError("question id must be non-empty")
        if not self.criteria:
            raise ValueError("choice criteria must not be empty")
        if len(set(self.criteria)) != len(self.criteria):
            raise ValueError("choice criteria must be unique")
        if not self.allow_choices_without_escape and ESCAPE_CHOICES.isdisjoint(self.criteria):
            raise ValueError("choice question requires an escape option")
        return self


class ScoreQuestion(BaseModel):
    """Ordinal question whose score is interpreted against ``levels``."""

    model_config = _MODEL_CONFIG

    id: str
    type: Literal["score"] = "score"
    prompt: str
    levels: tuple[str, ...]
    capability: Capability | None = None

    @model_validator(mode="after")
    def _levels_valid(self) -> ScoreQuestion:
        if not self.id:
            raise ValueError("question id must be non-empty")
        if len(self.levels) < 2:
            raise ValueError("score question requires at least two levels")
        return self


type Question = BooleanQuestion | ChoiceQuestion | ScoreQuestion


class BooleanAnswer(BaseModel):
    """Probability answer for a boolean question."""

    model_config = _MODEL_CONFIG

    type: Literal["boolean"] = "boolean"
    probability: float
    judge: str
    confidence: float | None = None
    said: float | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if "probability" in data:
            data["probability"] = _finite_number(data["probability"])
        if "said" in data and data["said"] is not None:
            data["said"] = _finite_number(data["said"])
        if "confidence" in data and data["confidence"] is not None:
            data["confidence"] = _finite_number(data["confidence"])
        return data

    @model_validator(mode="after")
    def _range(self) -> BooleanAnswer:
        if not 0.0 <= self.probability <= 1.0:
            raise ValueError("probability must be in [0, 1]")
        return self


class ChoiceAnswer(BaseModel):
    """Selected option, optionally with a probability distribution."""

    model_config = _MODEL_CONFIG

    type: Literal["choice"] = "choice"
    choice: str
    probabilities: dict[str, float] | None = None
    judge: str
    confidence: float | None = None
    said: float | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        raw = data.get("probabilities")
        if isinstance(raw, dict):
            data["probabilities"] = {str(key): _finite_number(item) for key, item in raw.items()}
        if "said" in data and data["said"] is not None:
            data["said"] = _finite_number(data["said"])
        if "confidence" in data and data["confidence"] is not None:
            data["confidence"] = _finite_number(data["confidence"])
        return data

    @model_validator(mode="after")
    def _range(self) -> ChoiceAnswer:
        if self.probabilities is None:
            return self
        for probability in self.probabilities.values():
            if not 0.0 <= probability <= 1.0:
                raise ValueError("choice probabilities must be in [0, 1]")
        return self


class ScoreAnswer(BaseModel):
    """Real-valued score answer."""

    model_config = _MODEL_CONFIG

    type: Literal["score"] = "score"
    score: float
    judge: str
    confidence: float | None = None
    said: float | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if "score" in data:
            data["score"] = _finite_number(data["score"])
        if "said" in data and data["said"] is not None:
            data["said"] = _finite_number(data["said"])
        if "confidence" in data and data["confidence"] is not None:
            data["confidence"] = _finite_number(data["confidence"])
        return data


type Answer = Annotated[
    BooleanAnswer | ChoiceAnswer | ScoreAnswer,
    Field(discriminator="type"),
]


class JudgeUsage(BaseModel):
    """Token usage reported by a model judge."""

    model_config = _MODEL_CONFIG

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


class JudgeWarning(BaseModel):
    """Non-fatal judge or ledger warning attached to a decision."""

    model_config = _MODEL_CONFIG

    type: str
    message: str = ""


class JudgeTierReport(BaseModel):
    """One cascade tier's attempt summary."""

    model_config = _MODEL_CONFIG

    provider_id: str
    model_id: str | None = None
    status: Literal["ok", "error", "skipped"]
    error_kind: JudgeErrorKind | None = None
    message: str | None = None
    latency_ms: float = 0.0


class JudgeError(Exception):
    """Closed-kind failure raised by a judge provider."""

    def __init__(self, kind: JudgeErrorKind, message: str = "") -> None:
        self.kind: JudgeErrorKind = kind
        self.message = message or kind
        super().__init__(self.message)


class JudgeRequest:
    """Redacted judge input plus the digests taken before env-secret redaction."""

    def __init__(
        self,
        *,
        spec_id: str,
        spec_version: int,
        state: JSONValue,
        questions: tuple[Question, ...],
        state_digest: str,
        questions_digest: str,
        capabilities: frozenset[str] = frozenset(),
    ) -> None:
        self.spec_id = spec_id
        self.spec_version = spec_version
        self.state = state
        self.questions = questions
        self.state_digest = state_digest
        self.questions_digest = questions_digest
        self.capabilities = capabilities


class ProviderResponse:
    """Answers and provenance returned by one judge call."""

    def __init__(
        self,
        *,
        answers: dict[str, Answer],
        provider_id: str | None = None,
        model_id: str | None = None,
        usage: JudgeUsage | None = None,
        warnings: tuple[JudgeWarning, ...] = (),
        tiers: tuple[JudgeTierReport, ...] = (),
    ) -> None:
        self.answers = answers
        self.provider_id = provider_id
        self.model_id = model_id
        self.usage = usage
        self.warnings = warnings
        self.tiers = tiers


class ModelCompletion:
    """Text completion returned by a host model client."""

    def __init__(self, text: str, usage: JudgeUsage | None = None) -> None:
        self.text = text
        self.usage = usage
