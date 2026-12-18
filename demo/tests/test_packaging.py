"""Contract tests for slim wheel and standalone release packaging."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from demo.packaging import (
    FORBIDDEN_RUNTIME_PACKAGES,
    slim_project_text,
    stage_release_tree,
)


def test_slim_project_text_removes_only_cloud_and_os_drivers() -> None:
    """The staged wheel keeps the demo runtime but removes cloud/COM packages only."""
    project = Path(__file__).resolve().parents[2]
    original = (project / "pyproject.toml").read_text(encoding="utf-8")

    slim = slim_project_text(original)

    parsed = tomllib.loads(slim)
    original_dependencies = set(tomllib.loads(original)["project"]["dependencies"])
    slim_dependencies = set(parsed["project"]["dependencies"])
    removed = original_dependencies - slim_dependencies
    assert removed == set(FORBIDDEN_RUNTIME_PACKAGES)
    assert {"fastapi==0.167.0", "cryptography==51.0.1", "uvicorn==0.56.0"}.issubset(
        slim_dependencies
    )
    assert "secret-santa-demo" in parsed["project"]["scripts"]
    assert slim_project_text(slim) == slim
    assert original == (project / "pyproject.toml").read_text(encoding="utf-8")


def test_stage_release_tree_bundles_complete_portal(tmp_path: Path) -> None:
    """An isolated source stage contains tracked code plus one complete local portal copy."""
    project = Path(__file__).resolve().parents[2]
    staged = tmp_path / "staged"
    portal = tmp_path / "portal"
    (portal / ".vite").mkdir(parents=True)
    (portal / "assets").mkdir()
    (portal / "index.html").write_text("<html></html>", encoding="utf-8")
    (portal / "routes.json").write_text('{"public":["/"],"organizer":[""]}', encoding="utf-8")
    (portal / ".vite" / "manifest.json").write_text("{}", encoding="utf-8")
    (portal / "assets" / "index.js").write_text("export {};", encoding="utf-8")

    stage_release_tree(project, staged, portal_root=portal)

    assert (staged / "pyproject.toml").is_file()
    assert (staged / "demo" / "__main__.py").is_file()
    assert (staged / "backend" / "templates" / "emails").is_dir()
    bundled = staged / "demo" / "_portal"
    assert (bundled / "index.html").read_text(encoding="utf-8") == "<html></html>"
    assert (bundled / ".vite" / "manifest.json").is_file()
    assert (bundled / "assets" / "index.js").is_file()
    assert (bundled / "routes.json").is_file()
    assert not (staged / "demo" / "tests").exists()
    assert not (staged / "backend" / "tests").exists()


def test_stage_release_tree_requires_complete_portal(tmp_path: Path) -> None:
    """Release staging fails clearly instead of falling back to a remote portal."""
    project = Path(__file__).resolve().parents[2]
    with pytest.raises(SystemExit, match="frontend portal build is missing"):
        stage_release_tree(project, tmp_path / "staged", portal_root=tmp_path / "missing")


def test_release_workflow_builds_both_visitor_paths_without_pyinstaller_dependency() -> None:
    """Release CI builds one slim wheel plus standalone binaries on every target OS."""
    project = Path(__file__).resolve().parents[2]
    workflow = (project / ".github" / "workflows" / "demo-release.yml").read_text(encoding="utf-8")
    pyproject = (project / "pyproject.toml").read_text(encoding="utf-8")

    assert "--wheel-only" in workflow
    assert "--binary-only" in workflow
    assert "--no-smoke" not in workflow
    assert "ubuntu-latest" in workflow
    assert "windows-latest" in workflow
    assert "macos-latest" in workflow
    assert "gh release upload" in workflow
    assert "pyinstaller" not in pyproject.lower()
