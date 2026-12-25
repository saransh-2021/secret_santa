"""Build and offline-smoke the local demo wheel and standalone executable."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from http.client import HTTPResponse
from pathlib import Path
from queue import Empty, Queue
from typing import IO, Protocol, cast

from demo.scenarios import CLIENT_SCENARIO_IDS, SCENARIO_MODULES

_PROJECT_NAME = "secret_santa_platform"
_PROJECT_SCRIPT = "secret-santa-demo"
_BUILD_TIMEOUT_SECONDS = 1_800
_PROCESS_START_TIMEOUT_SECONDS = 45
_SERVER_READY_TIMEOUT_SECONDS = 180
_REQUEST_TIMEOUT_SECONDS = 10
_CAPTURABLE_OUTPUT_LINES = 20
_PYINSTALLER_PACKAGE = "pyinstaller"
_WINDOWS_ICON_RELATIVE = Path("frontend") / "src" / "assets" / "brand" / "secret-santa.ico"
_EXCLUDED_BINARY_MODULES = (
    "asyncpg",
    "sqlalchemy",
    "pymongo",
    "beanie",
    "lazy_model",
    "aiosqlite",
    "win32com",
)
DEMO_RUNTIME_PACKAGE_NAMES = (
    "babel",
    "cryptography",
    "fastapi",
    "httpx",
    "itsdangerous",
    "jinja2",
    "openpyxl",
    "pillow",
    "pillow-heif",
    "pydantic",
    "pydantic-settings",
    "pyotp",
    "python-dotenv",
    "python-multipart",
    "tzdata",
    "uvicorn",
)
_REQUIRED_PORTAL_FILES = (
    Path("index.html"),
    Path("routes.json"),
    Path(".vite") / "manifest.json",
)


class ReleaseBuildError(RuntimeError):
    """A release artifact could not be staged, built or smoke-tested."""


class _PolledProcess(Protocol):
    """Minimal process surface used by bounded smoke readiness checks."""

    def poll(self) -> int | None:
        """Return an exit code once the process has stopped, otherwise None."""


class _LinkParser(HTMLParser):
    """Find one anchor href by its visible text, regardless of attribute order."""

    def __init__(self, label: str) -> None:
        """Track the requested link label while parsing one document."""
        super().__init__()
        self.label = label
        self.href: str | None = None
        self._candidate_href: str | None = None
        self._candidate_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Capture anchor text and href candidates from start tags."""
        if tag != "a":
            return
        attributes = dict(attrs)
        self._candidate_href = attributes.get("href")
        self._candidate_text = []

    def handle_data(self, data: str) -> None:
        """Collect text inside the current anchor candidate."""
        if self._candidate_href is not None:
            self._candidate_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        """Store the href when one anchor matches the requested label."""
        if tag != "a":
            return
        if self.href is None and "".join(self._candidate_text).strip() == self.label:
            self.href = self._candidate_href
        self._candidate_href = None
        self._candidate_text = []


@dataclass(frozen=True, slots=True)
class ReleaseArtifacts:
    """Paths produced by one release packaging run."""

    wheel: Path | None
    standalone: Path | None


def _dependency_name(specification: str) -> str:
    """Return a normalized distribution name from one PEP 508 dependency string."""
    return re.split(r"[<=>!~; \[]", specification, maxsplit=1)[0].lower().replace("_", "-")


def slim_project_text(original: str) -> str:
    """Trim staged dependencies and include the hidden Vite manifest in package data."""
    parsed = tomllib.loads(original)
    dependencies = parsed["project"]["dependencies"]
    if not isinstance(dependencies, list) or not all(
        isinstance(item, str) for item in dependencies
    ):
        raise ReleaseBuildError("The project dependency list is not a string array.")
    retained = [
        item for item in dependencies if _dependency_name(item) in DEMO_RUNTIME_PACKAGE_NAMES
    ]
    retained_names = {_dependency_name(item) for item in retained}
    missing = set(DEMO_RUNTIME_PACKAGE_NAMES) - retained_names
    if missing:
        raise ReleaseBuildError(
            "The project dependency list is missing required demo packages: "
            f"{', '.join(sorted(missing))}."
        )
    dependency_block = re.compile(r"(?ms)^dependencies = \[\n.*?^\]\n")
    rendered = "dependencies = [\n" + "".join(f'    "{item}",\n' for item in retained) + "]\n"
    changed, count = dependency_block.subn(rendered, original, count=1)
    if count != 1:
        raise ReleaseBuildError("Could not replace the staged project dependency list.")
    portal_data = 'demo = ["web/*", "_portal/**/*"]'
    complete_portal_data = 'demo = ["web/*", "_portal/**/*", "_portal/.vite/*"]'
    if changed.count(complete_portal_data) != 1:
        if changed.count(portal_data) != 1:
            raise ReleaseBuildError(
                "Could not add the hidden Vite manifest to staged package data."
            )
        changed = changed.replace(portal_data, complete_portal_data)
    parsed_changed = tomllib.loads(changed)
    actual = set(parsed_changed["project"]["dependencies"])
    if actual != set(retained):
        raise ReleaseBuildError("The staged dependency rewrite did not preserve the expected list.")
    return changed


