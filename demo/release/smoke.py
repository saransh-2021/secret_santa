"""Hermetic HTTP smoke checks for release artifacts."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPResponse
from pathlib import Path
from typing import Final, cast

from demo.constants import (
    CLIENT_SCENARIO_IDS,
    DEMO_LAUNCH_PREFIX,
    DEMO_PATH_PREFIX,
    DEMO_SCENARIOS_API_PATH,
    DEMO_SESSION_API_PATH,
    LOOPBACK_HOST,
)
from demo.release import (
    LaunchReader,
    PolledProcess,
    isolated_environment,
    post_form,
    start_launch_reader,
    wait_for_launch_url,
)
from demo.release import link_href as _link_href
from demo.release.metadata import HealthResponse, ParticipantPass, ReleaseBuildError, _nonempty
from demo.release.metadata import parse_session as _parse_release_session

_PROCESS_START_TIMEOUT_SECONDS: Final[int] = 45
_SERVER_READY_TIMEOUT_SECONDS: Final[int] = 180
_REQUEST_TIMEOUT_SECONDS: Final[int] = 10
_QUEUE_POLL_SECONDS: Final[float] = 1.0
_THREAD_JOIN_TIMEOUT_SECONDS: Final[float] = 2.0
_RETRY_INTERVAL_SECONDS: Final[float] = 0.1
_TASKKILL_TIMEOUT_SECONDS: Final[int] = 10
_PROCESS_WAIT_TIMEOUT_SECONDS: Final[int] = 10
_PROCESS_KILL_WAIT_TIMEOUT_SECONDS: Final[int] = 5
_OS_RUNTIME_ENV_NAMES: Final[tuple[str, ...]] = tuple(
    (  # noqa: SIM905 - compact explicit runtime allowlist
        "PATH SYSTEMROOT WINDIR COMSPEC PATHEXT TEMP TMP TMPDIR HOME USERPROFILE "
        "APPDATA LOCALAPPDATA HOMEDRIVE HOMEPATH LANG LC_ALL SSL_CERT_FILE SSL_CERT_DIR"
    ).split()
)
_POISON_ENV: Final[dict[str, str]] = {
    "PYTHONUNBUFFERED": "1",
    "DATABASE_PLUGIN": "mongodb",
    "DATABASE_URL": "mongodb://external.invalid/demo",
    "REDIS_URL": "redis://external.invalid/demo",
    "GOOGLE_SCRIPT_WEBHOOK_URL": "https://external.invalid/hook",
    "DETERMINISTIC_SEED": "7",
    "RENDER_EXTERNAL_URL": "https://external.invalid",
}


@dataclass(frozen=True, slots=True)
class _OrganizerCredentialRecord:
    """Validated organizer credentials used by release smoke requests."""

    username: str
    pin: str
    totp: str


@dataclass(frozen=True, slots=True)
class _DemoSessionRecord:
    """Typed helper data needed by release smoke requests."""

    participant_passes: tuple[ParticipantPass, ...]
    organizer: _OrganizerCredentialRecord


def _parse_session(payload: dict[str, object]) -> _DemoSessionRecord:
    """Validate helper data while retaining the organizer username for login."""
    parsed = _parse_release_session(payload)
    raw_organizer = payload.get("organizer")
    username = raw_organizer.get("username") if isinstance(raw_organizer, dict) else None
    return _DemoSessionRecord(
        participant_passes=parsed.participant_passes,
        organizer=_OrganizerCredentialRecord(
            username=username if isinstance(username, str) else "",
            pin=parsed.organizer.pin,
            totp=parsed.organizer.totp,
        ),
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Reject redirects for loopback-only release requests."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        """Refuse a redirect before a request can leave its bound origin."""
        raise ReleaseBuildError("Release smoke requests must not follow HTTP redirects.")


def _loopback_origin(url: str) -> str:
    """Validate one URL and return its bound IPv4 loopback origin."""
    parsed = urllib.parse.urlsplit(url)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ReleaseBuildError("Release smoke URL has an invalid port.") from exc
    if parsed.scheme != "http" or parsed.hostname != LOOPBACK_HOST or port is None:
        raise ReleaseBuildError("Release smoke requests need a bound IPv4 loopback origin.")
    return f"http://{LOOPBACK_HOST}:{port}"


def _loopback_opener() -> urllib.request.OpenerDirector:
    """Build an opener that bypasses proxies and rejects redirects."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _open_loopback(
    request: str | urllib.request.Request,
    *,
    origin: str | None = None,
) -> HTTPResponse:
    """Open one bounded loopback request without proxy or redirect handling."""
    url = request.full_url if isinstance(request, urllib.request.Request) else request
    request_origin = _loopback_origin(url)
    if origin is not None and request_origin != _loopback_origin(origin):
        raise ReleaseBuildError("Release smoke requests must stay on the bound loopback origin.")
    return cast(HTTPResponse, _loopback_opener().open(request, timeout=_REQUEST_TIMEOUT_SECONDS))


