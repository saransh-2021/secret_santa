"""AST and documentation contracts for the isolated local demo."""

from __future__ import annotations

import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEMO_ROOT = PROJECT_ROOT / "demo"
FORBIDDEN_DEMO_ROOTS = frozenset(
    {
        "aiosqlite",
        "asyncpg",
        "beanie",
        "lazy_model",
        "pymongo",
        "redis",
        "smtplib",
        "sqlalchemy",
        "win32com",
    }
)


def _imports(path: Path) -> list[str]:
    """Return every absolute import name from one Python source file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append(node.module)
    return found


def test_production_never_imports_demo() -> None:
    """Production code remains independent from the additive local demo package."""
    violations: list[str] = []
    for path in (*sorted((PROJECT_ROOT / "backend").rglob("*.py")), PROJECT_ROOT / "cli.py"):
        for module in _imports(path):
            if module == "demo" or module.startswith("demo."):
                violations.append(f"{path.relative_to(PROJECT_ROOT)} imports {module}")
    assert violations == []


def test_demo_never_imports_tests_plugins_or_concrete_drivers() -> None:
    """The demo depends only on production contracts and has no database/mail drivers."""
    violations: list[str] = []
    for path in sorted(DEMO_ROOT.rglob("*.py")):
        for module in _imports(path):
            root = module.split(".", maxsplit=1)[0]
            if (
                module.startswith(("backend.tests", "backend.database.plugins"))
                or root in FORBIDDEN_DEMO_ROOTS
            ):
                violations.append(f"{path.relative_to(PROJECT_ROOT)} imports {module}")
    assert violations == []


def test_demo_documentation_replaces_legacy_walkthrough_without_losing_preview() -> None:
    """The root README links to the runnable demo guide and preserves the unwrap preview."""
    root_readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    demo_readme = (PROJECT_ROOT / "demo" / "README.md").read_text(encoding="utf-8")

    assert (PROJECT_ROOT / "Images" / "0. Unwrap Animation Demo.gif").is_file()
    assert "0.%20Unwrap%20Animation%20Demo.gif" in root_readme
    assert "WALKTHROUGH.md" not in root_readme
    assert "Try locally" in root_readme
    assert "demo/README.md" in root_readme
    assert "demo/" in root_readme
    assert not (PROJECT_ROOT / "WALKTHROUGH.md").exists()
    for phrase in (
        "0 commands",
        "1 command",
        "uvx",
        "secret-santa-demo.exe",
        ".zip",
        "Reset demo",
        "email",
        "ScenarioSpec",
        "SessionHooks",
    ):
        assert phrase in demo_readme