def _tracked_files(project_root: Path) -> tuple[Path, ...]:
    """List committed source files without including ignored build or cache output."""
    git = shutil.which("git")
    if git is None:
        raise ReleaseBuildError("Git is required to stage tracked release source.")
    result = subprocess.run(  # noqa: S603
        [git, "ls-files", "-z"],
        cwd=project_root,
        check=False,
        capture_output=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise ReleaseBuildError("Unable to list tracked release source files.")
    return tuple(Path(item.decode("utf-8")) for item in result.stdout.split(b"\0") if item)


def _portal_is_complete(root: Path) -> bool:
    """Return whether a portal directory has all required local assets."""
    return (
        all((root / item).is_file() for item in _REQUIRED_PORTAL_FILES)
        and (root / "assets").is_dir()
    )


def stage_release_tree(
    project_root: Path,
    destination: Path,
    *,
    portal_root: Path | None = None,
) -> Path:
    """Copy tracked source and the built portal into an isolated release tree."""
    source = project_root.resolve()
    portal = (portal_root or source / "frontend" / "dist").resolve()
    if not _portal_is_complete(portal):
        raise SystemExit(
            "The frontend portal build is missing; run `npm --prefix frontend run build` "
            "and generate frontend/dist/routes.json."
        )
    if destination.exists() and any(destination.iterdir()):
        raise ReleaseBuildError("The release staging directory must be empty.")
    destination.mkdir(parents=True, exist_ok=True)
    for relative in _tracked_files(source):
        if relative.parts[:2] in {("backend", "tests"), ("demo", "tests")}:
            continue
        source_path = source / relative
        if not source_path.is_file():
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, target)
    source_icon = source / _WINDOWS_ICON_RELATIVE
    target_icon = destination / _WINDOWS_ICON_RELATIVE
    if source_icon.is_file() and not target_icon.is_file():
        target_icon.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_icon, target_icon)
    bundled = destination / "demo" / "_portal"
    if bundled.exists():
        shutil.rmtree(bundled)
    shutil.copytree(portal, bundled)
    pyproject = destination / "pyproject.toml"
    if not pyproject.is_file():
        raise ReleaseBuildError("Tracked release source has no pyproject.toml.")
    return destination


def _prepare_output_directory(out_dir: Path) -> Path:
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


def _run(command: Sequence[str], *, cwd: Path, timeout: int = _BUILD_TIMEOUT_SECONDS) -> None:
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


def _build_wheel(staging: Path, out_dir: Path) -> Path:
    """Build one universal wheel from the slim staged source."""
    pyproject = staging / "pyproject.toml"
    pyproject.write_text(slim_project_text(pyproject.read_text(encoding="utf-8")), encoding="utf-8")
    wheel_dir = staging / "wheel-build"
    wheel_dir.mkdir()
    _run(["uv", "build", "--wheel", "--out-dir", str(wheel_dir), str(staging)], cwd=staging)
    wheels = sorted(wheel_dir.glob(f"{_PROJECT_NAME}-*.whl"))
    if len(wheels) != 1:
        raise ReleaseBuildError("Wheel build did not produce exactly one release wheel.")
    artifact = out_dir / wheels[0].name
    shutil.copy2(wheels[0], artifact)
    return artifact


def _venv_python(path: Path) -> Path:
    """Return the Python executable for one isolated uv-created environment."""
    if os.name == "nt":
        return path / "Scripts" / "python.exe"
    return path / "bin" / "python"


