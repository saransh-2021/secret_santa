"""AST and documentation contracts for the isolated local demo."""

from __future__ import annotations

import ast
import shutil
import subprocess
from pathlib import Path

import pytest

from demo.support import KULHAD_LABEL, KULHAD_NEW_TAB_ATTRIBUTES, KULHAD_URL

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEMO_ROOT = PROJECT_ROOT / "demo"
BASE_COMMIT = "7b0a53c"
DEMO_SOURCE_BRANCH = "version3-local-demo-v2"
PROTECTED_PRODUCTION_PATHS = (
    "backend",
    "frontend",
    "cli.py",
    ".env.example",
    "Dockerfile",
    "docker",
    "docs/assets",
)
APPROVED_SHARED_PRODUCTION_FIXES = frozenset(
    {
        "backend/api/pairing_editor.py",
        "backend/constants.py",
        "backend/routes/admin.py",
        "backend/routes/check_in_email.py",
        "backend/routes/pin_recovery.py",
        "backend/services/mailer.py",
        "backend/templates/emails/thank_you.html",
        "backend/tests/test_admin_routes.py",
        "backend/tests/test_mailer.py",
        "backend/tests/test_public_routes.py",
        "backend/tests/test_thank_you_flow.py",
        "frontend/eslint.config.js",
        "frontend/index.html",
        "frontend/package.json",
        "frontend/scripts/write-route-manifest.mjs",
        "frontend/src/app/App.jsx",
        "frontend/src/assets/brand/secret-santa.ico",
        "frontend/src/assets/brand/secret-santa.png",
        "frontend/src/assets/brand/secret-santa.svg",
        "frontend/src/features/organizer/organizer.jsx",
        "frontend/src/features/organizer/reveal-day/board.jsx",
        "frontend/src/features/participant/portal.jsx",
        "frontend/src/shared/ui/brand-mark.jsx",
        "docs/assets/try-demo-button.svg",
        "frontend/src/features/recovery/recovery.jsx",
        "frontend/src/style.css",
        "frontend/tests/e2e/organizer.spec.js",
        "frontend/tests/e2e/participant.spec.js",
        "frontend/tests/unit/recovery-check-ins.test.jsx",
        "frontend/tests/unit/thank-you-flow.test.jsx",
        "docs/assets/0. Unwrap Animation Demo.gif",
        "docs/assets/1. Vault Standby and Registration Open.png",
        "docs/assets/2. Participant Registration Form.png",
        "docs/assets/3. Stealth Admin Login.png",
        "docs/assets/4. Admin Participant Setup and Lock.png",
        "docs/assets/5. Registration Closed Locked State.png",
        "docs/assets/6. Admin Email and Status Actions.png",
        "docs/assets/7. Invite PIN Email.png",
        "docs/assets/8. Participant Portal.png",
        "docs/assets/9. Gift Box Unwrap Stage.png",
        "docs/assets/10. Revealed Match Card.png",
        "docs/assets/11. Admin Live Status Dashboard.png",
        "docs/assets/12. Individualistic Reminder Email.png",
        "docs/assets/12b. Urgent Gift Dispatch Reminder Email.png",
        "docs/assets/13. Direct Reveal Fallback Email.png",
        "docs/assets/14. Interactive Reveal Day Board.png",
        "docs/assets/14b. Reveal Day Live Click Demo.gif",
    }
)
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
    """Reject test, concrete plugin and forbidden driver imports from demo code."""
    violations: list[str] = []
    for path in sorted(DEMO_ROOT.rglob("*.py")):
        for module in _imports(path):
            root = module.split(".", maxsplit=1)[0]
            if (
                module.startswith(
                    ("backend.tests", "backend.database.plugins", "backend.email.plugins")
                )
                or root in FORBIDDEN_DEMO_ROOTS
            ):
                violations.append(f"{path.relative_to(PROJECT_ROOT)} imports {module}")
    assert violations == []


