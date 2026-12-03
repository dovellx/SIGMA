"""Threshold helpers and the typed abstention sentinel."""

from __future__ import annotations

import math
from enum import Enum
from typing import Final, Literal

from sigma_kernel.types import (
    ESCAPE_CHOICES,
    Answer,
    BooleanAnswer,
    BooleanQuestion,
    ChoiceAnswer,
    ChoiceQuestion,
    Question,
    ScoreAnswer,
)


class _Abstain(Enum):
    ABSTAIN = "abstain"


ABSTAIN: Final = _Abstain.ABSTAIN
type Abstain = Literal[_Abstain.ABSTAIN]

_STAND_IN_JUDGES = frozenset({"untrusted", "unavailable"})


def is_stand_in(answer: Answer) -> bool:
    """Return whether ``answer`` is an untrusted or unavailable placeholder."""
    return answer.judge in _STAND_IN_JUDGES


def neutral_answer(question: Question, *, judge: str) -> Answer:
    """Return a non-informative answer of the question's kind."""
    if isinstance(question, BooleanQuestion):
        return BooleanAnswer(probability=0.5, judge=judge, confidence=0.0)
    if isinstance(question, ChoiceQuestion):
        choice = next(
            (item for item in question.criteria if item in ESCAPE_CHOICES), question.criteria[0]
        )
        return ChoiceAnswer(choice=choice, judge=judge, confidence=0.0)
    return ScoreAnswer(score=0.0, judge=judge, confidence=0.0)


def three_zone(
    answer: Answer,
    no: float = 0.2,
    yes: float = 0.8,
) -> Literal["yes", "no", "unsure"]:
    """Map a boolean probability onto closed ``no`` / ``yes`` bands."""
    if not isinstance(answer, BooleanAnswer):
        raise TypeError("three_zone expects a BooleanAnswer")
    if not (0.0 <= no < yes <= 1.0):
        raise ValueError("three_zone thresholds must satisfy 0 <= no < yes <= 1")
    if answer.probability >= yes:
        return "yes"
    if answer.probability <= no:
        return "no"
    return "unsure"


def pick_choice(answer: Answer, min_probability: float = 0.6) -> str | None:
    """Accept a non-escape choice.

    Returning ``None`` does not abstain; the policy decides what to do.
    """
    if not isinstance(answer, ChoiceAnswer):
        raise TypeError("pick_choice expects a ChoiceAnswer")
    if answer.choice in ESCAPE_CHOICES:
        return None
    if answer.probabilities is None:
        return answer.choice
    probability = answer.probabilities.get(answer.choice, 0.0)
    if probability >= min_probability:
        return answer.choice
    return None


def score_level(answer: Answer, *, max_level: int) -> int:
    """Round a score to an integer and clamp it to ``[0, max_level]``."""
    if not isinstance(answer, ScoreAnswer):
        raise TypeError("score_level expects a ScoreAnswer")
    if max_level < 1:
        raise ValueError("max_level must be >= 1")
    rounded = math.floor(answer.score + 0.5)
    return max(0, min(max_level, rounded))


def score_at_least(answer: Answer, min_score: float) -> bool:
    """Return whether a score answer reaches ``min_score``."""
    if not isinstance(answer, ScoreAnswer):
        raise TypeError("score_at_least expects a ScoreAnswer")
    return answer.score >= min_score