def _install_wheel_for_smoke(wheel: Path, environment: Path) -> Path:
    """Install one wheel without development extras into an isolated uv environment."""
    _run(["uv", "venv", "--python", "3.13", str(environment)], cwd=environment.parent)
    python = _venv_python(environment)
    _run(["uv", "pip", "install", "--python", str(python), str(wheel)], cwd=environment.parent)
    if os.name == "nt":
        return environment / "Scripts" / f"{_PROJECT_SCRIPT}.exe"
    return environment / "bin" / _PROJECT_SCRIPT


def _standalone_icon(staging: Path, system: str | None = None) -> Path | None:
    """Return the staged Windows icon, or None when building another platform."""
    if (system or platform.system()).lower() != "windows":
        return None
    icon = staging / _WINDOWS_ICON_RELATIVE
    if not icon.is_file():
        raise ReleaseBuildError("The Windows release icon is missing from staged source.")
    return icon


def _standalone_release_name(system: str | None = None) -> str:
    """Return one release-wide unique standalone filename for the target OS."""
    current = (system or platform.system()).lower()
    platform_names = {"windows": "windows", "darwin": "macos", "linux": "linux"}
    try:
        platform_name = platform_names[current]
    except KeyError as exc:
        raise ReleaseBuildError(f"Unsupported standalone release platform: {current}.") from exc
    extension = ".exe" if current == "windows" else ""
    return f"{_PROJECT_SCRIPT}-{platform_name}{extension}"


def _build_standalone(staging: Path, out_dir: Path, work_root: Path) -> Path:
    """Build a one-file PyInstaller executable in an isolated temporary environment."""
    pyproject = staging / "pyproject.toml"
    slim = slim_project_text(pyproject.read_text(encoding="utf-8"))
    pyproject.write_text(slim, encoding="utf-8")
    environment = work_root / "pyinstaller-env"
    _run(["uv", "venv", "--python", "3.13", str(environment)], cwd=work_root)
    python = _venv_python(environment)
    _run(
        ["uv", "pip", "install", "--python", str(python), _PYINSTALLER_PACKAGE, str(staging)],
        cwd=work_root,
    )
    output_root = work_root / "standalone-dist"
    spec_root = work_root / "standalone-spec"
    work_path = work_root / "standalone-work"
    separator = ";" if os.name == "nt" else ":"
    add_data = [
        f"{staging / 'backend' / 'templates' / 'emails'}{separator}backend/templates/emails",
        f"{staging / 'demo' / 'web'}{separator}demo/web",
        f"{staging / 'demo' / '_portal'}{separator}demo/_portal",
    ]
    command = [
        str(python),
        "-m",
        "PyInstaller",
        "--onefile",
        "--noconfirm",
        "--clean",
        "--name",
        _PROJECT_SCRIPT,
        "--paths",
        str(staging),
        "--distpath",
        str(output_root),
        "--specpath",
        str(spec_root),
        "--workpath",
        str(work_path),
    ]
    icon = _standalone_icon(staging)
    if icon is not None:
        command.extend(("--icon", str(icon)))
    for data in add_data:
        command.extend(("--add-data", data))
    for module in SCENARIO_MODULES:
        command.extend(("--hidden-import", module))
    for module in _EXCLUDED_BINARY_MODULES:
        command.extend(("--exclude-module", module))
    command.append(str(staging / "demo" / "__main__.py"))
    _run(command, cwd=staging)
    executable_name = f"{_PROJECT_SCRIPT}.exe" if os.name == "nt" else _PROJECT_SCRIPT
    built = output_root / executable_name
    if not built.is_file():
        raise ReleaseBuildError("PyInstaller did not produce the standalone executable.")
    artifact = out_dir / _standalone_release_name()
    shutil.copy2(built, artifact)
    return artifact