def test_production_paths_match_non_demo_base() -> None:
    """Check protected paths against BASE_COMMIT, skipping outside a git checkout."""
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is unavailable outside a source checkout")
    inside_worktree = subprocess.run(  # noqa: S603
        [git, "-C", str(PROJECT_ROOT), "rev-parse", "--is-inside-work-tree"],
        check=False,
        capture_output=True,
        text=True,
    )
    if inside_worktree.returncode != 0 or inside_worktree.stdout.strip() != "true":
        pytest.skip("not running inside a git checkout")
    current_branch = subprocess.run(  # noqa: S603
        [git, "-C", str(PROJECT_ROOT), "branch", "--show-current"],
        check=False,
        capture_output=True,
        text=True,
    )
    if current_branch.returncode != 0:
        pytest.skip("current git branch is unavailable")
    if current_branch.stdout.strip() != DEMO_SOURCE_BRANCH:
        pytest.skip("production-boundary comparison only applies to the demo source branch")
    changed = subprocess.run(  # noqa: S603
        [
            git,
            "-C",
            str(PROJECT_ROOT),
            "diff",
            "--name-only",
            BASE_COMMIT,
            "--",
            *PROTECTED_PRODUCTION_PATHS,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert changed.returncode == 0, changed.stderr.strip()
    untracked = subprocess.run(  # noqa: S603
        [
            git,
            "-C",
            str(PROJECT_ROOT),
            "ls-files",
            "--others",
            "--exclude-standard",
            "--",
            *PROTECTED_PRODUCTION_PATHS,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert untracked.returncode == 0, untracked.stderr.strip()
    production_changes = set(changed.stdout.splitlines()) | set(untracked.stdout.splitlines())
    unexpected = production_changes - APPROVED_SHARED_PRODUCTION_FIXES
    assert unexpected == set()


def test_kulhad_support_values_have_one_python_owner() -> None:
    """Only the support module may define the Kulhad URL or label in Python source."""
    support_module = DEMO_ROOT / "support.py"
    source_files = [PROJECT_ROOT / "cli.py", *(PROJECT_ROOT / "backend").rglob("*.py")]
    source_files.extend(DEMO_ROOT.rglob("*.py"))
    duplicates = {
        path.relative_to(PROJECT_ROOT).as_posix()
        for path in source_files
        if path != support_module
        and (
            KULHAD_URL in path.read_text(encoding="utf-8")
            or KULHAD_LABEL in path.read_text(encoding="utf-8")
        )
    }

    assert duplicates == set()


def test_demo_documentation_replaces_legacy_walkthrough_without_losing_preview() -> None:
    """The root README links to the runnable demo guide and preserves the unwrap preview."""
    root_readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    demo_readme = (PROJECT_ROOT / "demo" / "README.md").read_text(encoding="utf-8")

    assert {path.name for path in (PROJECT_ROOT / "docs" / "assets").iterdir()} == {
        "0. Unwrap Animation Demo.gif",
        "try-demo-button.svg",
    }
    assert "0.%20Unwrap%20Animation%20Demo.gif" in root_readme
    assert "0.%20Unwrap%20Animation%20Demo.gif" in demo_readme
    assert "./frontend/src/assets/brand/secret-santa.svg" in root_readme
    assert "WALKTHROUGH.md" not in root_readme
    assert f'<a href="{KULHAD_URL}" {KULHAD_NEW_TAB_ATTRIBUTES}>' in root_readme
    assert "Try locally" in root_readme
    assert "demo/README.md" in root_readme
    assert "demo/" in root_readme
    assert not (PROJECT_ROOT / "WALKTHROUGH.md").exists()
    for phrase in (
        "0 commands",
        "1 command",
        "uvx",
        "secret-santa-demo-windows.exe",
        ".zip",
        "Reset demo",
        "email",
        "ScenarioSpec",
        "SessionHooks",
    ):
        assert phrase in demo_readme
