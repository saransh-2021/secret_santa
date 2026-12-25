"""Build wheel and standalone release artifacts."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from demo.constants import WINDOWS_ICON_RELATIVE_PATH
from demo.release.metadata import ReleaseBuildError, ReleaseMetadata, slim_project_text
from demo.scenarios import SCENARIO_MODULES

_BUILD_TIMEOUT_SECONDS: Final[int] = 1_800
_SMOKE_PYTHON_VERSION: Final[str] = "3.13"
_PYINSTALLER_PACKAGE: Final[str] = "pyinstaller"
_EXCLUDED_BINARY_MODULES: Final[tuple[str, ...]] = (
    "asyncpg",
    "sqlalchemy",
    "pymongo",
    "beanie",
    "lazy_model",
    "aiosqlite",
    "win32com",
)


def run_command(
    command: Sequence[str],
    *,
    cwd: Path,
    timeout: int = _BUILD_TIMEOUT_SECONDS,
) -> None:
    """Run one bounded release command and surface a safe summarized failure."""
    result = subprocess.run(  # noqa: S603
        list(command),
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    if result.returncode != 0:
        output = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
        tail = "\n".join(output.splitlines()[-40:])
        raise ReleaseBuildError(f"Release command failed ({result.returncode}):\n{tail}")


def venv_python(path: Path) -> Path:
    """Return the Python executable for one isolated uv-created environment."""
    if os.name == "nt":
        return path / "Scripts" / "python.exe"
    return path / "bin" / "python"


def standalone_icon(staging: Path, system: str | None = None) -> Path | None:
    """Return the branded Windows icon and reject a missing or linked release asset."""
    if (system or os_platform_system()).lower() != "windows":
        return None
    icon = staging / WINDOWS_ICON_RELATIVE_PATH
    if icon.is_symlink():
        raise ReleaseBuildError("The Windows release icon must not be a symlink.")
    if not icon.is_file():
        raise ReleaseBuildError("The Windows release icon is missing from staged source.")
    return icon


def os_platform_system() -> str:
    """Return the host platform while keeping platform usage explicit for tests."""
    import platform

    return platform.system()


def build_wheel(staging: Path, out_dir: Path, metadata: ReleaseMetadata) -> Path:
    """Build one universal wheel from the slim staged source."""
    pyproject = staging / "pyproject.toml"
    pyproject.write_text(slim_project_text(pyproject.read_text(encoding="utf-8")), encoding="utf-8")
    wheel_dir = staging / "wheel-build"
    wheel_dir.mkdir()
    run_command(["uv", "build", "--wheel", "--out-dir", str(wheel_dir), str(staging)], cwd=staging)
    wheels = sorted(wheel_dir.glob(metadata.wheel_filename))
    if len(wheels) != 1:
        raise ReleaseBuildError("Wheel build did not produce exactly one release wheel.")
    artifact = out_dir / wheels[0].name
    shutil.copy2(wheels[0], artifact)
    return artifact


def install_wheel_for_smoke(
    wheel: Path,
    environment: Path,
    metadata: ReleaseMetadata,
) -> Path:
    """Install one wheel without development extras into an isolated uv environment."""
    run_command(
        ["uv", "venv", "--python", _SMOKE_PYTHON_VERSION, str(environment)],
        cwd=environment.parent,
    )
    python = venv_python(environment)
    run_command(
        ["uv", "pip", "install", "--python", str(python), str(wheel)],
        cwd=environment.parent,
    )
    if os.name == "nt":
        return environment / "Scripts" / f"{metadata.script_name}.exe"
    return environment / "bin" / metadata.script_name


def build_standalone(
    staging: Path,
    out_dir: Path,
    work_root: Path,
    metadata: ReleaseMetadata,
) -> Path:
    """Build a one-file PyInstaller executable in an isolated temporary environment."""
    pyproject = staging / "pyproject.toml"
    pyproject.write_text(slim_project_text(pyproject.read_text(encoding="utf-8")), encoding="utf-8")
    environment = work_root / "pyinstaller-env"
    run_command(["uv", "venv", "--python", _SMOKE_PYTHON_VERSION, str(environment)], cwd=work_root)
    python = venv_python(environment)
    run_command(
        ["uv", "pip", "install", "--python", str(python), _PYINSTALLER_PACKAGE, str(staging)],
        cwd=work_root,
    )
    output_root = work_root / "standalone-dist"
    spec_root = work_root / "standalone-spec"
    work_path = work_root / "standalone-work"
    separator = ";" if os.name == "nt" else ":"
    command = [
        str(python),
        "-m",
        "PyInstaller",
        "--onefile",
        "--noconfirm",
        "--clean",
        "--name",
        metadata.script_name,
        "--paths",
        str(staging),
        "--distpath",
        str(output_root),
        "--specpath",
        str(spec_root),
        "--workpath",
        str(work_path),
    ]
    icon = standalone_icon(staging)
    if icon is not None:
        command.extend(("--icon", str(icon)))
    for source, target in (
        (staging / "backend" / "templates" / "emails", "backend/templates/emails"),
        (staging / "demo" / "web", "demo/web"),
        (staging / "demo" / "_portal", "demo/_portal"),
    ):
        command.extend(("--add-data", f"{source}{separator}{target}"))
    for module in SCENARIO_MODULES:
        command.extend(("--hidden-import", module))
    for module in _EXCLUDED_BINARY_MODULES:
        command.extend(("--exclude-module", module))
    command.append(str(staging / "demo" / "__main__.py"))
    run_command(command, cwd=staging)
    executable_name = f"{metadata.script_name}.exe" if os.name == "nt" else metadata.script_name
    built = output_root / executable_name
    if not built.is_file():
        raise ReleaseBuildError("PyInstaller did not produce the standalone executable.")
    artifact = out_dir / metadata.standalone_release_name()
    shutil.copy2(built, artifact)
    return artifact
