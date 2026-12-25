"""Securely stage tracked release source and the built demo portal."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from demo.constants import WINDOWS_ICON_RELATIVE_PATH
from demo.release.metadata import ReleaseBuildError

_GIT_TIMEOUT_SECONDS: Final[int] = 30
_REQUIRED_PORTAL_FILES: Final[tuple[Path, ...]] = (
    Path("index.html"),
    Path("routes.json"),
    Path(".vite") / "manifest.json",
)


def prepare_output_directory(out_dir: Path) -> Path:
    """Resolve an output directory under a trusted temporary directory."""
    output = out_dir.resolve()
    trusted_roots = [Path(tempfile.gettempdir()).resolve()]
    runner_temp = os.environ.get("RUNNER_TEMP")
    if runner_temp:
        trusted_roots.append(Path(runner_temp).resolve())
    if not any(output.is_relative_to(root) for root in trusted_roots):
        raise ReleaseBuildError(
            "Release artifacts must be written under a trusted temporary directory."
        )
    output.mkdir(parents=True, exist_ok=True)
    return output


def _tracked_files(project_root: Path) -> tuple[Path, ...]:
    """List tracked source files without including ignored build or cache output."""
    git = shutil.which("git")
    if git is None:
        raise ReleaseBuildError("Git is required to stage tracked release source.")
    result = subprocess.run(  # noqa: S603
        [git, "ls-files", "-z"],
        cwd=project_root,
        check=False,
        capture_output=True,
        timeout=_GIT_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise ReleaseBuildError("Unable to list tracked release source files.")
    return tuple(Path(item.decode("utf-8")) for item in result.stdout.split(b"\0") if item)


def _portal_is_complete(root: Path) -> bool:
    return (
        all((root / item).is_file() for item in _REQUIRED_PORTAL_FILES)
        and (root / "assets").is_dir()
    )


def _safe_copy(source: Path, target: Path, *, source_root: Path, target_root: Path) -> None:
    if source.is_symlink():
        raise ReleaseBuildError(f"Release staging rejects symlink source: {source}.")
    resolved_source = source.resolve()
    resolved_target = target.resolve()
    if not resolved_source.is_relative_to(source_root):
        raise ReleaseBuildError(f"Release staging source escapes its root: {source}.")
    if not resolved_target.is_relative_to(target_root):
        raise ReleaseBuildError(f"Release staging target escapes its root: {target}.")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def _portal_entries(root: Path) -> Iterator[Path]:
    for current, directories, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in (*directories, *files):
            entry = base / name
            if entry.is_symlink():
                raise ReleaseBuildError(f"Release staging rejects portal symlink: {entry}.")
            yield entry


def _copy_portal(portal: Path, destination: Path) -> None:
    portal_root = portal.resolve()
    target_root = destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    for source in _portal_entries(portal):
        relative = source.relative_to(portal)
        target = destination / relative
        if source.is_dir():
            if not source.resolve().is_relative_to(portal_root):
                raise ReleaseBuildError(f"Release portal directory escapes its root: {source}.")
            if not target.resolve().is_relative_to(target_root):
                raise ReleaseBuildError(f"Release portal target escapes its root: {target}.")
            target.mkdir(parents=True, exist_ok=True)
            continue
        _safe_copy(source, target, source_root=portal_root, target_root=target_root)


def stage_release_tree(
    project_root: Path,
    destination: Path,
    *,
    portal_root: Path | None = None,
) -> Path:
    """Copy tracked source and the built portal into an isolated release tree."""
    source_root = project_root.resolve()
    portal_candidate = portal_root or source_root / "frontend" / "dist"
    if portal_candidate.is_symlink():
        raise ReleaseBuildError("The release portal root must not be a symlink.")
    portal = portal_candidate.resolve()
    if not _portal_is_complete(portal):
        raise SystemExit(
            "The frontend portal build is missing; run `npm --prefix frontend run build` "
            "and generate frontend/dist/routes.json."
        )
    if destination.is_symlink():
        raise ReleaseBuildError("The release staging directory must not be a symlink.")
    if destination.exists() and any(destination.iterdir()):
        raise ReleaseBuildError("The release staging directory must be empty.")
    destination.mkdir(parents=True, exist_ok=True)
    destination_root = destination.resolve()
    for relative in _tracked_files(source_root):
        if relative.parts[:2] in {("backend", "tests"), ("demo", "tests")}:
            continue
        source_path = source_root / relative
        if not source_path.exists() and not source_path.is_symlink():
            continue
        if source_path.is_symlink():
            raise ReleaseBuildError(f"Release staging rejects tracked symlink: {relative}.")
        if not source_path.is_file():
            continue
        _safe_copy(
            source_path,
            destination / relative,
            source_root=source_root,
            target_root=destination_root,
        )
    source_icon = source_root / WINDOWS_ICON_RELATIVE_PATH
    if source_icon.is_symlink():
        raise ReleaseBuildError("The Windows release icon must not be a symlink.")
    if source_icon.is_file():
        _safe_copy(
            source_icon,
            destination / WINDOWS_ICON_RELATIVE_PATH,
            source_root=source_root,
            target_root=destination_root,
        )
    bundled = destination / "demo" / "_portal"
    if bundled.exists():
        shutil.rmtree(bundled)
    _copy_portal(portal, bundled)
    if not (destination / "pyproject.toml").is_file():
        raise ReleaseBuildError("Tracked release source has no pyproject.toml.")
    return destination
