"""JSON normalization, two-stage credential redaction, and canonical digests."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import cast

from pydantic import BaseModel

from sigma_kernel.types import JSONValue

_REDACTED = "[redacted]"

_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_SK = re.compile(r"sk-[A-Za-z0-9_\-]{20,}")
_GITHUB = re.compile(r"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{16,}")
_GITLAB = re.compile(r"glpat-[A-Za-z0-9_\-]{16,}")
_SLACK = re.compile(r"xox[abposr]-[A-Za-z0-9\-]{10,}")
_GOOGLE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
_AWS = re.compile(r"(?:AKIA|ASIA)[A-Z0-9]{16}")
_STRIPE = re.compile(r"[rs]k_(?:live|test)_[A-Za-z0-9]{10,}")
_NPM = re.compile(r"npm_[A-Za-z0-9]{20,}")
_HF = re.compile(r"hf_[A-Za-z0-9]{20,}")
_JWT = re.compile(r"eyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")
_BEARER = re.compile(r"\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{12,})")
_URL_PASSWORD = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://[^/\s:@]+:)([^@\s/]+)(@)")
_ASSIGNMENT = re.compile(
    r"(?i)\b("
    r"api[_-]?key|secret|token|passwd|password|access[_-]?key|private[_-]?key|credential"
    r")(\s*[=:]\s*)([\"']?)([^\s\"']{8,})(\3)?"
)
_SECRET_NAME = re.compile(
    r"SECRET|TOKEN|PASSWD|PASSWORD|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL|(?:^|_)KEYS?(?:_|$)",
    re.IGNORECASE,
)
_PATTERN_REWRITERS = (
    _PEM,
    _SK,
    _GITHUB,
    _GITLAB,
    _SLACK,
    _GOOGLE,
    _AWS,
    _STRIPE,
    _NPM,
    _HF,
    _JWT,
)


def to_json_value(value: object) -> JSONValue:
    """Normalize ``value`` into a pure JSON value.

    Pydantic models use a fixed dump. Dataclasses drop ``None``. Enums contribute
    their ``.value``. Paths become strings. Anything else that is not a JSON
    scalar, mapping, or sequence raises ``TypeError``.
    """
    if isinstance(value, BaseModel):
        dumped = value.model_dump(
            mode="json",
            by_alias=False,
            exclude_none=True,
            exclude_defaults=False,
        )
        return to_json_value(dumped)
    if is_dataclass(value) and not isinstance(value, type):
        payload: dict[str, JSONValue] = {}
        for item in fields(value):
            field_value = getattr(value, item.name)
            if field_value is None:
                continue
            payload[item.name] = to_json_value(field_value)
        return payload
    if isinstance(value, Enum):
        return to_json_value(value.value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, str | bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, Mapping):
        return {str(key): to_json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [to_json_value(item) for item in value]
    raise TypeError(f"value is not JSON serializable: {type(value).__name__}")


def canonical_json(value: object) -> bytes:
    """Return canonical UTF-8 JSON. Non-finite floats are rejected."""
    normalized = to_json_value(value)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256(value: object) -> str:
    """Return the lowercase SHA-256 hex digest of ``canonical_json(value)``."""
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _redact_bearer(match: re.Match[str]) -> str:
    token = match.group(2)
    if any(character.isdigit() for character in token):
        return f"{match.group(1)} {_REDACTED}"
    return match.group(0)


def _redact_assignment(match: re.Match[str]) -> str:
    quote = match.group(3) or ""
    trailing = match.group(5) or ""
    return f"{match.group(1)}{match.group(2)}{quote}{_REDACTED}{trailing}"


def redact_secret_text(text: str) -> str:
    """Apply stage-one pattern redaction to one string. Does not read the environment."""
    redacted = text
    for pattern in _PATTERN_REWRITERS:
        redacted = pattern.sub(_REDACTED, redacted)
    redacted = _BEARER.sub(_redact_bearer, redacted)
    redacted = _URL_PASSWORD.sub(rf"\1{_REDACTED}\3", redacted)
    return _ASSIGNMENT.sub(_redact_assignment, redacted)


def redact_patterns_json(value: object) -> JSONValue:
    """Recursively redact credential shapes. Mapping keys are preserved."""
    normalized = to_json_value(value)
    return _redact_json(normalized)


def _redact_json(value: JSONValue) -> JSONValue:
    if isinstance(value, str):
        return redact_secret_text(value)
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_json(item) for key, item in value.items()}
    return value


def _secret_values(environ: Mapping[str, str]) -> tuple[str, ...]:
    found: list[str] = []
    for name, raw in environ.items():
        if _SECRET_NAME.search(name) is None:
            continue
        secret = raw.strip()
        long_enough = len(secret) >= 16 or (
            len(secret) >= 8 and any(char.isdigit() for char in secret)
        )
        if secret and long_enough:
            found.append(secret)
    unique = sorted(set(found), key=len, reverse=True)
    return tuple(unique)


def _replace_known(value: JSONValue, secrets: tuple[str, ...]) -> JSONValue:
    if isinstance(value, str):
        redacted = value
        for secret in secrets:
            if secret and secret in redacted:
                redacted = redacted.replace(secret, _REDACTED)
        return redacted
    if isinstance(value, list):
        return [_replace_known(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: _replace_known(item, secrets) for key, item in value.items()}
    return value


def redact_known_json(
    value: object,
    *,
    environ: Mapping[str, str] | None = None,
) -> JSONValue:
    """Replace known environment-secret values. Longer secrets are replaced first."""
    source = os.environ if environ is None else environ
    normalized = value if _is_json_value(value) else to_json_value(value)
    return _replace_known(cast(JSONValue, normalized), _secret_values(source))


def _is_json_value(value: object) -> bool:
    if value is None or isinstance(value, str | int | float | bool):
        return True
    if isinstance(value, list):
        return all(_is_json_value(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _is_json_value(item) for key, item in value.items())
    return False
