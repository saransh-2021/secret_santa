"""AST and documentation contracts for the isolated local demo."""

from __future__ import annotations

import ast
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from demo.support import KULHAD_LABEL, KULHAD_NEW_TAB_ATTRIBUTES, KULHAD_URL

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEMO_ROOT = PROJECT_ROOT / "demo"
BASE_COMMIT = "fcd5a2fe9e7500d5d9c414ce5254ccc891f64a82"
REFACTOR_BRANCH = "version4"
PROTECTED_PRODUCTION_PATHS = (
    "backend",
    "frontend",
    "cli.py",
    ".env.example",
    "Dockerfile",
    "docker",
    "docs",
    ".github/workflows",
)
NEVER_TOUCH_REFACTOR_PATHS = (
    "backend/security/crypto.py",
    "backend/security/mfa.py",
    "backend/services/matcher.py",
    "backend/services/recovery.py",
    "backend/database/",
    "demo/support.py",
    "docs/assets/",
)
APPROVED_REFACTOR_PATHS = frozenset(
    {
        ".env.example",
        "Dockerfile",
        "backend/api/organizer.py",
        "backend/cli/__init__.py",
        "backend/cli/admin.py",
        "backend/cli/context.py",
        "backend/cli/delivery.py",
        "backend/cli/draw.py",
        "backend/cli/mail.py",
        "backend/cli/parser.py",
        "backend/cli/worker.py",
        "backend/constants.py",
        "backend/routes/admin.py",
        "backend/services/campaigns.py",
        "backend/services/environment_settings.py",
        "backend/services/mailer.py",
        "backend/settings.py",
        "backend/tests/api/test_contract.py",
        "backend/tests/cli/__init__.py",
        "backend/tests/cli/test_campaign_queue_service.py",
        "backend/tests/cli/test_cli_mail_and_worker.py",
        "backend/tests/cli/test_delivery_combinations.py",
        "backend/tests/email/test_email_plugin_contract.py",
        "backend/tests/test_check_in_spec.py",
        "backend/tests/test_code_health_guards.py",
        "backend/tests/test_deployment_and_e2e.py",
        "backend/tests/test_email_worker.py",
        "backend/tests/test_environment_settings.py",
        "backend/tests/test_mailer.py",
        "backend/tests/test_matcher_and_proof.py",
        "backend/tests/test_public_routes.py",
        "backend/tests/test_settings.py",
        "cli.py",
        "docs/DEPLOY.md",
        "frontend/scripts/write-route-manifest.mjs",
        "frontend/src/features/organizer/organizer-runtime.jsx",
        "frontend/src/features/organizer/organizer.jsx",
        "frontend/src/features/organizer/use-organizer.js",
        "frontend/src/features/participant/portal.jsx",
        "frontend/src/features/participant/thank-you-dialog.jsx",
        "frontend/src/features/recovery/recovery.jsx",
        "frontend/src/features/registration/registration.jsx",
        "frontend/tests/unit/client.test.js",
        "frontend/tests/unit/organizer-live-sync.test.jsx",
        "frontend/tests/unit/organizer-reconcile.test.jsx",
        "frontend/tests/unit/participant-portal.test.jsx",
        "frontend/tests/unit/recovery-check-ins.test.jsx",
        "frontend/tests/unit/registration.test.jsx",
        "frontend/tests/unit/routes-artifact.test.js",
        "frontend/tests/unit/thank-you-flow.test.jsx",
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


def _evaluate_refactor_boundaries(
    tracked_changed: set[str],
    untracked: set[str],
    approved_paths: frozenset[str] | set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """Separate never-touch and unapproved refactor paths for direct testing."""
    if approved_paths is None:
        approved_paths = APPROVED_REFACTOR_PATHS

    changed = tracked_changed | untracked
    denied: set[str] = set()
    for path in changed:
        for never_touch in NEVER_TOUCH_REFACTOR_PATHS:
            if never_touch.endswith("/"):
                if path.startswith(never_touch):
                    denied.add(path)
                    break
            elif path == never_touch:
                denied.add(path)
                break

    unapproved = changed - approved_paths
    return denied, unapproved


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
    """Check protected tracked and untracked paths against the refactor boundary."""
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
    branch = current_branch.stdout.strip()
    if branch == "":
        pytest.skip("detached HEAD outside refactor branch")
    if branch != REFACTOR_BRANCH:
        pytest.skip("production-boundary comparison only applies to version4")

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
            "demo/support.py",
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
            "demo/support.py",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert untracked.returncode == 0, untracked.stderr.strip()

    denied, unexpected = _evaluate_refactor_boundaries(
        set(changed.stdout.splitlines()),
        set(untracked.stdout.splitlines()),
    )
    assert denied == set(), f"never-touch refactor paths changed: {sorted(denied)}"
    assert unexpected == set(), f"unapproved refactor paths changed: {sorted(unexpected)}"


def test_production_boundary_guard_executes_on_refactor_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard executes without skipping on the refactor branch."""
    results = iter(
        (
            SimpleNamespace(returncode=0, stdout="true\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="version4\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="", stderr=""),
            SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
    )
    monkeypatch.setattr(shutil, "which", lambda _name: "git")
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: next(results))

    test_production_paths_match_non_demo_base()


def test_production_boundary_guard_skips_detached_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Detached HEAD is a clean skip instead of a branch mismatch failure."""
    results = iter(
        (
            SimpleNamespace(returncode=0, stdout="true\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="\n", stderr=""),
        )
    )
    monkeypatch.setattr(shutil, "which", lambda _name: "git")
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: next(results))

    with pytest.raises(pytest.skip.Exception, match="detached HEAD outside refactor branch"):
        test_production_paths_match_non_demo_base()


def test_evaluate_rejects_unapproved_tracked_change() -> None:
    """A tracked protected path outside the allowlist is rejected."""
    denied, unapproved = _evaluate_refactor_boundaries(
        {"backend/new_characterization.py"},
        set(),
    )

    assert denied == set()
    assert unapproved == {"backend/new_characterization.py"}


def test_evaluate_rejects_unapproved_untracked_file() -> None:
    """An untracked protected file outside the allowlist is rejected."""
    denied, unapproved = _evaluate_refactor_boundaries(
        set(),
        {"frontend/tests/unit/not-approved.test.jsx"},
    )

    assert denied == set()
    assert unapproved == {"frontend/tests/unit/not-approved.test.jsx"}


def test_evaluate_rejects_never_touch_even_if_approved() -> None:
    """The denylist takes priority over an accidental allowlist entry."""
    denied, unapproved = _evaluate_refactor_boundaries(
        {"backend/security/crypto.py", "backend/database/models.py"},
        {"demo/support.py", "docs/assets/preview.png"},
        frozenset(
            {
                "backend/security/crypto.py",
                "backend/database/models.py",
                "demo/support.py",
                "docs/assets/preview.png",
            }
        ),
    )

    assert denied == {
        "backend/security/crypto.py",
        "backend/database/models.py",
        "demo/support.py",
        "docs/assets/preview.png",
    }
    assert unapproved == set()


def test_evaluate_refactor_boundaries_accepts_cli_modules_and_denies_protected_core() -> None:
    """Approved CLI modules remain accepted while protected core paths remain denied."""
    cli_paths = {
        "backend/cli/__init__.py",
        "backend/cli/admin.py",
        "backend/cli/context.py",
        "backend/cli/delivery.py",
        "backend/cli/draw.py",
        "backend/cli/mail.py",
        "backend/cli/parser.py",
        "backend/cli/worker.py",
        "cli.py",
    }

    assert _evaluate_refactor_boundaries(cli_paths, set()) == (set(), set())
    for protected_path in (
        "backend/database/interface.py",
        "backend/security/crypto.py",
    ):
        denied, _ = _evaluate_refactor_boundaries({protected_path}, set())
        assert protected_path in denied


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
