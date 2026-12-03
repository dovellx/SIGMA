import json
import subprocess
import tomllib
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
RELEASE_NOTES_SOURCE_PATH = ROOT / "src" / "tau_coding" / "data" / "release-notes" / "releases.json"
RELEASE_NOTES_WHEEL_PATH = "tau_coding/data/release-notes/releases.json"
BUILTIN_RESOURCE_WHEEL_PATHS = {
    "tau_coding/data/docs/README.md",
    "tau_coding/data/docs/extensions.md",
    "tau_coding/data/examples/extensions/ask_user_question.py",
    "tau_coding/data/examples/extensions/hello_tool.py",
    "tau_coding/data/examples/extensions/prompt_section.py",
    "tau_coding/data/examples/extensions/sidebar_status.py",
}


def test_python_version_floor_matches_package_metadata() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert pyproject["project"]["requires-python"] == ">=3.12"
    assert pyproject["tool"]["ruff"]["target-version"] == "py312"
    assert pyproject["tool"]["mypy"]["python_version"] == "3.12"
    assert (ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.12"


def test_pyproject_declares_sigma_agent_identity_and_dual_entrypoints() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]

    assert project["name"] == "sigma-agent"
    assert project["scripts"] == {
        "sigma": "tau_coding.cli:app",
        "tau": "tau_coding.cli:app",
    }
    urls = project.get("urls", {})
    assert not any("twotimespi.dev" in url or "huggingface/tau" in url for url in urls.values())


def test_current_version_has_release_notes() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert RELEASE_NOTES_SOURCE_PATH.is_file(), (
        f"release notes not found at {RELEASE_NOTES_SOURCE_PATH}"
    )
    release_notes = json.loads(RELEASE_NOTES_SOURCE_PATH.read_text(encoding="utf-8"))

    assert any(entry["version"] == pyproject["project"]["version"] for entry in release_notes)


def test_wheel_includes_sigma_metadata_entrypoints_and_package_data(tmp_path: Path) -> None:
    """Built wheel reflects sigma-agent identity, dual CLI scripts, and bundled data."""
    wheel_dir = tmp_path / "wheel"
    wheel_dir.mkdir()
    result = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(wheel_dir)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    wheels = sorted(wheel_dir.glob("*.whl"))
    assert len(wheels) == 1, result.stdout + result.stderr
    assert wheels[0].name.startswith("sigma_agent-")
    with ZipFile(wheels[0]) as wheel:
        wheel_files = set(wheel.namelist())
        metadata_paths = [name for name in wheel_files if name.endswith(".dist-info/METADATA")]
        entry_points_paths = [
            name for name in wheel_files if name.endswith(".dist-info/entry_points.txt")
        ]
        assert len(metadata_paths) == 1
        assert len(entry_points_paths) == 1
        metadata = wheel.read(metadata_paths[0]).decode("utf-8")
        entry_points = wheel.read(entry_points_paths[0]).decode("utf-8")

    assert "Name: sigma-agent" in metadata
    assert "twotimespi.dev" not in metadata
    assert "huggingface/tau" not in metadata
    assert "sigma = tau_coding.cli:app" in entry_points
    assert "tau = tau_coding.cli:app" in entry_points
    assert RELEASE_NOTES_WHEEL_PATH in wheel_files
    assert wheel_files >= BUILTIN_RESOURCE_WHEEL_PATHS
    assert not any(path.startswith("tau_coding/data/skills/") for path in wheel_files)
    assert "sigma_kernel/py.typed" in wheel_files