def _read_launch_url(stream: IO[str], process: subprocess.Popen[str]) -> str:
    """Read the launcher URL from stdout with a bounded process-start deadline."""
    urls: Queue[str] = Queue(maxsize=1)
    captured: deque[str] = deque(maxlen=_CAPTURABLE_OUTPUT_LINES)

    def reader() -> None:
        """Capture bounded launcher output and queue the first demo URL."""
        marker = "Secret Santa demo: "
        url_found = False
        for line in stream:
            captured.append(line.rstrip())
            if not url_found and marker in line:
                urls.put(line.partition(marker)[2].strip())
                url_found = True

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    deadline = time.monotonic() + _PROCESS_START_TIMEOUT_SECONDS
    while process.poll() is None:
        if time.monotonic() >= deadline:
            tail = "\n".join(captured)
            detail = f"\n{tail}" if tail else ""
            raise ReleaseBuildError(
                f"Demo launcher did not start before the release timeout.{detail}"
            )
        try:
            url = urls.get(timeout=1)
        except Empty:
            continue
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme == "http" and parsed.hostname == "127.0.0.1":
            return f"{parsed.scheme}://{parsed.netloc}"
        raise ReleaseBuildError("Launcher selected an unexpected demo origin.")
    thread.join(timeout=1)
    tail = "\n".join(captured)
    detail = f"\n{tail}" if tail else ""
    raise ReleaseBuildError(f"Demo launcher exited before advertising its loopback URL.{detail}")


def _open_loopback(request: str | urllib.request.Request) -> HTTPResponse:
    """Open one URL only when it targets the expected plain-HTTP loopback host."""
    url = request.full_url if isinstance(request, urllib.request.Request) else request
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
        raise ReleaseBuildError("Release smoke requests must use the IPv4 loopback origin.")
    return cast(
        HTTPResponse,
        urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT_SECONDS),  # noqa: S310
    )


def _get_json(base_url: str, path: str) -> dict[str, object]:
    """Read one JSON response from the running loopback demo."""
    with _open_loopback(base_url + path) as response:
        value = json.loads(response.read().decode("utf-8"))
    if not isinstance(value, dict):
        raise ReleaseBuildError(f"Demo route {path} did not return a JSON object.")
    return value


def _get_json_array(base_url: str, path: str) -> list[object]:
    """Read one JSON-array response from the running loopback demo."""
    with _open_loopback(base_url + path) as response:
        value = json.loads(response.read().decode("utf-8"))
    if not isinstance(value, list):
        raise ReleaseBuildError(f"Demo route {path} did not return a JSON array.")
    return value


def _wait_for_json(
    base_url: str,
    path: str,
    process: _PolledProcess,
) -> dict[str, object]:
    """Retry a startup probe until the launcher binds or exits its bounded deadline."""
    deadline = time.monotonic() + _SERVER_READY_TIMEOUT_SECONDS
    while process.poll() is None and time.monotonic() < deadline:
        try:
            return _get_json(base_url, path)
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError:
            time.sleep(0.1)
    raise ReleaseBuildError("Demo launcher did not become healthy before the release timeout.")


def _post_form(base_url: str, path: str, values: dict[str, str]) -> None:
    """Submit one same-origin browser form and require an HTTP success response."""
    request = urllib.request.Request(  # noqa: S310
        base_url + path,
        data=urllib.parse.urlencode(values).encode("utf-8"),
        headers={"Origin": base_url, "X-Requested-With": "XMLHttpRequest"},
        method="POST",
    )
    with _open_loopback(request):
        return


def _stop_process(process: subprocess.Popen[str]) -> None:
    """Terminate one smoke process and, on Windows, every one-file child process."""
    if os.name == "nt":
        taskkill = shutil.which("taskkill")
        if taskkill is not None:
            subprocess.run(  # noqa: S603
                [taskkill, "/PID", str(process.pid), "/T", "/F"],
                check=False,
                capture_output=True,
                timeout=10,
            )
    else:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _smoke_pages(base_url: str) -> None:
    """Require the public portal and demo controls to return successful HTML."""
    for path in ("/", "/__demo"):
        with _open_loopback(base_url + path) as response:
            if response.status != 200:
                raise ReleaseBuildError(f"Artifact smoke route {path} did not return 200.")


def _smoke_compact_catalog(base_url: str) -> None:
    """Require packaged demos to expose only the curated client scenario catalog."""
    payload = _get_json_array(base_url, "/__demo/api/scenarios")
    ids = [item.get("id") for item in payload if isinstance(item, dict)]
    if ids != list(CLIENT_SCENARIO_IDS):
        raise ReleaseBuildError("Release artifact did not use the compact client catalog.")


