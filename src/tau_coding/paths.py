"""Canonical filesystem paths for SIGMA user and project data."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from hashlib import sha256
from os import environ
from pathlib import Path


def _resolve_home_env(env_var: str, value: str) -> Path:
    try:
        path = Path(value).expanduser()
    except RuntimeError as exc:
        raise ValueError(
            f"{env_var} could not expand '~'; use an absolute path or an existing user home"
        ) from exc
    if not path.is_absolute():
        raise ValueError(f"{env_var} must be an absolute path after '~' expansion")
    return path


def _default_sigma_home() -> Path:
    """Return the configured SIGMA home (``SIGMA_HOME`` > ``TAU_HOME`` > ``~/.sigma``)."""
    for env_var in ("SIGMA_HOME", "TAU_HOME"):
        value = environ.get(env_var)
        if value is not None and value != "":
            return _resolve_home_env(env_var, value)
    return Path.home() / ".sigma"


@dataclass(frozen=True, slots=True)
class TauPaths:
    """Resolved SIGMA filesystem locations.

    SIGMA keeps durable application data under ``SIGMA_HOME`` (falling back to
    ``TAU_HOME``, then ``~/.sigma`` by default) while also loading project-local
    resources from the active working directory.
    """

    home: Path = field(default_factory=_default_sigma_home)
    agents_home: Path = field(default_factory=lambda: Path.home() / ".agents")

    @property
    def sessions_dir(self) -> Path:
        """Return the user-level session directory."""
        return self.home / "sessions"

    @property
    def logs_dir(self) -> Path:
        """Return Tau's user-level diagnostic log directory."""
        return self.home / "logs"

    @property
    def agent_calls_log_path(self) -> Path:
        """Return the JSONL diagnostic log for agent-call failures."""
        return self.logs_dir / "agent-calls.jsonl"

    @property
    def models_store_path(self) -> Path:
        """Return the persisted remote model-catalog cache path."""
        return self.home / "models-store.json"

    @property
    def codex_version_store_path(self) -> Path:
        """Return the latest released Codex-version cache path."""
        return self.home / "codex-version-store.json"

    @property
    def codex_models_store_path(self) -> Path:
        """Return the account-scoped Codex model-catalog cache path."""
        return self.home / "codex-models-store.json"

    @property
    def extension_state_dir(self) -> Path:
        """Return the user-level state directory owned by built-in extensions."""
        return self.home / "state" / "extensions"

    @property
    def llama_cpp_state_path(self) -> Path:
        """Return the safe built-in llama.cpp integration state path."""
        return self.extension_state_dir / "llama.cpp.json"

    @property
    def user_skills_dir(self) -> Path:
        """Return Tau's user-level skills directory."""
        return self.home / "skills"

    @property
    def user_prompts_dir(self) -> Path:
        """Return Tau's user-level prompt templates directory."""
        return self.home / "prompts"

    @property
    def user_themes_dir(self) -> Path:
        """Return Tau's user-level TUI themes directory."""
        return self.home / "themes"

    @property
    def user_extensions_dir(self) -> Path:
        """Return Tau's user-level extension directory."""
        return self.home / "extensions"

    @property
    def user_agents_skills_dir(self) -> Path:
        """Return the user-level `.agents/skills` directory."""
        return self.agents_home / "skills"

    @property
    def user_agents_prompts_dir(self) -> Path:
        """Return the user-level `.agents/prompts` directory."""
        return self.agents_home / "prompts"

    def project_sigma_dir(self, cwd: Path) -> Path:
        """Return the project-local SIGMA resource directory."""
        return cwd / ".sigma"

    def project_tau_dir(self, cwd: Path) -> Path:
        """Return the legacy project-local Tau resource directory."""
        return cwd / ".tau"

    def project_agents_dir(self, cwd: Path) -> Path:
        """Return the project-local `.agents` resource directory."""
        return cwd / ".agents"

    def project_skills_dir(self, cwd: Path) -> Path:
        """Return the project-local SIGMA skills directory."""
        return self.project_sigma_dir(cwd) / "skills"

    def project_prompts_dir(self, cwd: Path) -> Path:
        """Return the project-local SIGMA prompt templates directory."""
        return self.project_sigma_dir(cwd) / "prompts"

    def project_themes_dir(self, cwd: Path) -> Path:
        """Return the project-local SIGMA TUI themes directory."""
        return self.project_sigma_dir(cwd) / "themes"

    def project_extensions_dir(self, cwd: Path) -> Path:
        """Return the project-local SIGMA extensions directory."""
        return self.project_sigma_dir(cwd) / "extensions"

    def project_tau_skills_dir(self, cwd: Path) -> Path:
        """Return the legacy project-local `.tau/skills` directory."""
        return self.project_tau_dir(cwd) / "skills"

    def project_tau_prompts_dir(self, cwd: Path) -> Path:
        """Return the legacy project-local `.tau/prompts` directory."""
        return self.project_tau_dir(cwd) / "prompts"

    def project_tau_themes_dir(self, cwd: Path) -> Path:
        """Return the legacy project-local `.tau/themes` directory."""
        return self.project_tau_dir(cwd) / "themes"

    def project_tau_extensions_dir(self, cwd: Path) -> Path:
        """Return the legacy project-local `.tau/extensions` directory."""
        return self.project_tau_dir(cwd) / "extensions"

    def project_agents_skills_dir(self, cwd: Path) -> Path:
        """Return the project-local `.agents/skills` directory."""
        return self.project_agents_dir(cwd) / "skills"

    def project_agents_prompts_dir(self, cwd: Path) -> Path:
        """Return the project-local `.agents/prompts` directory."""
        return self.project_agents_dir(cwd) / "prompts"

    def project_session_dir(self, cwd: Path) -> Path:
        """Return the user-home session directory for a project cwd."""
        resolved = cwd.resolve()
        digest = sha256(str(resolved).encode("utf-8")).hexdigest()[:6]
        slug = _slugify_path(resolved)
        return self.sessions_dir / f"{slug or 'project'}-{digest}"

    def default_session_path(self, cwd: Path) -> Path:
        """Return the default JSONL session path for a project cwd."""
        path = self.project_session_dir(cwd) / "default.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path


def _slugify_path(path: Path, *, max_length: int = 72) -> str:
    parts = [part for part in path.parts if part not in (path.anchor, "")]
    try:
        relative_to_home = path.relative_to(Path.home())
    except ValueError:
        pass
    else:
        parts = ["home", *relative_to_home.parts]

    slug_parts = [
        normalized
        for part in parts
        if (normalized := re.sub(r"[^a-zA-Z0-9._-]+", "-", part).strip(".-_").lower())
    ]
    slug = "-".join(slug_parts)
    if len(slug) <= max_length:
        return slug

    suffix_parts: list[str] = []
    suffix_length = 0
    for part in reversed(slug_parts):
        next_length = suffix_length + len(part) + (1 if suffix_parts else 0)
        if next_length > max_length:
            break
        suffix_parts.append(part)
        suffix_length = next_length
    return "-".join(reversed(suffix_parts)) or slug[-max_length:].strip("-")
