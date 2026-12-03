"""Normalization, two-stage redaction, and environment-stable digests."""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import pytest
from pydantic import BaseModel

from sigma_kernel import (
    BooleanQuestion,
    ChoiceQuestion,
    canonical_json,
    canonical_sha256,
    redact_known_json,
    redact_patterns_json,
    to_json_value,
)


class _Color(Enum):
    RED = "red"


class _Model(BaseModel):
    name: str
    note: str | None = None


@dataclass
class _Box:
    label: str
    path: Path
    color: _Color
    empty: str | None = None


def test_models_dataclasses_enums_and_paths_normalize_and_redact() -> None:
    question = BooleanQuestion(id="q", prompt="token sk-live-abcdefghijklmnopqrstu")
    choice = ChoiceQuestion(id="c", prompt="pick", criteria=("alpha", "none"))
    normalized = to_json_value(
        [
            question,
            choice,
            _Model(name="ada"),
            _Box(
                label="box",
                path=Path("/tmp/work"),
                color=_Color.RED,
            ),
        ]
    )
    redacted = redact_patterns_json(normalized)
    encoded = json.dumps(redacted)
    assert "sk-live-" not in encoded
    assert "[redacted]" in encoded
    assert canonical_sha256(redacted) == canonical_sha256(redacted)
    assert len(canonical_sha256(redacted)) == 64
    dumped = to_json_value(_Box(label="box", path=Path("/tmp/work"), color=_Color.RED))
    assert isinstance(dumped, dict)
    assert dumped["path"] == "/tmp/work"
    assert dumped["color"] == "red"
    assert "empty" not in dumped


def test_non_finite_and_unknown_objects_are_rejected() -> None:
    with pytest.raises(ValueError):
        canonical_json({"value": float("nan")})
    with pytest.raises(ValueError):
        canonical_json({"value": float("inf")})
    with pytest.raises(TypeError):
        to_json_value(object())


def test_nested_redaction_preserves_keys_and_benign_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_API_KEY", "sk-live-secret-value-9999")
    monkeypatch.setenv("MAX_TOKENS", "4096")
    payload = {
        "api_key": "sk-live-secret-value-9999",
        "nested": {
            "url": "https://u:p@host/path",
            "note": "fix the password reset flow",
            "limit": "4096",
            "assignment": "API_KEY=abcdefghij",
        },
        "items": ["Bearer abcdef1234567890", "plain sentence"],
    }
    redacted = redact_known_json(redact_patterns_json(payload))
    assert isinstance(redacted, dict)
    assert "api_key" in redacted
    assert redacted["api_key"] == "[redacted]"
    nested = redacted["nested"]
    assert isinstance(nested, dict)
    assert nested["url"] == "https://u:[redacted]@host/path"
    assert nested["note"] == "fix the password reset flow"
    assert nested["limit"] == "4096"
    assert "abcdefghij" not in str(nested["assignment"])
    assert "abcdef1234567890" not in str(redacted["items"])
    assert "4096" not in str(redacted["api_key"])


def test_stage_one_digest_ignores_environment_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "custom-token-987654321"
    payload = {"note": secret}
    monkeypatch.setenv("MY_API_KEY", secret)
    stage_one = redact_patterns_json(payload)
    digest = canonical_sha256(stage_one)
    stage_two = redact_known_json(stage_one)
    assert isinstance(stage_two, dict)
    assert stage_two["note"] == "[redacted]"
    monkeypatch.delenv("MY_API_KEY")
    replay_stage_one = redact_patterns_json(payload)
    assert canonical_json(replay_stage_one) == canonical_json(stage_one)
    assert canonical_sha256(replay_stage_one) == digest
    replay_stage_two = redact_known_json(replay_stage_one)
    assert isinstance(replay_stage_two, dict)
    assert replay_stage_two["note"] == secret