def _json_object(base_url: str, path: str) -> dict[str, object]:
    """Read and validate a JSON object from one demo route."""
    with _open_loopback(base_url + path, origin=base_url) as response:
        value = json.loads(response.read().decode("utf-8"))
    if not isinstance(value, dict):
        raise ReleaseBuildError(f"Demo route {path} did not return a JSON object.")
    return value


def _json_array(base_url: str, path: str) -> list[object]:
    """Read and validate a JSON array from one demo route."""
    with _open_loopback(base_url + path, origin=base_url) as response:
        value = json.loads(response.read().decode("utf-8"))
    if not isinstance(value, list):
        raise ReleaseBuildError(f"Demo route {path} did not return a JSON array.")
    return value


def _wait_for_json(base_url: str, path: str, process: PolledProcess) -> HealthResponse:
    """Wait for the health route to return valid JSON before the deadline."""
    deadline = time.monotonic() + _SERVER_READY_TIMEOUT_SECONDS
    while process.poll() is None and time.monotonic() < deadline:
        try:
            return HealthResponse(_nonempty(_json_object(base_url, path).get("status"), "status"))
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError:
            time.sleep(_RETRY_INTERVAL_SECONDS)
    raise ReleaseBuildError("Demo launcher did not become healthy before the release timeout.")


def _post_form(base_url: str, path: str, values: dict[str, str]) -> None:
    """Post one form through the loopback-only request opener."""
    post_form(base_url, path, values, lambda request: _open_loopback(request, origin=base_url))


def _smoke_requests(base_url: str, process: PolledProcess) -> None:
    """Verify public, participant, demo and organizer routes in one artifact."""
    if _wait_for_json(base_url, "/health", process).status != "ok":
        raise ReleaseBuildError("Release artifact failed the health check.")
    for path in ("/", DEMO_PATH_PREFIX):
        with _open_loopback(base_url + path, origin=base_url) as response:
            if response.status != HTTPStatus.OK:
                raise ReleaseBuildError(f"Artifact smoke route {path} failed HTTP status.")
    scenarios = _json_array(base_url, DEMO_SCENARIOS_API_PATH)
    if [item.get("id") for item in scenarios if isinstance(item, dict)] != list(
        CLIENT_SCENARIO_IDS
    ):
        raise ReleaseBuildError("Release artifact did not use the compact client catalog.")
    session = _parse_session(_json_object(base_url, DEMO_SESSION_API_PATH))
    participant = session.participant_passes[0]
    _post_form(base_url, "/api/reveal", {"giver_id": participant.giver_id, "pin": participant.pin})
    with _open_loopback(base_url + DEMO_PATH_PREFIX, origin=base_url) as page:
        href = _link_href(page.read().decode("utf-8"), "Organizer portal")
    if href is None:
        raise ReleaseBuildError("Organizer portal link is unavailable in the release artifact.")
    _post_form(
        base_url,
        href + "/api",
        {
            "username": session.organizer.username,
            "admin_pin": session.organizer.pin,
            "totp_code": session.organizer.totp,
        },
    )


def _stop_process(process: subprocess.Popen[str], reader: threading.Thread | None) -> None:
    """Stop the launcher process and release its output reader."""
    taskkill = shutil.which("taskkill") if os.name == "nt" else None
    killed = False
    if taskkill is not None:
        try:
            result = subprocess.run(  # noqa: S603
                [taskkill, "/PID", str(process.pid), "/T", "/F"],
                check=False,
                capture_output=True,
                timeout=_TASKKILL_TIMEOUT_SECONDS,
            )
            killed = result.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            pass
    try:
        if not killed:
            process.terminate()
        process.wait(timeout=_PROCESS_WAIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=_PROCESS_KILL_WAIT_TIMEOUT_SECONDS)
        except (subprocess.TimeoutExpired, OSError):
            pass
    except OSError:
        pass
    finally:
        if process.stdout is not None:
            with contextlib.suppress(OSError):
                process.stdout.close()
        if reader is not None:
            reader.join(timeout=_THREAD_JOIN_TIMEOUT_SECONDS)


def smoke_artifact(command: Sequence[str], *, cwd: Path) -> None:
    """Launch one release artifact and run bounded HTTP smoke checks."""
    process = subprocess.Popen(  # noqa: S603
        [*command, "--no-browser"],
        cwd=cwd,
        env=isolated_environment(os.environ, _OS_RUNTIME_ENV_NAMES, _POISON_ENV),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    reader: LaunchReader | None = None
    try:
        if process.stdout is None:
            raise ReleaseBuildError("Release process did not expose startup output.")
        reader = start_launch_reader(process.stdout, DEMO_LAUNCH_PREFIX)
        base_url = wait_for_launch_url(
            reader,
            process,
            start_timeout=_PROCESS_START_TIMEOUT_SECONDS,
            queue_poll=_QUEUE_POLL_SECONDS,
            join_timeout=_THREAD_JOIN_TIMEOUT_SECONDS,
            normalize_origin=_loopback_origin,
        )
        _smoke_requests(base_url, process)
    except urllib.error.URLError as exc:
        raise ReleaseBuildError(
            f"Release artifact HTTP smoke failed ({type(exc).__name__})."
        ) from exc
    finally:
        _stop_process(process, reader[0] if reader is not None else None)
