"""Tests for authenticated organizer SSE streaming and non-sliding background sync reads."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, MutableMapping
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx
import pyotp
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from backend.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
    ADMIN_SUBROUTE_EVENTS,
    API_PREFIX,
    EMAIL_CONSUMER_AUTH_HEADER,
    HEADER_CACHE_CONTROL,
    HEADER_ORGANIZER_SYNC,
    HEADER_X_ACCEL_BUFFERING,
    MAX_ACTIVE_ADMIN_SESSIONS,
    MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION,
    MAX_PENDING_ADMIN_FORMS,
    ORGANIZER_SYNC_BACKGROUND_VALUE,
    SSE_ACCEL_BUFFERING_VALUE,
    SSE_CACHE_CONTROL_VALUE,
    AppEnv,
    DispatchAnswer,
    EmailCampaignKind,
    OrganizerTabKey,
)
from backend.database import ManifestStorageError
from backend.database.repository import RelationalManifestRepository
from backend.main import create_app
from backend.models.domain import DrawManifest
from backend.security.mfa import AdminAuthenticator
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryCommittedStore, InMemoryDatabasePlugin
from backend.tests.test_admin_routes import (
    TEST_ADMIN_PIN,
    TEST_MFA_SECRET,
    TEST_SECRET_PATH,
    _build_admin_env,
    _database,
)
from backend.tests.test_public_routes import _email_token

ORIGIN = "https://testserver"
ADMIN_API = TEST_SECRET_PATH + API_PREFIX
EVENTS_PATH = ADMIN_API + ADMIN_SUBROUTE_EVENTS
API_HEADERS = {"Origin": ORIGIN, "X-Requested-With": "XMLHttpRequest"}


@dataclass(frozen=True)
class SseFrame:
    """Parsed Server-Sent Events frame emitted by the organizer events endpoint."""

    event: str
    data: dict[str, Any]


class LiveAsgiSseStream:
    """Real-time ASGI consumer for testing long-lived SSE endpoints without buffering."""

    def __init__(self, status_code: int, headers: dict[str, str]) -> None:
        self.status_code = status_code
        self.headers = headers
        self._frames: asyncio.Queue[SseFrame | None] = asyncio.Queue()
        self._raw_chunks: list[bytes] = []
        self._buffer = ""

    def feed(self, chunk: bytes, *, more_body: bool) -> None:
        """Parse incoming SSE wire bytes into discrete event frames."""
        if chunk:
            self._raw_chunks.append(chunk)
            self._buffer += chunk.decode("utf-8")
            while "\n\n" in self._buffer:
                block, self._buffer = self._buffer.split("\n\n", 1)
                event_name = "message"
                data_lines: list[str] = []
                for line in block.splitlines():
                    if line.startswith("event:"):
                        event_name = line.removeprefix("event:").strip()
                    elif line.startswith("data:"):
                        data_lines.append(line.removeprefix("data:").strip())
                if data_lines:
                    payload = json.loads("\n".join(data_lines))
                    self._frames.put_nowait(SseFrame(event=event_name, data=payload))
        if not more_body:
            self._frames.put_nowait(None)

    @property
    def body_text(self) -> str:
        """Return accumulated raw response text for non-SSE error responses."""
        return b"".join(self._raw_chunks).decode("utf-8")

    async def next_frame(self, *, wait_seconds: float = 2.0) -> SseFrame | None:
        """Await the next SSE frame or None when the server closes the stream."""
        return await asyncio.wait_for(self._frames.get(), timeout=wait_seconds)


@contextlib.asynccontextmanager
async def open_sse_stream(
    app: FastAPI,
    path: str,
    *,
    cookie_token: str | None = None,
) -> AsyncIterator[LiveAsgiSseStream]:
    """Drive one ASGI GET request incrementally and send http.disconnect on exit."""
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
    if cookie_token is not None:
        raw_headers.append((b"cookie", f"{ADMIN_SESSION_COOKIE_NAME}={cookie_token}".encode()))
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 51000),
        "server": ("testserver", 443),
        "root_path": "",
    }
    request_sent = False
    disconnect = asyncio.Event()
    started = asyncio.Event()
    stream_holder: list[LiveAsgiSseStream] = []

    async def receive() -> dict[str, Any]:
        """Send the initial ASGI request and then wait for test disconnect."""
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        """Collect response headers and parse streaming SSE body frames."""
        if message["type"] == "http.response.start":
            decoded_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in message.get("headers", [])
            }
            stream_holder.append(LiveAsgiSseStream(int(message["status"]), decoded_headers))
            started.set()
        elif message["type"] == "http.response.body" and stream_holder:
            stream_holder[0].feed(
                message.get("body", b""),
                more_body=bool(message.get("more_body", False)),
            )

    task = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        yield stream_holder[0]
    finally:
        disconnect.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(task, timeout=1.0)
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def _login_cookie(client: httpx.AsyncClient, *, timestamp: int | None = None) -> str:
    """Authenticate as organizer and return the signed session cookie value."""
    totp = pyotp.TOTP(TEST_MFA_SECRET)
    code = totp.at(timestamp) if timestamp is not None else totp.now()
    resp = await client.post(
        ADMIN_API,
        data={"admin_pin": TEST_ADMIN_PIN, "totp_code": code},
    )
    assert resp.status_code == HTTPStatus.OK
    token = client.cookies.get(ADMIN_SESSION_COOKIE_NAME)
    assert token is not None
    return token


async def test_sse_requires_auth_and_returns_503_on_storage_outage() -> None:
    """Unauthenticated /events returns 401 and storage failures return 503 without leaks."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        admin_secret_path=TEST_SECRET_PATH,
        admin_pin=SecretStr(TEST_ADMIN_PIN),
        admin_mfa_secret=SecretStr(TEST_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr("m" * 48),
    )

    class _FailingStore(InMemoryCommittedStore):
        async def read_active_draw(self) -> DrawManifest | None:
            raise ManifestStorageError("postgres://secret_user:Leak99@pg.internal:5432")

    fixed_ts = 1_765_600_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    database = InMemoryDatabasePlugin(manifests=RelationalManifestRepository(_FailingStore()))
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
        headers=API_HEADERS,
    ) as client:
        unauth = await client.get(EVENTS_PATH)
        assert unauth.status_code == HTTPStatus.UNAUTHORIZED

        await _login_cookie(client, timestamp=int(fixed_ts))
        outage = await client.get(EVENTS_PATH)
        assert outage.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "revisions" not in outage.json()
        assert "Leak99" not in outage.text
        assert "secret_user" not in outage.text


