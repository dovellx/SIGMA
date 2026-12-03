"""AST whitelist for the judgment kernel and the portable agent core."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KERNEL = ROOT / "src" / "sigma_kernel"
AGENT = ROOT / "src" / "tau_agent"
ALLOWED = sys.stdlib_module_names | {"pydantic", "sigma_kernel"}
BANNED_PACKAGES = ("sigma_kernel", "tau_ai", "tau_coding", "textual", "rich", "typer")
BANNED_TEXT = ("SIGMA_HOME", "TAU_HOME", ".sigma", ".tau", "~/.sigma", "~/.tau")


def _python_files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*.py") if path.is_file())


def _imported_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def _calls_dynamic_import_or_home(tree: ast.AST) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "__import__":
            found.append("__import__")
        elif isinstance(func, ast.Attribute) and func.attr in {"home", "expanduser"}:
            found.append(func.attr)
    return found


def _imports_importlib(tree: ast.AST) -> bool:
    return "importlib" in _imported_roots(tree)


def _banned_strings(tree: ast.AST) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.extend(token for token in BANNED_TEXT if token in node.value)
    return found


def test_sigma_kernel_imports_stay_inside_the_leaf_whitelist() -> None:
    assert (KERNEL / "py.typed").is_file()
    for path in _python_files(KERNEL):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        unexpected = sorted(_imported_roots(tree) - ALLOWED)
        assert unexpected == [], f"{path} imports {unexpected}"
        assert not _imports_importlib(tree), path
        assert _calls_dynamic_import_or_home(tree) == [], path
        assert _banned_strings(tree) == [], path


def test_tau_agent_does_not_import_kernel_ui_or_local_paths() -> None:
    for path in _python_files(AGENT):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        roots = _imported_roots(tree)
        leaked = sorted(root for root in roots if root in BANNED_PACKAGES or root == "anyio")
        assert leaked == [], f"{path} imports {leaked}"
        assert not _imports_importlib(tree), path
        assert _calls_dynamic_import_or_home(tree) == [], path
        assert _banned_strings(tree) == [], path