def _smoke_participant_unwrap(base_url: str) -> dict[str, object]:
    """Use the first zero-spoiler participant pass against the real reveal route."""
    helper = _get_json(base_url, "/__demo/api/session")
    passes = helper.get("participant_passes")
    organizer = helper.get("organizer")
    if not isinstance(passes, list) or not passes or not isinstance(organizer, dict):
        raise ReleaseBuildError("Demo helper data is unavailable in the release artifact.")
    participant = passes[0]
    if not isinstance(participant, dict):
        raise ReleaseBuildError("Participant pass data is invalid in the release artifact.")
    _post_form(
        base_url,
        "/api/reveal",
        {"giver_id": str(participant["giver_id"]), "pin": str(participant["pin"])},
    )
    return organizer


def _link_href(document: str, label: str) -> str | None:
    """Return the href for an anchor with the requested visible label."""
    parser = _LinkParser(label)
    parser.feed(document)
    parser.close()
    return parser.href


def _smoke_organizer_login(base_url: str, organizer: dict[str, object]) -> None:
    """Authenticate with the temporary organizer PIN and live TOTP code."""
    with _open_loopback(base_url + "/__demo") as page:
        control_html = page.read().decode("utf-8")
    organizer_href = _link_href(control_html, "Organizer portal")
    if organizer_href is None:
        raise ReleaseBuildError("Organizer portal link is unavailable in the release artifact.")
    _post_form(
        base_url,
        organizer_href + "/api",
        {"admin_pin": str(organizer["pin"]), "totp_code": str(organizer["totp"])},
    )


def _smoke_requests(base_url: str, process: subprocess.Popen[str]) -> None:
    """Run all release HTTP contracts against one bound demo process."""
    health = _wait_for_json(base_url, "/health", process)
    if health.get("status") != "ok":
        raise ReleaseBuildError("Release artifact failed the health check.")
    _smoke_pages(base_url)
    _smoke_compact_catalog(base_url)
    organizer = _smoke_participant_unwrap(base_url)
    _smoke_organizer_login(base_url, organizer)


def smoke_artifact(command: Sequence[str], *, cwd: Path) -> None:
    """Launch one artifact headlessly and exercise health, portal, unwrap and MFA login."""
    environment = {
        **os.environ,
        "PYTHONUNBUFFERED": "1",
        "DATABASE_PLUGIN": "mongodb",
        "DATABASE_URL": "mongodb://external.invalid/demo",
        "REDIS_URL": "redis://external.invalid/demo",
        "GOOGLE_SCRIPT_WEBHOOK_URL": "https://external.invalid/hook",
        "DETERMINISTIC_SEED": "7",
        "RENDER_EXTERNAL_URL": "https://external.invalid",
    }
    process = subprocess.Popen(  # noqa: S603
        [*command, "--no-browser"],
        cwd=cwd,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        if process.stdout is None:
            raise ReleaseBuildError("Release process did not expose startup output.")
        base_url = _read_launch_url(process.stdout, process)
        _smoke_requests(base_url, process)
    except urllib.error.URLError as exc:
        raise ReleaseBuildError(
            f"Release artifact HTTP smoke check failed ({type(exc).__name__})."
        ) from exc
    finally:
        _stop_process(process)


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
    output = _prepare_output_directory(out_dir)
    wheel: Path | None = None
    standalone: Path | None = None
    with tempfile.TemporaryDirectory(prefix="ss_demo_release_", dir=tempfile.gettempdir()) as temp:
        work_root = Path(temp)
        staging = stage_release_tree(project_root, work_root / "source", portal_root=portal_root)
        if build_wheel:
            wheel = _build_wheel(staging, output)
            if smoke:
                wheel_environment = work_root / "wheel-smoke-env"
                command = _install_wheel_for_smoke(wheel, wheel_environment)
                smoke_artifact([str(command)], cwd=work_root)
                python = _venv_python(wheel_environment)
                smoke_artifact([str(python), "-m", "demo"], cwd=work_root)
        if build_standalone:
            standalone = _build_standalone(staging, output, work_root)
            if smoke:
                smoke_artifact([str(standalone)], cwd=work_root)
    return ReleaseArtifacts(wheel=wheel, standalone=standalone)


def _parser() -> argparse.ArgumentParser:
    """Build the release packaging command parser."""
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
    project_root = Path(__file__).resolve().parents[1]
    result = build_release_artifacts(
        project_root=project_root,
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


if __name__ == "__main__":
    raise SystemExit(main())