async def test_sse_streams_snapshot_heartbeats_and_autonomous_updates_with_zero_pii(
    tmp_path: Path,
) -> None:
    """Public, consumer, and organizer writes push SSE updates automatically with zero PII."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    database = _database(repo)
    app = create_app(
        settings=settings,
        database=database,
        pbkdf2_iterations=1_000,
        sse_heartbeat_seconds=0.08,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
        headers=API_HEADERS,
    ) as client:
        cookie = await _login_cookie(client)
        async with open_sse_stream(app, EVENTS_PATH, cookie_token=cookie) as stream:
            assert stream.status_code == HTTPStatus.OK
            assert stream.headers["content-type"].startswith("text/event-stream")
            assert stream.headers[HEADER_CACHE_CONTROL.lower()] == SSE_CACHE_CONTROL_VALUE
            assert stream.headers[HEADER_X_ACCEL_BUFFERING.lower()] == SSE_ACCEL_BUFFERING_VALUE

            snapshot = await stream.next_frame()
            assert snapshot is not None
            assert snapshot.event == "snapshot"
            assert set(snapshot.data["revisions"]) == {tab.value for tab in OrganizerTabKey}
            assert snapshot.data["session_seconds"] > 0
            # Zero PII in SSE frames.
            serialized = json.dumps(snapshot.data)
            for entry in bundle.manifest.entries:
                assert entry.giver_name not in serialized
                assert entry.giver_email not in serialized

            # Wire keepalive heartbeat arrives automatically without DB mutations.
            heartbeat = await stream.next_frame(wait_seconds=1.0)
            assert heartbeat is not None
            assert heartbeat.event == "heartbeat"
            assert heartbeat.data["session_seconds"] > 0

            async def _next_update() -> SseFrame:
                while True:
                    frame = await stream.next_frame(wait_seconds=2.0)
                    assert frame is not None
                    if frame.event == "update":
                        return frame

            # 1. Participant reveal via POST /api/reveal triggers immediate update.
            pin = bundle.pins_by_giver_id["p_001"]
            reveal_resp = await client.post(
                "/api/reveal",
                data={"giver_id": "p_001", "pin": pin},
            )
            assert reveal_resp.status_code == HTTPStatus.OK
            reveal_update = await _next_update()
            assert set(reveal_update.data["revisions"]) == {
                OrganizerTabKey.OVERVIEW.value,
                OrganizerTabKey.ACTIVITY.value,
                OrganizerTabKey.ACTIONS.value,
                OrganizerTabKey.PAIRING_EDITOR.value,
            }
            for entry in bundle.manifest.entries:
                assert entry.giver_name not in json.dumps(reveal_update.data)
                assert entry.giver_email not in json.dumps(reveal_update.data)

            # 2. Dispatch confirmation via POST /api/dispatch-confirm triggers update.
            dispatch_token = _email_token(settings, bundle.manifest, DispatchAnswer.YES)
            dispatch_resp = await client.post(
                "/api/dispatch-confirm",
                data={"dispatch_token": dispatch_token, "confirm": "1"},
            )
            assert dispatch_resp.status_code == HTTPStatus.OK
            dispatch_update = await _next_update()
            assert OrganizerTabKey.OVERVIEW.value in dispatch_update.data["revisions"]
            assert OrganizerTabKey.ACTIVITY.value in dispatch_update.data["revisions"]

            # Organizer check-in POST also triggers the same live notification path.
            actions_page = await client.get(ADMIN_API + "/actions")
            check_in_id = actions_page.json()["submissions"][ADMIN_SUBROUTE_CHECK_IN_STATUS]
            manual_resp = await client.post(
                ADMIN_API + ADMIN_SUBROUTE_CHECK_IN_STATUS,
                data={
                    "draw_id": bundle.manifest.draw_id,
                    "giver_id": "p_002",
                    "purpose": "receipt",
                    "status_value": "yes",
                    "return_to": "activity",
                    "submission_id": check_in_id,
                },
            )
            assert manual_resp.status_code == HTTPStatus.OK
            manual_update = await _next_update()
            assert OrganizerTabKey.OVERVIEW.value in manual_update.data["revisions"]
            assert OrganizerTabKey.ACTIVITY.value in manual_update.data["revisions"]

            # 3. Enqueue campaign + external consumer claim/finish pushes update autonomously.
            current_manifest = await repo.fetch_manifest()
            assert current_manifest is not None
            await database.recovery_queue.enqueue_campaign(
                current_manifest,
                giver_ids=["p_002"],
                kind=EmailCampaignKind.INVITES,
            )
            queue_update = await _next_update()
            assert set(queue_update.data["revisions"]) == {
                OrganizerTabKey.OVERVIEW.value,
                OrganizerTabKey.EMAIL.value,
            }

            claim_resp = await client.post(
                "/api/email-consumer/claim",
                headers={EMAIL_CONSUMER_AUTH_HEADER: "test-webhook-secret"},
            )
            assert claim_resp.status_code == HTTPStatus.OK
            jobs = claim_resp.json()["jobs"]
            assert len(jobs) == 1
            claim_update = await _next_update()
            assert set(claim_update.data["revisions"]) == {
                OrganizerTabKey.OVERVIEW.value,
                OrganizerTabKey.EMAIL.value,
            }
            finish_resp = await client.post(
                "/api/email-consumer/finish",
                headers={EMAIL_CONSUMER_AUTH_HEADER: "test-webhook-secret"},
                json={"settlement_receipt": jobs[0]["settlement_receipt"], "sent": True},
            )
            assert finish_resp.status_code == HTTPStatus.OK
            finish_update = await _next_update()
            assert set(finish_update.data["revisions"]) == {
                OrganizerTabKey.OVERVIEW.value,
                OrganizerTabKey.EMAIL.value,
            }

            # 4. Opening registration + public POST /api/register pushes overview + setup update.
            setup_get = await client.get(ADMIN_API + "/setup")
            toggle_id = setup_get.json()["submissions"]["/toggle-registration"]
            toggle_resp = await client.post(
                ADMIN_API + "/toggle-registration",
                data={
                    "action": "open",
                    "force_reopen": "true",
                    "submission_id": toggle_id,
                },
            )
            assert toggle_resp.status_code == HTTPStatus.OK
            toggle_update = await _next_update()
            assert set(toggle_update.data["revisions"]) == {
                OrganizerTabKey.OVERVIEW.value,
                OrganizerTabKey.SETUP.value,
            }

            reg_resp = await client.post(
                "/api/register",
                data={
                    "name": "johndoe",
                    "email": "johndoe@example.invalid",
                    "address": "opaque address fixture",
                    "phone": "+10000000000",
                    "interests": "",
                    "please_avoid": "",
                },
            )
            assert reg_resp.status_code == HTTPStatus.OK
            reg_update = await _next_update()
            assert set(reg_update.data["revisions"]) == {
                OrganizerTabKey.OVERVIEW.value,
                OrganizerTabKey.SETUP.value,
            }

    await repo.close()


async def test_sse_closes_when_session_is_evicted_from_bounded_store(
    tmp_path: Path,
) -> None:
    """An evicted organizer session cannot keep consuming SSE updates or heartbeats."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
        sse_heartbeat_seconds=0.05,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
        headers=API_HEADERS,
    ) as client:
        cookie = await _login_cookie(client)
        async with open_sse_stream(app, EVENTS_PATH, cookie_token=cookie) as stream:
            snapshot = await stream.next_frame()
            assert snapshot is not None
            assert snapshot.event == "snapshot"
            for _ in range(MAX_ACTIVE_ADMIN_SESSIONS):
                auth.sessions.create_session_token()
            expired = await stream.next_frame(wait_seconds=1.5)
            assert expired is not None
            assert expired.event == "session-expired"
            assert await stream.next_frame(wait_seconds=1.5) is None

    await repo.close()


