"""Build and offline-smoke local demo release artifacts."""

from __future__ import annotations

import argparse
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from demo.release.build import build_standalone as build_standalone_artifact
from demo.release.build import build_wheel as build_wheel_artifact
from demo.release.build import (
    install_wheel_for_smoke,
    standalone_icon,
    venv_python,
)
from demo.release.metadata import (
    DEMO_RUNTIME_PACKAGE_NAMES,
    ReleaseBuildError,
    dependency_name,
    load_release_metadata,
    slim_project_text,
)
from demo.release.smoke import smoke_artifact
from demo.release.staging import prepare_output_directory, stage_release_tree

__all__ = (
    "DEMO_RUNTIME_PACKAGE_NAMES",
    "ReleaseArtifacts",
    "ReleaseBuildError",
    "build_release_artifacts",
    "main",
    "slim_project_text",
    "smoke_artifact",
    "stage_release_tree",
)


@dataclass(frozen=True, slots=True)
class ReleaseArtifacts:
    """Paths produced by one release packaging run."""

    wheel: Path | None
    standalone: Path | None


def build_release_artifacts(
    *,
    project_root: Path,
    out_dir: Path,
    portal_root: Path | None = None,
    build_wheel: bool = True,
    build_standalone: bool = True,
    smoke: bool = True,
) -> ReleaseArtifacts:
    """Build requested release artifacts and optionally smoke both in clean processes."""
    if not build_wheel and not build_standalone:
        raise ReleaseBuildError("At least one release artifact must be selected.")
    output = prepare_output_directory(out_dir)
    metadata = load_release_metadata(project_root / "pyproject.toml")
    wheel: Path | None = None
    standalone: Path | None = None
    with tempfile.TemporaryDirectory(prefix="ss_demo_release_", dir=tempfile.gettempdir()) as temp:
        work_root = Path(temp)
        staging = stage_release_tree(project_root, work_root / "source", portal_root=portal_root)
        if build_wheel:
            wheel = build_wheel_artifact(staging, output, metadata)
            if smoke:
                environment = work_root / "wheel-smoke-env"
                command = install_wheel_for_smoke(wheel, environment, metadata)
                smoke_artifact([str(command)], cwd=work_root)
                smoke_artifact([str(venv_python(environment)), "-m", "demo"], cwd=work_root)
        if build_standalone:
            standalone = build_standalone_artifact(staging, output, work_root, metadata)
            if smoke:
                smoke_artifact([str(standalone)], cwd=work_root)
    return ReleaseArtifacts(wheel=wheel, standalone=standalone)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build offline Secret Santa demo artifacts.")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--portal-root", type=Path)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--wheel-only", action="store_true")
    selection.add_argument("--binary-only", action="store_true")
    parser.add_argument("--no-smoke", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Build and smoke the selected release artifacts from the repository root."""
    arguments = _parser().parse_args(argv)
    result = build_release_artifacts(
        project_root=Path(__file__).resolve().parents[1],
        out_dir=arguments.out_dir,
        portal_root=arguments.portal_root,
        build_wheel=not arguments.binary_only,
        build_standalone=not arguments.wheel_only,
        smoke=not arguments.no_smoke,
    )
    if result.wheel is not None:
        print(result.wheel)
    if result.standalone is not None:
        print(result.standalone)
    return 0


_dependency_name = dependency_name
_prepare_output_directory = prepare_output_directory
_standalone_icon = standalone_icon


if __name__ == "__main__":
    raise SystemExit(main())
