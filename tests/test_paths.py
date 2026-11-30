from pathlib import Path

import pytest

from tau_coding.paths import TauPaths


def test_tau_paths_user_locations(tmp_path: Path) -> None:
    paths = TauPaths(home=tmp_path / ".sigma", agents_home=tmp_path / ".agents")

    assert paths.sessions_dir == tmp_path / ".sigma" / "sessions"
    assert paths.user_skills_dir == tmp_path / ".sigma" / "skills"
    assert paths.user_prompts_dir == tmp_path / ".sigma" / "prompts"
    assert paths.user_themes_dir == tmp_path / ".sigma" / "themes"
    assert paths.user_extensions_dir == tmp_path / ".sigma" / "extensions"
    assert paths.user_agents_skills_dir == tmp_path / ".agents" / "skills"
    assert paths.user_agents_prompts_dir == tmp_path / ".agents" / "prompts"


def test_tau_paths_project_locations(tmp_path: Path) -> None:
    paths = TauPaths(home=tmp_path / "home", agents_home=tmp_path / "agents")
    cwd = tmp_path / "project"

    assert paths.project_sigma_dir(cwd) == cwd / ".sigma"
    assert paths.project_tau_dir(cwd) == cwd / ".tau"
    assert paths.project_agents_dir(cwd) == cwd / ".agents"
    assert paths.project_skills_dir(cwd) == cwd / ".sigma" / "skills"
    assert paths.project_prompts_dir(cwd) == cwd / ".sigma" / "prompts"
    assert paths.project_themes_dir(cwd) == cwd / ".sigma" / "themes"
    assert paths.project_extensions_dir(cwd) == cwd / ".sigma" / "extensions"
    assert paths.project_tau_skills_dir(cwd) == cwd / ".tau" / "skills"
    assert paths.project_tau_prompts_dir(cwd) == cwd / ".tau" / "prompts"
    assert paths.project_tau_themes_dir(cwd) == cwd / ".tau" / "themes"
    assert paths.project_tau_extensions_dir(cwd) == cwd / ".tau" / "extensions"
    assert paths.project_agents_skills_dir(cwd) == cwd / ".agents" / "skills"
    assert paths.project_agents_prompts_dir(cwd) == cwd / ".agents" / "prompts"


def test_default_session_path_uses_home_sessions_and_readable_project_path(
    tmp_path: Path,
) -> None:
    paths = TauPaths(home=tmp_path / "home", agents_home=tmp_path / "agents")
    cwd = tmp_path / "repos" / "exploration" / "sigma"
    cwd.mkdir(parents=True)

    session_path = paths.default_session_path(cwd)

    assert session_path.name == "default.jsonl"
    assert session_path.parent.parent == tmp_path / "home" / "sessions"
    assert "repos-exploration-sigma-" in session_path.parent.name
    assert len(session_path.parent.name.rsplit("-", maxsplit=1)[-1]) == 6
    assert session_path.parent.exists()


def test_home_defaults_to_dot_sigma(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIGMA_HOME", raising=False)
    monkeypatch.delenv("TAU_HOME", raising=False)

    paths = TauPaths()
    assert paths.home == Path.home() / ".sigma"
    assert paths.sessions_dir == Path.home() / ".sigma" / "sessions"
    assert paths.agents_home == Path.home() / ".agents"


def test_empty_home_env_vars_use_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGMA_HOME", "")
    monkeypatch.setenv("TAU_HOME", "")

    assert TauPaths().home == Path.home() / ".sigma"


def test_sigma_home_takes_precedence_over_tau_home(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sigma_home = tmp_path / "sigma-home"
    tau_home = tmp_path / "tau-home"

    monkeypatch.setenv("SIGMA_HOME", str(sigma_home))
    monkeypatch.setenv("TAU_HOME", str(tau_home))

    paths = TauPaths()
    assert paths.home == sigma_home
    assert paths.sessions_dir == sigma_home / "sessions"
    assert paths.agents_home == Path.home() / ".agents"


def test_empty_sigma_home_falls_back_to_tau_home(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tau_home = tmp_path / "tau-fallback"
    monkeypatch.setenv("SIGMA_HOME", "")
    monkeypatch.setenv("TAU_HOME", str(tau_home))

    paths = TauPaths()
    assert paths.home == tau_home
    assert paths.agents_home == Path.home() / ".agents"


def test_sigma_home_environment_override_is_read_for_each_instance(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first_home = tmp_path / "sigma-first"
    second_home = tmp_path / "sigma-second"

    monkeypatch.setenv("SIGMA_HOME", str(first_home))
    first = TauPaths()
    monkeypatch.setenv("SIGMA_HOME", str(second_home))
    second = TauPaths()

    assert first.home == first_home
    assert first.sessions_dir == first_home / "sessions"
    assert first.user_extensions_dir == first_home / "extensions"
    assert second.home == second_home
    assert second.models_store_path == second_home / "models-store.json"
    assert second.llama_cpp_state_path == second_home / "state" / "extensions" / "llama.cpp.json"
    assert first.agents_home == second.agents_home == Path.home() / ".agents"


def test_tau_home_fallback_is_read_for_each_instance(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first_home = tmp_path / "tau-first"
    second_home = tmp_path / "tau-second"

    monkeypatch.delenv("SIGMA_HOME", raising=False)
    monkeypatch.setenv("TAU_HOME", str(first_home))
    first = TauPaths()
    monkeypatch.setenv("TAU_HOME", str(second_home))
    second = TauPaths()

    assert first.home == first_home
    assert second.home == second_home
    assert first.agents_home == second.agents_home == Path.home() / ".agents"


def test_sigma_home_and_tau_home_expand_current_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGMA_HOME", "~/.sigma-personal")
    assert TauPaths().home == Path.home() / ".sigma-personal"

    monkeypatch.delenv("SIGMA_HOME", raising=False)
    monkeypatch.setenv("TAU_HOME", "~/.tau-personal")
    assert TauPaths().home == Path.home() / ".tau-personal"


def test_sigma_home_must_be_absolute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGMA_HOME", ".sigma-personal")

    with pytest.raises(ValueError, match="SIGMA_HOME must be an absolute path"):
        TauPaths()


def test_tau_home_must_be_absolute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIGMA_HOME", raising=False)
    monkeypatch.setenv("TAU_HOME", ".tau-personal")

    with pytest.raises(ValueError, match="TAU_HOME must be an absolute path"):
        TauPaths()


def test_unexpandable_home_env_vars_report_variable_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIGMA_HOME", "~sigma-nonexistent-user-728/.sigma")
    with pytest.raises(ValueError, match="SIGMA_HOME could not expand"):
        TauPaths()

    monkeypatch.delenv("SIGMA_HOME", raising=False)
    monkeypatch.setenv("TAU_HOME", "~tau-nonexistent-user-728/.tau")
    with pytest.raises(ValueError, match="TAU_HOME could not expand"):
        TauPaths()


def test_explicit_home_ignores_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    explicit_home = tmp_path / "explicit"
    monkeypatch.setenv("SIGMA_HOME", str(tmp_path / "sigma-env"))
    monkeypatch.setenv("TAU_HOME", str(tmp_path / "tau-env"))

    assert TauPaths(home=explicit_home).home == explicit_home