async def test_sse_revalidates_session_after_slow_initial_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Logout during initial digest work prevents a stale authenticated snapshot."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    database = _database(repo)
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    original_read = database.read_organizer_state_fingerprint

    async def _slow_initial_read() -> Any:
        if not read_started.is_set():
            read_started.set()
            await release_read.wait()
        return await original_read()

    monkeypatch.setattr(database, "read_organizer_state_fingerprint", _slow_initial_read)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
        headers=API_HEADERS,
    ) as client:
        cookie = await _login_cookie(client)
        stream_context = open_sse_stream(app, EVENTS_PATH, cookie_token=cookie)
        enter_task = asyncio.create_task(stream_context.__aenter__())
        await asyncio.wait_for(read_started.wait(), timeout=2.0)
        auth.sessions.end_session(cookie)
        release_read.set()
        try:
            stream = await asyncio.wait_for(enter_task, timeout=2.0)
            assert stream.status_code == HTTPStatus.UNAUTHORIZED
        finally:
            await stream_context.__aexit__(None, None, None)

    await repo.close()


async def test_background_sync_preserves_idle_deadline_notices_and_form_ids(
    tmp_path: Path,
) -> None:
    """X-Organizer-Sync: background neither slides idle_until nor pops notices or form IDs."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    mono_now = 10_000.0
    wall_now = 1_765_600_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: wall_now)
    auth.sessions._clock = lambda: mono_now
    database = _database(repo)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
        headers=API_HEADERS,
    ) as client:
        cookie = await _login_cookie(client, timestamp=int(wall_now))
        session = auth.sessions.active_session(cookie, touch=False)
        assert session is not None
        initial_idle = session.idle_until

        # Foreground GET issues valid submission IDs.
        fg_setup = await client.get(ADMIN_API + "/setup")
        assert fg_setup.status_code == HTTPStatus.OK
        toggle_form_id = fg_setup.json()["submissions"]["/toggle-registration"]

        # Queue a one-shot notice on the dashboard path.
        session.notices[TEST_SECRET_PATH] = "Saved notice for foreground view."

        # Advance monotonic clock by 300s; perform 20 background reads across tabs.
        mono_now = 10_300.0
        bg_headers = {HEADER_ORGANIZER_SYNC: ORGANIZER_SYNC_BACKGROUND_VALUE}
        for _ in range(10):
            bg_dash = await client.get(ADMIN_API, headers=bg_headers)
            assert bg_dash.status_code == HTTPStatus.OK
            assert bg_dash.json()["message"] is None
            assert bg_dash.json()["submissions"] == {}
            bg_board = await client.get(ADMIN_API + "/pairings", headers=bg_headers)
            assert bg_board.status_code == HTTPStatus.OK
            bg_editor = await client.get(ADMIN_API + "/pairing-editor", headers=bg_headers)
            assert bg_editor.status_code == HTTPStatus.OK

        # Idle deadline was NOT extended despite 30 background requests!
        assert session.idle_until == initial_idle
        # Notice is still intact for the next foreground GET!
        fg_dash = await client.get(ADMIN_API)
        assert fg_dash.json()["message"] == "Saved notice for foreground view."
        # Foreground GET DID extend idle_until!
        assert session.idle_until > initial_idle
        # Earlier foreground submission_id survived far more than the form-ID pool limit.
        assert MAX_PENDING_ADMIN_FORMS == 64
        toggle_resp = await client.post(
            ADMIN_API + "/toggle-registration",
            data={
                "action": "open",
                "force_reopen": "true",
                "submission_id": toggle_form_id,
            },
        )
        assert toggle_resp.status_code == HTTPStatus.OK

    await repo.close()


async def test_sse_enforces_connection_cap_and_emits_session_expired_on_logout_or_timeout(
    tmp_path: Path,
) -> None:
    """SSE enforces per-session stream limits, frees slots on close, and closes on expiry/logout."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    wall_now = 1_765_600_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: wall_now)
    # Short 0.15s idle window on a zweiten session test via real monotonic clock.
    database = _database(repo)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
        headers=API_HEADERS,
    ) as client:
        cookie = await _login_cookie(client, timestamp=int(wall_now))
        session = auth.sessions.active_session(cookie, touch=False)
        assert session is not None
        initial_idle = session.idle_until
        open_contexts = [
            open_sse_stream(app, EVENTS_PATH, cookie_token=cookie)
            for _ in range(MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION)
        ]
        streams = [await cm.__aenter__() for cm in open_contexts]
        try:
            for s in streams:
                assert s.status_code == HTTPStatus.OK
                snap = await s.next_frame()
                assert snap is not None
                assert snap.event == "snapshot"
            assert session.idle_until == initial_idle

            # 5th concurrent SSE stream for same session returns 429 Too Many Requests.
            fifth = await client.get(EVENTS_PATH)
            assert fifth.status_code == HTTPStatus.TOO_MANY_REQUESTS
            assert session.idle_until == initial_idle

            # Closing one stream frees its slot immediately.
            await open_contexts.pop().__aexit__(None, None, None)
            streams.pop()

            async with open_sse_stream(app, EVENTS_PATH, cookie_token=cookie) as replacement:
                assert replacement.status_code == HTTPStatus.OK
                assert (await replacement.next_frame()) is not None

                # Logging out emits event: session-expired and closes open streams cleanly.
                logout_resp = await client.post(ADMIN_API + "/logout")
                assert logout_resp.status_code == HTTPStatus.OK
                expired_frame = await replacement.next_frame(wait_seconds=1.5)
                assert expired_frame is not None
                assert expired_frame.event == "session-expired"
                eof = await replacement.next_frame(wait_seconds=1.5)
                assert eof is None
        finally:
            for cm in reversed(open_contexts):
                await cm.__aexit__(None, None, None)

        # Idle-expiry deadline closes SSE autonomously with event: session-expired (zero polling).
        auth.sessions._idle_seconds = 1
        short_cookie = await _login_cookie(client, timestamp=int(wall_now) + 30)
        session = auth.sessions.active_session(short_cookie, touch=False)
        assert session is not None
        session.idle_until = auth.sessions._clock() + 0.12
        async with open_sse_stream(app, EVENTS_PATH, cookie_token=short_cookie) as expiring:
            assert expiring.status_code == HTTPStatus.OK
            snap = await expiring.next_frame()
            assert snap is not None
            assert snap.event == "snapshot"
            expired = await expiring.next_frame(wait_seconds=1.5)
            assert expired is not None
            assert expired.event == "session-expired"
            assert await expiring.next_frame(wait_seconds=1.5) is None

    await repo.close()
