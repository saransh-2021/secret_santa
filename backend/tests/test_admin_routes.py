"""TDD tests for stealth admin portal (PIN + TOTP MFA, anti-replay, ZK dashboard, .xlsx export)."""

from __future__ import annotations

import json
import re
import secrets
import zipfile
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import openpyxl
import pyotp
import pytest
from pydantic import SecretStr

from backend.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SESSION_MAX_AGE_SECONDS,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_REGISTER,
    AppEnv,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryKind,
    ResetScope,
)
from backend.main import create_app
from backend.models.domain import ParticipantInput
from backend.repositories.exceptions import ManifestStorageError
from backend.repositories.gist_store import GitHubGistRepository
from backend.repositories.recovery_queue import RecoveryQueue
from backend.security.mfa import AdminAuthenticator, AdminSessionManager
from backend.services.excel_io import read_unrevealed_excel
from backend.services.mailer import PreparedEmail, dispatch_messages_via_google_script
from backend.services.matcher import DrawGenerationBundle, generate_verified_draw
from backend.settings import AppSettings
from backend.tests.conftest import MockGistBackend
from legacy.routes.templating import format_activity_utc

TEST_MFA_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
TEST_ADMIN_PIN = "SantaAdmin#2026"
TEST_SECRET_PATH = "/reveal_yourself/admin/superuser"


def _participants() -> list[ParticipantInput]:
    return [
        ParticipantInput(
            giver_id="p_001",
            name="johndoe",
            email="johndoe@example.com",
            address="101 Secret Recipient Lane",
            phone="9876543210",
            interests="Chess",
            please_avoid="",
        ),
        ParticipantInput(
            giver_id="p_002",
            name="janedoe",
            email="janedoe@example.com",
            address="202 Confidential Blvd",
            phone="9876543211",
            interests="Music",
            please_avoid="Nuts",
        ),
        ParticipantInput(
            giver_id="p_003",
            name="alexroe",
            email="alexroe@example.com",
            address="303 Private Court",
            phone="9876543212",
            interests="",
            please_avoid="",
        ),
    ]


async def _build_admin_env(
    _tmp_path: Path,
) -> tuple[AppSettings, GitHubGistRepository, DrawGenerationBundle]:
    sim = MockGistBackend()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=sim.gist_id,
        admin_secret_path=TEST_SECRET_PATH,
        admin_pin=SecretStr(TEST_ADMIN_PIN),
        admin_mfa_secret=SecretStr(TEST_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr("m" * 48),
        deterministic_seed=777,
    )
    bundle = generate_verified_draw(_participants(), settings, pbkdf2_iterations=1_000)
    repo = sim.make_repo(master_key="m" * 48)
    await repo.initialize_manifest(bundle.manifest)
    return settings, repo, bundle


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-15T14:12:57.300658+00:00", "Tue, 15 Dec, 2026 at 14:12"),
        ("2026-12-15T19:42:57.987654+05:30", "Tue, 15 Dec, 2026 at 14:12"),
        ("2026-12-15T14:12:57Z", "Tue, 15 Dec, 2026 at 14:12"),
        ("2026-12-15T14:12:57", "2026-12-15T14:12:57"),
        ("invalid timestamp", "invalid timestamp"),
        (None, "—"),
    ],
)
def test_format_activity_utc(value: str | None, expected: str) -> None:
    assert format_activity_utc(value) == expected


async def test_active_draw_keeps_its_event_details_after_settings_change(tmp_path: Path) -> None:
    settings, repo, bundle = await _build_admin_env(tmp_path)
    draw = bundle.manifest
    changed = settings.model_copy(
        update={
            "event_title": "Next season",
            "budget_label": "New budget",
            "dispatch_date_label": "Mar 1st",
            "reveal_date_label": "Mar 10th",
        }
    )
    auth = AdminAuthenticator(settings=changed)
    app = create_app(
        settings=changed, repository=repo, admin_authenticator=auth, pbkdf2_iterations=1_000
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        index = await client.get("/")
        reveal = await client.post(
            "/reveal", data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]}
        )
        for page in (index, reveal):
            assert page.status_code == HTTPStatus.OK
            for value in (
                draw.event_title,
                draw.budget_label,
                draw.dispatch_date_label,
                draw.reveal_date_label,
            ):
                assert value in page.text
            assert changed.event_title not in page.text
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        actions = await client.get(f"{TEST_SECRET_PATH}/actions")
        assert draw.event_title in actions.text
        assert draw.reveal_date_label in actions.text
        archive = await client.post(
            f"{TEST_SECRET_PATH}/email-action",
            data={"email_kind": EmailCampaignKind.DISPATCH_REQUEST, "delivery_mode": "zip"},
        )
        with zipfile.ZipFile(BytesIO(archive.content)) as files:
            email = BytesParser(policy=policy.default).parsebytes(files.read(files.namelist()[0]))
        assert draw.event_title in str(email["Subject"])
        body = email.get_body(preferencelist=("plain",))
        assert body is not None
        assert draw.dispatch_date_label in str(body.get_content())
        assert draw.reveal_date_label in str(body.get_content())
        assert changed.event_title == "Next season"


async def test_dashboard_reports_outlook_backlog_and_worker(tmp_path: Path) -> None:
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.outlook_recovery_enabled = True
    settings.google_script_webhook_url = ""
    settings.database_url = SecretStr(f"sqlite:///{(tmp_path / 'queue.db').as_posix()}")
    queue = RecoveryQueue(settings)
    draw = bundle.manifest
    assert await queue.enqueue(draw, "p_001", RecoveryKind.PIN)
    assert await queue.enqueue(draw, "p_002", RecoveryKind.DISPATCH)
    assert await queue.enqueue(draw, "p_003", RecoveryKind.DISPATCH)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, repository=repo, admin_authenticator=auth)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        initial = await client.get(TEST_SECRET_PATH)
        assert "Email requests" in initial.text
        assert "No check-in yet" in initial.text
        await queue.check_in(draw)
        for job in await queue.pending(draw, retry_failed=False):
            if job.kind == RecoveryKind.DISPATCH:
                claim = await queue.claim(job, retry_failed=False)
                assert claim
                await queue.finish(claim, sent=job.giver_id == "p_002")
        response = await client.get(TEST_SECRET_PATH)
        assert "No check-in yet" not in response.text
        assert "Oldest pending" in response.text
        assert "Last worker check-in" in response.text
        assert "<td>PIN recovery</td><td>1</td><td>0</td><td>0</td><td>0</td>" in response.text
        assert "<td>Dispatch resend</td><td>0</td><td>0</td><td>1</td><td>1</td>" in response.text


async def test_admin_partial_campaign_and_manual_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.test_safe_recipient_override = ""
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings, repository=repo, admin_authenticator=auth, pbkdf2_iterations=1_000
    )
    recipients: list[list[str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        recipients.append([message["to"] for message in messages])
        failed = [1] if len(recipients) == 1 else []
        return httpx.Response(
            HTTPStatus.OK,
            json={"ok": True, "sent_count": len(messages) - len(failed), "failed_indexes": failed},
        )

    async def relay(messages: list[PreparedEmail], **kwargs: str) -> int:
        return await dispatch_messages_via_google_script(
            messages,
            webhook_url="https://script.google.com/macros/s/deployment_id/exec",
            webhook_secret=secrets.token_urlsafe(),
            transport=httpx.MockTransport(respond),
        )

    monkeypatch.setattr("legacy.routes.admin.dispatch_messages_via_google_script", relay)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        url = f"{TEST_SECRET_PATH}/email-action"
        kind = EmailCampaignKind.DISPATCH_REQUEST
        data = {
            "email_kind": kind.value,
            "delivery_mode": "webhook",
            "submission_id": await _submission_id(client, "email-action"),
        }
        partial = await client.post(url, data=data)
        assert partial.status_code == HTTPStatus.BAD_GATEWAY
        assert "Retry failed" in partial.text
        draw = await repo.refresh_if_clean()
        assert draw is not None
        assert draw.deliveries[kind].failed == ("p_002",)
        assert [bool(entry.dispatch_request) for entry in draw.entries] == [True, False, True]
        retry = {**data, "retry_at": draw.deliveries[kind].recorded_at, "draw_id": draw.draw_id}
        retry["submission_id"] = await _submission_id(client, "email-action")
        assert (await client.post(url, data=retry)).status_code == HTTPStatus.SEE_OTHER
        retry["submission_id"] = await _submission_id(client, "email-action")
        assert (await client.post(url, data=retry)).status_code == HTTPStatus.CONFLICT
        assert len(recipients) == 2
        assert recipients[-1] == [bundle.manifest.entries[1].giver_email]
        confirm = f"{TEST_SECRET_PATH}/confirm-fallback"
        manual = {"giver_id": "p_002", "draw_id": draw.draw_id, "confirmed": "yes"}
        manual["submission_id"] = await _submission_id(client, "confirm-fallback")
        assert (await client.post(confirm, data=manual)).status_code == HTTPStatus.SEE_OTHER
        updated = await repo.refresh_if_clean()
        assert updated is not None
        assert updated.entries[1].status == ParticipantStatus.FALLBACK_SENT
        assert updated.entries[0].status == ParticipantStatus.PENDING
        manual["submission_id"] = await _submission_id(client, "confirm-fallback")
        assert (await client.post(confirm, data=manual)).status_code == HTTPStatus.CONFLICT


async def test_dispatch_aside_opens_only_after_confirmed_admin_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings, repository=repo, admin_authenticator=auth, pbkdf2_iterations=1_000
    )
    relay = AsyncMock(side_effect=RuntimeError("delivery failed"))
    monkeypatch.setattr("legacy.routes.admin.dispatch_messages_via_google_script", relay)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:

        async def participant() -> str:
            response = await client.post(
                "/reveal", data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]}
            )
            assert response.status_code == HTTPStatus.OK
            assert 'id="unwrapGiftBtn"' in response.text
            return response.text

        before = await participant()
        assert 'id="dispatchStatusForm"' not in before
        assert 'name="dispatch_token"' not in before
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        url = f"{TEST_SECRET_PATH}/email-action"
        data = {"email_kind": EmailCampaignKind.DISPATCH_REQUEST, "delivery_mode": "webhook"}
        archive = await client.post(url, data={**data, "delivery_mode": "zip"})
        assert archive.status_code == HTTPStatus.OK
        assert 'id="dispatchStatusForm"' not in await participant()
        data["submission_id"] = await _submission_id(client, "email-action")
        assert (await client.post(url, data=data)).status_code == HTTPStatus.BAD_GATEWAY
        assert 'id="dispatchStatusForm"' not in await participant()
        relay.side_effect = None
        relay.return_value = len(bundle.manifest.entries)
        data["submission_id"] = await _submission_id(client, "email-action")
        assert (await client.post(url, data=data)).status_code == HTTPStatus.SEE_OTHER
        after = await participant()
        assert (
            after.index("<aside")
            < after.index('id="dispatchStatusForm"')
            < after.index("</aside>")
            < after.index('<main class="festive-card">')
            < after.index('id="unwrapGiftBtn"')
        )
        assert f"Dispatch by: <strong>{bundle.manifest.dispatch_date_label}</strong>" in after
        assert f"Target arrival: <strong>{bundle.manifest.reveal_date_label}</strong>" in after
        assert 'name="dispatch_token"' in after


async def test_dispatch_delivery_storage_failure_reports_sent_without_opening_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings, repository=repo, admin_authenticator=auth, pbkdf2_iterations=1_000
    )
    relay = AsyncMock(return_value=len(bundle.manifest.entries))
    monkeypatch.setattr("legacy.routes.admin.dispatch_messages_via_google_script", relay)
    failure = ManifestStorageError("internal storage details", retryable=False)
    monkeypatch.setattr(repo, "_write_raw_manifest", AsyncMock(side_effect=failure))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        result = await client.post(
            f"{TEST_SECRET_PATH}/email-action",
            data={
                "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
                "delivery_mode": "webhook",
                "submission_id": await _submission_id(client, "email-action"),
            },
        )
        assert result.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "Mail sent" in result.text
        assert "internal storage details" not in result.text
        relay.assert_awaited_once()
    current = await repo.fetch_manifest()
    assert current is not None
    assert all(entry.dispatch_request is None for entry in current.entries)


@pytest.mark.parametrize("from_email", [False, True])
async def test_dispatch_dashboard_and_undispatched_export(tmp_path: Path, from_email: bool) -> None:
    settings, repo, bundle = await _build_admin_env(tmp_path)
    await repo.record_reveal("p_001", "2026-12-15T14:12:57.300658+00:00")
    authenticator = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        repository=repo,
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        if from_email:
            client.cookies.set(
                ADMIN_SESSION_COOKIE_NAME, authenticator.sessions.create_session_token()
            )
            actions = await client.get(f"{TEST_SECRET_PATH}/actions")
            assert 'value="dispatch_request"' in actions.text
            archive = await client.post(
                f"{TEST_SECRET_PATH}/email-action",
                data={"email_kind": EmailCampaignKind.DISPATCH_REQUEST, "delivery_mode": "zip"},
            )
            assert archive.status_code == HTTPStatus.OK
            client.cookies.clear()
            with zipfile.ZipFile(BytesIO(archive.content)) as files:
                drafts = {name: files.read(name) for name in files.namelist()}
            assert len(drafts) == len(bundle.manifest.entries)
        for giver_id, dispatched in (("p_001", True), ("p_002", False)):
            if not from_email:
                await repo.record_dispatch_status(
                    giver_id,
                    dispatched=dispatched,
                    updated_at_iso="now",
                )
                continue
            draft = next(payload for name, payload in drafts.items() if giver_id in name)
            message = BytesParser(policy=policy.default).parsebytes(draft)
            body = message.get_body(preferencelist=("plain",))
            assert body is not None
            label = "Dispatched!: " if dispatched else "Not Yet: "
            lines = str(body.get_content()).splitlines()
            link = urlsplit(
                next(line.removeprefix(label) for line in lines if line.startswith(label))
            )
            assert link.path == ROUTE_DISPATCH_EMAIL
            assert not link.query
            assert (await client.get(link.path)).status_code == HTTPStatus.OK
            data = {"dispatch_token": link.fragment}
            assert (await client.post(link.path, data=data)).status_code == HTTPStatus.OK
            response = await client.post(link.path, data={**data, "confirm": "1"})
            assert response.status_code == HTTPStatus.OK
            assert "Thank you" in response.text
        export_url = f"{TEST_SECRET_PATH}/download-undispatched.xlsx"
        assert (await client.get(export_url)).status_code == 401
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, authenticator.sessions.create_session_token())
        dashboard = await client.get(TEST_SECRET_PATH)
        assert dashboard.status_code == 200
        assert "Dispatched (Yes)" in dashboard.text
        assert "Not Dispatched" in dashboard.text
        assert "UNANSWERED" in dashboard.text
        assert "Tue, 15 Dec, 2026 at 14:12" in dashboard.text
        assert "Tue, 15 Dec, 2026 at 14:12:57" not in dashboard.text
        assert "2026-12-15T14:12:57.300658+00:00" not in dashboard.text
        response = await client.get(export_url)
        assert response.status_code == 200
        workbook = openpyxl.load_workbook(BytesIO(response.content), read_only=True)
        try:
            worksheet = workbook.active
            assert worksheet is not None
            rows = list(worksheet.values)
        finally:
            workbook.close()
        assert [row[0] for row in rows[1:]] == ["p_002", "p_003"]
        assert [row[4] for row in rows[1:]] == ["NO", "UNANSWERED"]


async def test_stealth_admin_returns_404_on_all_unconfigured_paths(tmp_path: Path) -> None:
    """Requests to /admin, /login, or partial secret paths must return 404 Not Found."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        for wrong_path in (
            "/admin",
            "/login",
            "/superuser",
            "/reveal_yourself",
            "/reveal_yourself/admin",
            "/admin/download-unrevealed.xlsx",
        ):
            resp = await client.get(wrong_path)
            assert resp.status_code == 404


async def test_admin_pin_and_totp_mfa_auth_cookie_and_anti_replay(tmp_path: Path) -> None:
    """Require both constant-time PIN and TOTP MFA, enforce TOTP anti-replay, and sign cookies."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    fixed_ts = 1_765_440_000.0
    authenticator = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        repository=repo,
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )
    totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Unauthenticated GET renders login form without dashboard stats
        login_page = await client.get(TEST_SECRET_PATH)
        assert login_page.status_code == 200
        assert 'name="admin_pin"' in login_page.text
        assert 'name="totp_code"' in login_page.text
        assert "Download Unrevealed List" not in login_page.text

        # Wrong PIN + valid TOTP fails with 401
        bad_pin = await client.post(
            TEST_SECRET_PATH,
            data={"admin_pin": "WrongPin!", "totp_code": totp_code},
        )
        assert bad_pin.status_code == 401

        # Valid PIN + wrong TOTP fails with 401
        bad_totp = await client.post(
            TEST_SECRET_PATH,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": "000000"},
        )
        assert bad_totp.status_code == 401

        # Valid PIN + valid TOTP issues signed HttpOnly SameSite=strict cookie
        ok_login = await client.post(
            TEST_SECRET_PATH,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
            follow_redirects=False,
        )
        assert ok_login.status_code == 303
        set_cookie_hdr = ok_login.headers.get("set-cookie", "")
        assert ADMIN_SESSION_COOKIE_NAME in set_cookie_hdr
        assert "HttpOnly" in set_cookie_hdr
        assert "SameSite=strict" in set_cookie_hdr or "samesite=strict" in set_cookie_hdr.lower()
        assert f"Max-Age={ADMIN_SESSION_MAX_AGE_SECONDS}" in set_cookie_hdr

        # Anti-replay: reusing the exact same TOTP code in the same 30s window is blocked!
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as second_client:
            replay_attempt = await second_client.post(
                TEST_SECRET_PATH,
                data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
                follow_redirects=False,
            )
            assert replay_attempt.status_code == 401


def test_admin_session_manager_rejects_expired_tampered_or_restarted_tokens() -> None:
    """Verify TimestampSigner enforces integrity, max_age=3600, and server restart."""
    manager_boot_1 = AdminSessionManager(secret_key="k" * 48, max_age_seconds=3600)
    token = manager_boot_1.create_session_token()
    assert manager_boot_1.verify_session_token(token) is True
    assert manager_boot_1.verify_session_token(token + "tamper") is False
    assert manager_boot_1.verify_session_token("") is False

    # Simulated server restart / redeploy creates a new AdminSessionManager -> old token rejected
    manager_boot_2 = AdminSessionManager(secret_key="k" * 48, max_age_seconds=3600)
    assert manager_boot_2.verify_session_token(token) is False


async def _submission_id(client: httpx.AsyncClient, action: str) -> str:
    page = (
        "setup"
        if action in {"toggle-registration", "init-draw", "init-draw-from-registrations"}
        else "actions"
    )
    response = await client.get(f"{TEST_SECRET_PATH}/{page}")
    assert response.status_code == HTTPStatus.OK
    form = response.text.split(f'action="{TEST_SECRET_PATH}/{action}"', 1)[1].split("</form>", 1)[0]
    match = re.search(r'name="submission_id" value="([^"]+)"', form)
    assert match is not None
    return match.group(1)


async def test_failed_admin_actions_keep_the_originating_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings, repository=repo, admin_authenticator=auth, pbkdf2_iterations=1_000
    )
    relay = AsyncMock(side_effect=RuntimeError("delivery unavailable"))
    monkeypatch.setattr("legacy.routes.admin.dispatch_messages_via_google_script", relay)
    cases: list[tuple[str, str, dict[str, str], HTTPStatus]] = [
        ("setup", "init-draw", {}, HTTPStatus.BAD_REQUEST),
        ("setup", "init-draw-from-registrations", {}, HTTPStatus.BAD_REQUEST),
        ("setup", "toggle-registration", {"action": "unknown"}, HTTPStatus.BAD_REQUEST),
        (
            "actions",
            "reset-status",
            {"reset_scope": ResetScope.SINGLE, "giver_id": "unknown"},
            HTTPStatus.BAD_REQUEST,
        ),
        (
            "actions",
            "confirm-fallback",
            {"draw_id": bundle.manifest.draw_id, "giver_id": "p_001"},
            HTTPStatus.CONFLICT,
        ),
        (
            "actions",
            "email-action",
            {"email_kind": EmailCampaignKind.DISPATCH_REQUEST, "delivery_mode": "webhook"},
            HTTPStatus.BAD_GATEWAY,
        ),
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        for page, action, data, status in cases:
            identifier = await _submission_id(client, action)
            response = await client.post(
                f"{TEST_SECRET_PATH}/{action}", data={**data, "submission_id": identifier}
            )
            assert response.status_code == status, action
            assert f'<a href="{TEST_SECRET_PATH}/{page}" class="active">' in response.text, action
            assert 'role="alert"' in response.text
            assert f'action="{TEST_SECRET_PATH}/{action}"' in response.text
            assert 'name="submission_id"' in response.text
            assert identifier not in response.text
    relay.assert_awaited_once()
    assert await repo.refresh_if_clean() == bundle.manifest


async def test_campaign_redirect_and_repeated_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings, repository=repo, admin_authenticator=auth, pbkdf2_iterations=1_000
    )
    relay = AsyncMock(return_value=len(bundle.manifest.entries))
    monkeypatch.setattr("legacy.routes.admin.dispatch_messages_via_google_script", relay)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Accept": "text/html"},
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        url = f"{TEST_SECRET_PATH}/email-action"
        data = {
            "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
            "delivery_mode": "webhook",
            "submission_id": await _submission_id(client, "email-action"),
        }
        result = await client.post(url, data=data)
        assert result.status_code == HTTPStatus.SEE_OTHER
        assert result.headers["location"] == f"{TEST_SECRET_PATH}/actions"
        page = await client.get(result.headers["location"])
        assert "Dispatched 3" in page.text
        assert "Dispatched 3" not in (await client.get(result.headers["location"])).text
        assert (await client.post(url, data=data)).status_code == HTTPStatus.CONFLICT
        relay.assert_awaited_once()


async def test_reset_requires_explicit_scope_and_valid_target(tmp_path: Path) -> None:
    settings, repo, _ = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, repository=repo, admin_authenticator=auth)
    before = await repo.mark_fallback_sent(["p_002", "p_003"], "2026-12-13T11:00:00+00:00")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        invalid: list[dict[str, str]] = [
            {"reset_scope": ResetScope.SINGLE, "giver_id": "  "},
            {"reset_scope": ResetScope.SINGLE},
            {"reset_scope": ResetScope.SINGLE, "giver_id": "unknown"},
            {"reset_scope": ResetScope.SINGLE, "giver_id": "x" * 500},
            {"reset_scope": ResetScope.ALL, "giver_id": "p_002"},
            {"reset_scope": "unknown"},
            {},
        ]
        for data in invalid:
            data["submission_id"] = await _submission_id(client, "reset-status")
            response = await client.post(f"{TEST_SECRET_PATH}/reset-status", data=data)
            assert response.status_code == HTTPStatus.BAD_REQUEST
            assert await repo.refresh_if_clean() == before


async def test_public_registration_does_not_extend_admin_idle_timeout(tmp_path: Path) -> None:
    settings, repo, _ = await _build_admin_env(tmp_path)
    assert settings.admin_session_idle_seconds == 15 * 60
    settings.admin_session_idle_seconds = 60
    now = 1_765_460_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: now)
    app = create_app(settings=settings, repository=repo, admin_authenticator=auth)
    setup = f"{TEST_SECRET_PATH}/setup"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        login = await client.post(
            TEST_SECRET_PATH,
            data={
                "admin_pin": TEST_ADMIN_PIN,
                "totp_code": pyotp.TOTP(TEST_MFA_SECRET).at(int(now)),
            },
        )
        assert login.status_code == HTTPStatus.SEE_OTHER
        now += 45
        assert (await client.get(setup)).status_code == HTTPStatus.OK
        now += 45
        assert (await client.get(ROUTE_REGISTER)).status_code == HTTPStatus.OK
        now += 15
        expired = await client.get(setup, headers={"Accept": "text/html"})
        assert expired.status_code == HTTPStatus.SEE_OTHER
        assert urlsplit(expired.headers["location"]).path == TEST_SECRET_PATH
        login_page = await client.get(expired.headers["location"])
        assert "session has expired" in login_page.text
        assert 'name="admin_pin"' in login_page.text
        assert 'name="totp_code"' in login_page.text
        assert (await client.get(setup)).status_code == HTTPStatus.UNAUTHORIZED


async def test_expired_admin_browser_actions_return_to_login_without_repeating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, _ = await _build_admin_env(tmp_path)
    settings.pairing_swaps_enabled = True
    now = 1_765_460_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: now)
    app = create_app(settings=settings, repository=repo, admin_authenticator=auth)
    relay = AsyncMock()
    monkeypatch.setattr("legacy.routes.admin.dispatch_messages_via_google_script", relay)
    before = await repo.fetch_manifest()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Accept": "text/html"},
        follow_redirects=True,
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        send_id = await _submission_id(client, "email-action")
        toggle_id = await _submission_id(client, "toggle-registration")
        now += settings.admin_session_idle_seconds + 1
        cases: list[tuple[str, str, dict[str, str]]] = [
            ("POST", "email-action", {"delivery_mode": "webhook", "submission_id": send_id}),
            ("POST", "toggle-registration", {"action": "open", "submission_id": toggle_id}),
            ("POST", "init-draw", {}),
            ("POST", "init-draw-from-registrations", {}),
            ("POST", "reset-status", {"reset_scope": ResetScope.ALL}),
            ("POST", "confirm-fallback", {"draw_id": "test", "giver_id": "p_001"}),
            ("POST", "pairing-editor", {}),
            ("GET", "download-registrations.xlsx", {}),
            ("GET", "download-template.xlsx", {}),
            ("GET", "download-pairings.xlsx", {}),
            ("GET", "download-undispatched.xlsx", {}),
            ("GET", "download-unrevealed.xlsx", {}),
        ]
        for method, path, data in cases:
            response = await client.request(method, f"{TEST_SECRET_PATH}/{path}", data=data)
            assert response.status_code == HTTPStatus.OK, path
            assert response.history[0].status_code == HTTPStatus.SEE_OTHER
            assert response.request.method == "GET"
            assert response.url.path == TEST_SECRET_PATH
            assert "session has expired" in response.text
            assert 'name="admin_pin"' in response.text
            assert 'name="totp_code"' in response.text
        api = await client.post(
            f"{TEST_SECRET_PATH}/reset-status", headers={"accept": "application/json"}
        )
        assert api.status_code == HTTPStatus.UNAUTHORIZED
        assert api.json() == {"detail": "Unauthorized"}
    relay.assert_not_awaited()
    assert await repo.refresh_if_clean() == before
    assert not await repo.is_registration_open()


def test_admin_activity_does_not_extend_absolute_lifetime() -> None:
    now = 0.0
    manager = AdminSessionManager(secret_key="k" * 48, clock=lambda: now)
    token = manager.create_session_token()
    for minute in (10, 20, 30, 40, 50, 59):
        now = minute * 60
        assert manager.verify_session_token(token)
    now = ADMIN_SESSION_MAX_AGE_SECONDS
    assert not manager.verify_session_token(token)


async def test_admin_session_persists_on_reload_but_invalidates_on_server_restart(
    tmp_path: Path,
) -> None:
    """Reloading the admin page keeps session active, but restarting the app asks for PIN again."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    fixed_ts = 1_765_460_000.0
    auth_boot_1 = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app1 = create_app(
        settings=settings,
        repository=repo,
        admin_authenticator=auth_boot_1,
        pbkdf2_iterations=1_000,
    )
    totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app1),
        base_url="http://testserver",
    ) as client:
        login_resp = await client.post(
            TEST_SECRET_PATH,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
            follow_redirects=True,
        )
        assert login_resp.status_code == 200
        assert "Download Unrevealed List" in login_resp.text
        session_cookie = client.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert session_cookie is not None

        # Page reload 1 & 2 on the same server instance stay authenticated without asking for PIN
        for _ in range(2):
            reload_resp = await client.get(TEST_SECRET_PATH)
            assert reload_resp.status_code == 200
            assert "Download Unrevealed List" in reload_resp.text
            assert 'name="admin_pin"' not in reload_resp.text

    # Simulate server restart / Render redeploy (new create_app() instance with same .env settings)
    app2 = create_app(
        settings=settings,
        repository=repo,
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2),
        base_url="http://testserver",
        cookies={ADMIN_SESSION_COOKIE_NAME: session_cookie},
    ) as client_after_restart:
        after_restart_resp = await client_after_restart.get(TEST_SECRET_PATH)
        assert after_restart_resp.status_code == 200
        # Must ask for Admin PIN + TOTP again instead of showing dashboard!
        assert 'name="admin_pin"' in after_restart_resp.text
        assert 'name="totp_code"' in after_restart_resp.text
        assert "Download Unrevealed List" not in after_restart_resp.text

        dl_after_restart = await client_after_restart.get(
            f"{TEST_SECRET_PATH}/download-unrevealed.xlsx",
        )
        assert dl_after_restart.status_code == 401


async def test_admin_login_rate_limiting_blocks_brute_force(tmp_path: Path) -> None:
    """Exceeding 5 failed admin login attempts returns HTTP 429 Too Many Requests."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        for _ in range(ADMIN_RATE_LIMIT_MAX_ATTEMPTS):
            resp = await client.post(
                TEST_SECRET_PATH,
                data={"admin_pin": "WrongPin", "totp_code": "123456"},
            )
            assert resp.status_code == 401

        locked_resp = await client.post(
            TEST_SECRET_PATH,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": "123456"},
        )
        assert locked_resp.status_code == 429


async def test_admin_dashboard_zk_proof_zero_spoilers_and_xlsx_download(tmp_path: Path) -> None:
    """Dashboard displays live stats + ZK proof without spoilers and exports unrevealed .xlsx."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    # p_001 is REVEALED, p_002 stays PENDING, p_003 is FALLBACK_SENT
    await repo.record_reveal("p_001", "2026-12-11T10:00:00+00:00")
    await repo.mark_fallback_sent(["p_003"], "2026-12-11T12:00:00+00:00")

    fixed_ts = 1_765_441_800.0
    authenticator = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        repository=repo,
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )
    unrevealed_download_url = f"{TEST_SECRET_PATH}/download-unrevealed.xlsx"
    logout_url = f"{TEST_SECRET_PATH}/logout"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Unauthenticated download is blocked with 401
        unauth_dl = await client.get(unrevealed_download_url)
        assert unauth_dl.status_code == 401

        # Authenticate as organizer
        totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))
        login_resp = await client.post(
            TEST_SECRET_PATH,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
            follow_redirects=True,
        )
        assert login_resp.status_code == 200
        dash_html = login_resp.text

        # Live stats & ZK Integrity Proof card
        assert bundle.manifest.manifest_hash in dash_html
        assert "Zero-Knowledge Integrity Proof" in dash_html
        assert "Single Hamiltonian Cycle" in dash_html
        assert "Download Unrevealed List" in dash_html
        assert "REVEALED" in dash_html
        assert "PENDING" in dash_html
        assert "FALLBACK_SENT" in dash_html

        # Zero recipient spoilers (addresses & phones never appear in dashboard HTML)
        assert "101 Secret Recipient Lane" not in dash_html
        assert "202 Confidential Blvd" not in dash_html
        assert "9876543210" not in dash_html

        # Download unrevealed .xlsx and verify contents via read_unrevealed_excel
        dl_resp = await client.get(unrevealed_download_url)
        assert dl_resp.status_code == 200
        assert (
            dl_resp.headers["content-type"]
            == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        assert "attachment;" in dl_resp.headers.get("content-disposition", "")

        out_xlsx = tmp_path / "downloaded_unrevealed.xlsx"
        out_xlsx.write_bytes(dl_resp.content)
        rows = read_unrevealed_excel(out_xlsx)
        assert len(rows) == 1
        assert rows[0].giver_id == "p_002"
        assert rows[0].email == "janedoe@example.com"

        # Logout invalidates cookie so subsequent download returns 401
        logout_resp = await client.post(logout_url, follow_redirects=False)
        assert logout_resp.status_code == 303
        after_logout = await client.get(unrevealed_download_url)
        assert after_logout.status_code == 401


async def test_lifespan_shutdown_and_admin_routes_flush_batched_reveals(tmp_path: Path) -> None:
    """Lifespan exit, Admin Dashboard, and .xlsx download all flush dirty reveals immediately."""
    import json

    from backend.constants import GIST_MANIFEST_FILENAME
    from backend.repositories.gist_store import GitHubGistRepository

    gist_state: dict[str, str] = {}
    patch_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal patch_calls
        if request.method == "GET":
            files_payload = (
                {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}}
                if "content" in gist_state
                else {}
            )
            return httpx.Response(200, json={"id": "gist_admin_flush", "files": files_payload})
        if request.method == "PATCH":
            patch_calls += 1
            body = json.loads(request.content.decode("utf-8"))
            gist_state["content"] = body["files"][GIST_MANIFEST_FILENAME]["content"]
            return httpx.Response(
                200,
                json={
                    "id": "gist_admin_flush",
                    "files": {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}},
                },
            )
        return httpx.Response(405)

    settings, _, bundle = await _build_admin_env(tmp_path)
    gist_repo = GitHubGistRepository(
        gist_id="gist_admin_flush",
        github_token="ghp_mock",
        master_encryption_key=settings.master_encryption_key.get_secret_value(),
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(handler),
        flush_interval_seconds=180.0,
    )
    await gist_repo.initialize_manifest(bundle.manifest)
    patch_calls = 0

    fixed_ts = 1_765_445_400.0
    authenticator = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        repository=gist_repo,
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Participant 1 reveals -> batched in memory (0 immediate PATCH calls)
        r1 = await client.post(
            "/reveal",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert r1.status_code == 200
        assert patch_calls == 0
        assert gist_repo.is_dirty is True

        # Admin logs in -> GET Admin Dashboard flushes immediately (PATCH #1)
        totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))
        dash_resp = await client.post(
            TEST_SECRET_PATH,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
            follow_redirects=True,
        )
        assert dash_resp.status_code == 200
        assert patch_calls == 1
        assert gist_repo.is_dirty is False

        # Participant 2 reveals -> dirty in memory again (no immediate PATCH)
        r2 = await client.post(
            "/reveal",
            data={"giver_id": "p_002", "pin": bundle.pins_by_giver_id["p_002"]},
        )
        assert r2.status_code == 200
        assert patch_calls == 1
        assert gist_repo.is_dirty is True

        # Admin clicks Download Unrevealed .xlsx -> flushes immediately (PATCH #2)
        dl_resp = await client.get(f"{TEST_SECRET_PATH}/download-unrevealed.xlsx")
        assert dl_resp.status_code == 200
        assert patch_calls == 2
        assert gist_repo.is_dirty is False

        # Participant 3 reveals right before server SIGTERM shutdown
        r3 = await client.post(
            "/reveal",
            data={"giver_id": "p_003", "pin": bundle.pins_by_giver_id["p_003"]},
        )
        assert r3.status_code == 200
        assert patch_calls == 2
        assert gist_repo.is_dirty is True

    # Exiting lifespan context (shutdown) flushes remaining dirty state (PATCH #3 -> zero loss!)
    assert patch_calls == 3
    assert gist_repo.is_dirty is False


async def test_reveal_day_pairings_feature_flag_gates_view_and_excel_export(
    tmp_path: Path,
) -> None:
    """REVEAL_DAY_PAIRINGS_ENABLED=false hides pairings/403; true enables table + .xlsx export."""
    from io import BytesIO

    import openpyxl

    from backend.constants import PAIRINGS_EXPORT_HEADERS
    from backend.services.matcher import verify_pairing_invariants

    settings_off, repo, _ = await _build_admin_env(tmp_path)
    assert settings_off.reveal_day_pairings_enabled is False

    fixed_ts = 1_765_450_000.0
    auth_off = AdminAuthenticator(settings=settings_off, clock=lambda: fixed_ts)
    app_off = create_app(
        settings=settings_off,
        repository=repo,
        admin_authenticator=auth_off,
        pbkdf2_iterations=1_000,
    )
    pairings_page_url = f"{TEST_SECRET_PATH}/pairings"
    pairings_dl_url = f"{TEST_SECRET_PATH}/download-pairings.xlsx"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_off),
        base_url="http://testserver",
    ) as client_off:
        # Unauthenticated requests return 401
        assert (await client_off.get(pairings_page_url)).status_code == 401
        assert (await client_off.get(pairings_dl_url)).status_code == 401

        totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))
        dash_off = await client_off.post(
            TEST_SECRET_PATH,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
            follow_redirects=True,
        )
        assert dash_off.status_code == 200
        assert "max-width: 1120px" in dash_off.text
        assert "Download Pairings (.xlsx)" not in dash_off.text
        assert pairings_page_url not in dash_off.text
        assert "Gifted To (Recipient)" not in dash_off.text

        # Authenticated requests when feature flag is False return 403 Forbidden
        assert (await client_off.get(pairings_page_url)).status_code == 403
        blocked_pairings = await client_off.get(pairings_dl_url)
        assert blocked_pairings.status_code == 403

    # Now enable REVEAL_DAY_PAIRINGS_ENABLED=true for Reveal Day game!
    settings_on = settings_off.model_copy(update={"reveal_day_pairings_enabled": True})
    next_ts = fixed_ts + 60.0
    auth_on = AdminAuthenticator(settings=settings_on, clock=lambda: next_ts)
    app_on = create_app(
        settings=settings_on,
        repository=repo,
        admin_authenticator=auth_on,
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_on),
        base_url="http://testserver",
    ) as client_on:
        assert (await client_on.get(pairings_page_url)).status_code == 401
        assert (await client_on.get(pairings_dl_url)).status_code == 401

        totp_on = pyotp.TOTP(TEST_MFA_SECRET).at(int(next_ts))
        dash_on = await client_on.post(
            TEST_SECRET_PATH,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_on},
            follow_redirects=True,
        )
        assert dash_on.status_code == 200
        assert "Reveal Day Mode Active" in dash_on.text
        # Dashboard stays clean (no inline Gifted To column distorting row height)
        # and provides a button redirecting to the dedicated pairings page
        assert "Gifted To (Recipient)" not in dash_on.text
        assert f'href="{pairings_page_url}"' in dash_on.text
        assert "Download Pairings (.xlsx)" in dash_on.text

        # Visit the dedicated pairings page
        pairings_page = await client_on.get(pairings_page_url)
        assert pairings_page.status_code == 200
        assert f'<a href="{pairings_page_url}" class="active">' in pairings_page.text
        assert "max-width: 1120px" in pairings_page.text
        assert "table-layout: fixed" in pairings_page.text
        assert "Gifted To (Recipient)" in pairings_page.text
        assert '<span class="pairing-cell-text">Reveal</span>' in pairings_page.text
        assert "******" not in pairings_page.text
        assert "****" not in pairings_page.text
        assert 'id="revealAllPairingsBtn"' in pairings_page.text
        assert "Reveal All" in pairings_page.text
        # All 3 participants appear on the dedicated page, with zero home addresses or phones
        assert "johndoe" in pairings_page.text
        assert "janedoe" in pairings_page.text
        assert "alexroe" in pairings_page.text
        assert "101 Secret Recipient Lane" not in pairings_page.text
        assert "9876543210" not in pairings_page.text

        dl_pairings = await client_on.get(pairings_dl_url)
        assert dl_pairings.status_code == 200
        assert (
            dl_pairings.headers["content-type"]
            == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )

        wb = openpyxl.load_workbook(BytesIO(dl_pairings.content), read_only=True)
        ws = wb.active
        assert ws is not None
        rows = list(ws.iter_rows(values_only=True))
        wb.close()

        assert tuple(rows[0]) == PAIRINGS_EXPORT_HEADERS
        assert len(rows[1:]) == 3
        pair_tuples = [(str(r[1]), str(r[3])) for r in rows[1:]]
        bijection, no_self, no_mutual, single_cycle, cycle_len = verify_pairing_invariants(
            pair_tuples
        )
        assert bijection is True
        assert no_self is True
        assert no_mutual is True
        assert single_cycle is True
        assert cycle_len == 3


async def test_online_admin_init_draw_email_center_and_status_reset() -> None:
    """Verify 100% online draw upload, invite/reminder/fallback .zip & reset-status in Admin UI."""
    import zipfile
    from io import BytesIO

    import openpyxl

    from backend.constants import EXPECTED_INPUT_HEADERS, ParticipantStatus

    sim = MockGistBackend()
    master_key = "m" * 48
    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=sim.gist_id,
        admin_secret_path=TEST_SECRET_PATH,
        admin_pin=SecretStr(TEST_ADMIN_PIN),
        admin_mfa_secret=SecretStr(TEST_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=2026,
    )
    repo = sim.make_repo(master_key=master_key, pbkdf2_iterations=1_000)
    fixed_ts = 1_765_460_000.0
    authenticator = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        repository=repo,
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )

    # Build in-memory team .xlsx bytes
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Participants"
    ws.append(list(EXPECTED_INPUT_HEADERS))
    ws.append(["johndoe", "Chess", "101 Oak St", "9876543210", "johndoe@example.com", ""])
    ws.append(["janedoe", "Books", "202 Pine St", "9876543211", "janedoe@example.com", ""])
    ws.append(["alexroe", "Tea", "303 Elm St", "9876543212", "alexroe@example.com", ""])
    buf = BytesIO()
    wb.save(buf)
    wb.close()
    xlsx_bytes = buf.getvalue()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Unauthenticated requests to online control routes fail closed with 401
        assert (await client.get(f"{TEST_SECRET_PATH}/setup")).status_code == 401
        assert (await client.get(f"{TEST_SECRET_PATH}/actions")).status_code == 401
        assert (await client.get(f"{TEST_SECRET_PATH}/download-template.xlsx")).status_code == 401
        assert (await client.post(f"{TEST_SECRET_PATH}/init-draw")).status_code == 401
        assert (await client.post(f"{TEST_SECRET_PATH}/email-action")).status_code == 401
        assert (await client.post(f"{TEST_SECRET_PATH}/reset-status")).status_code == 401

        # Authenticate as Admin
        totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))
        login_resp = await client.post(
            TEST_SECRET_PATH,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
            follow_redirects=True,
        )
        assert login_resp.status_code == 200
        assert f'<a href="{TEST_SECRET_PATH}" class="active">' in login_resp.text

        # Dedicated Setup and Actions pages render cleanly
        setup_resp = await client.get(f"{TEST_SECRET_PATH}/setup")
        assert setup_resp.status_code == 200
        assert f'<a href="{TEST_SECRET_PATH}/setup" class="active">' in setup_resp.text
        assert "Option A: Self-Service Registration Form" in setup_resp.text
        assert "Copy Registration Link" in setup_resp.text
        assert "Preview Registration Form" in setup_resp.text
        assert setup_resp.text.count(f'href="{ROUTE_REGISTER}"') == 1
        assert (
            f'href="{ROUTE_REGISTER}" target="_blank" rel="noopener noreferrer"' in setup_resp.text
        )
        assert f"{TEST_SECRET_PATH}{ROUTE_REGISTER}" not in setup_resp.text
        public_form = await client.get(ROUTE_REGISTER)
        assert public_form.status_code == HTTPStatus.OK
        assert f'<form method="post" action="{ROUTE_REGISTER}"' in public_form.text
        assert TEST_SECRET_PATH not in public_form.text
        assert not await repo.fetch_registrations()
        assert "Option B: Upload Excel (.xlsx) or CSV (.csv)" in setup_resp.text
        assert "Phase" not in setup_resp.text

        actions_resp = await client.get(f"{TEST_SECRET_PATH}/actions")
        assert actions_resp.status_code == 200
        assert f'<a href="{TEST_SECRET_PATH}/actions" class="active">' in actions_resp.text
        assert "Email &amp; Status Actions" in actions_resp.text

        # 1) Download sample .xlsx template online
        tpl_resp = await client.get(f"{TEST_SECRET_PATH}/download-template.xlsx")
        assert tpl_resp.status_code == 200
        assert (
            tpl_resp.headers["content-type"]
            == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )

        # 2) Upload .xlsx to initialize draw online without any local CLI
        init_resp = await client.post(
            f"{TEST_SECRET_PATH}/init-draw",
            files={
                "excel_file": (
                    "team.xlsx",
                    xlsx_bytes,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            data={
                "sheet_name": "",
                "force_reinitialize": "",
                "submission_id": await _submission_id(client, "init-draw"),
            },
            follow_redirects=True,
        )
        assert init_resp.status_code == 200
        assert init_resp.history[0].status_code == HTTPStatus.SEE_OTHER
        assert init_resp.url.path == TEST_SECRET_PATH
        assert "VERIFIED" in init_resp.text
        assert "johndoe" in init_resp.text

        # Second upload without force_reinitialize fails safely with error message
        overwrite_resp = await client.post(
            f"{TEST_SECRET_PATH}/init-draw",
            files={
                "excel_file": (
                    "team.xlsx",
                    xlsx_bytes,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            data={
                "sheet_name": "",
                "force_reinitialize": "",
                "submission_id": await _submission_id(client, "init-draw"),
            },
        )
        assert overwrite_resp.status_code == 409
        assert "already exists" in overwrite_resp.text

        # 3) Download Initial Invites .zip online (decrypts PIN vault in memory)
        invites_zip_resp = await client.post(
            f"{TEST_SECRET_PATH}/email-action",
            data={"email_kind": "invites", "delivery_mode": "zip"},
        )
        assert invites_zip_resp.status_code == 200
        assert invites_zip_resp.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(BytesIO(invites_zip_resp.content), "r") as zf:
            assert len(zf.namelist()) == 3

        # Simulate p_001 revealing on the public portal
        await repo.record_reveal("p_001", "2026-12-13T10:00:00+00:00")

        # 4) Download Individualistic Reminders .zip online (only 2 PENDING users, keeps PENDING)
        rem_zip_resp = await client.post(
            f"{TEST_SECRET_PATH}/email-action",
            data={
                "email_kind": "reminders",
                "delivery_mode": "zip",
                "arrival_date": "20th Dec",
            },
        )
        assert rem_zip_resp.status_code == 200
        with zipfile.ZipFile(BytesIO(rem_zip_resp.content), "r") as zf:
            assert len(zf.namelist()) == 2

        manifest_after_rem = await repo.fetch_manifest()
        assert manifest_after_rem is not None
        assert manifest_after_rem.entries[1].status == ParticipantStatus.PENDING
        assert manifest_after_rem.entries[2].status == ParticipantStatus.PENDING

        fb_zip_resp = await client.post(
            f"{TEST_SECRET_PATH}/email-action",
            data={"email_kind": "unrevealed_fallback", "delivery_mode": "zip"},
        )
        assert fb_zip_resp.status_code == 200
        with zipfile.ZipFile(BytesIO(fb_zip_resp.content), "r") as zf:
            assert len(zf.namelist()) == 2

        manifest_after_fb = await repo.fetch_manifest()
        assert manifest_after_fb is not None
        assert manifest_after_fb.entries[0].status == ParticipantStatus.REVEALED
        assert manifest_after_fb.entries[1].status == ParticipantStatus.PENDING
        assert manifest_after_fb.entries[2].status == ParticipantStatus.PENDING
        await repo.mark_fallback_sent(["p_002", "p_003"], "2026-12-13T11:00:00+00:00")

        # 6) Reset FALLBACK_SENT -> PENDING via online reset-status endpoint
        reset_fb_resp = await client.post(
            f"{TEST_SECRET_PATH}/reset-status",
            data={
                "reset_scope": "fallback_only",
                "giver_id": "",
                "submission_id": await _submission_id(client, "reset-status"),
            },
        )
        assert reset_fb_resp.status_code == HTTPStatus.SEE_OTHER
        assert reset_fb_resp.headers["location"] == f"{TEST_SECRET_PATH}/actions"
        manifest_after_reset_fb = await repo.fetch_manifest()
        assert manifest_after_reset_fb is not None
        assert manifest_after_reset_fb.entries[0].status == ParticipantStatus.REVEALED
        assert manifest_after_reset_fb.entries[1].status == ParticipantStatus.PENDING
        assert manifest_after_reset_fb.entries[2].status == ParticipantStatus.PENDING

        # 7) Reset single participant (p_001) back to PENDING (reveal_count=0)
        reset_one_resp = await client.post(
            f"{TEST_SECRET_PATH}/reset-status",
            data={
                "reset_scope": "single",
                "giver_id": "p_001",
                "submission_id": await _submission_id(client, "reset-status"),
            },
        )
        assert reset_one_resp.status_code == HTTPStatus.SEE_OTHER
        manifest_after_reset_one = await repo.fetch_manifest()
        assert manifest_after_reset_one is not None
        assert manifest_after_reset_one.entries[0].status == ParticipantStatus.PENDING
        assert manifest_after_reset_one.entries[0].reveal_count == 0

        # 8) Registration lifecycle: auto-closed -> Admin reopens -> Signups -> Admin closes -> Init
        closed_attempt = await client.post(
            "/register",
            data={
                "name": "Late Comer",
                "email": "late@example.com",
                "address": "999 Late Ave",
            },
        )
        assert closed_attempt.status_code == 403
        assert "closed" in closed_attempt.text.lower()

        reopen_resp = await client.post(
            f"{TEST_SECRET_PATH}/toggle-registration",
            data={
                "action": "open",
                "submission_id": await _submission_id(client, "toggle-registration"),
            },
            follow_redirects=True,
        )
        assert reopen_resp.status_code == 200
        assert reopen_resp.url.path == f"{TEST_SECRET_PATH}/setup"
        assert "OPEN" in reopen_resp.text

        await client.post(
            "/register",
            data={
                "name": "John Doe",
                "email": "johndoe@example.com",
                "address": "Some amazing address that has a lovely house",
                "phone": "9876543210",
                "interests": "Mountain climbing",
                "please_avoid": "Allergic to peanuts",
            },
        )
        await client.post(
            "/register",
            data={
                "name": "Jane Smith",
                "email": "janesmith@example.com",
                "address": "202 Pine St",
                "phone": "9876543211",
                "interests": "Books",
                "please_avoid": "",
            },
        )
        await client.post(
            "/register",
            data={
                "name": "Alex Rivera",
                "email": "alex.rivera@example.com",
                "address": "303 Elm St",
                "phone": "",
                "interests": "Tea",
                "please_avoid": "",
            },
        )

        # Admin explicitly closes registration before running the draw
        close_resp = await client.post(
            f"{TEST_SECRET_PATH}/toggle-registration",
            data={
                "action": "close",
                "submission_id": await _submission_id(client, "toggle-registration"),
            },
            follow_redirects=True,
        )
        assert close_resp.status_code == 200
        assert "CLOSED" in close_resp.text
        assert await repo.is_registration_open() is False

        reg_dl = await client.get(f"{TEST_SECRET_PATH}/download-registrations.xlsx")
        assert reg_dl.status_code == 200
        assert (
            reg_dl.headers["content-type"]
            == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )

        draw_form = {
            "force_reinitialize": "true",
            "submission_id": await _submission_id(client, "init-draw-from-registrations"),
        }
        init_from_reg = await client.post(
            f"{TEST_SECRET_PATH}/init-draw-from-registrations",
            data=draw_form,
            follow_redirects=True,
        )
        assert init_from_reg.status_code == 200
        assert "John Doe" in init_from_reg.text
        assert "VERIFIED" in init_from_reg.text
        before_repeat = await repo.fetch_manifest()
        repeat = await client.post(
            f"{TEST_SECRET_PATH}/init-draw-from-registrations", data=draw_form
        )
        assert repeat.status_code == HTTPStatus.CONFLICT
        assert await repo.refresh_if_clean() == before_repeat

        # 9) Initialize Draw via CSV upload on /init-draw
        csv_bytes = (
            b"Name,Interests,Address,Phone Number,Email-id,Please Avoid (Optional)\n"
            b"John Doe,Climbing,101 Oak St,9876543210,johndoe@example.com,Peanuts\n"
            b"Jane Smith,Books,202 Pine St,9876543211,janesmith@example.com,\n"
        )
        csv_init_resp = await client.post(
            f"{TEST_SECRET_PATH}/init-draw",
            files={"excel_file": ("team.csv", csv_bytes, "text/csv")},
            data={
                "sheet_name": "",
                "force_reinitialize": "true",
                "submission_id": await _submission_id(client, "init-draw"),
            },
            follow_redirects=True,
        )
        assert csv_init_resp.status_code == 200
        assert "VERIFIED" in csv_init_resp.text

        # 10) Gift Dispatch tracking + Undispatched .xlsx export + Urgent Dispatch Reminders (.zip)
        # p_001 marks Dispatched = True ("Yes"), p_002 marks Dispatched = False ("No")
        await repo.record_reveal("p_001", "2026-12-14T09:00:00+00:00")
        await repo.record_dispatch_status(
            "p_001",
            dispatched=True,
            updated_at_iso="2026-12-14T09:05:00+00:00",
        )
        await repo.record_reveal("p_002", "2026-12-14T10:00:00+00:00")
        await repo.record_dispatch_status(
            "p_002",
            dispatched=False,
            updated_at_iso="2026-12-14T10:05:00+00:00",
        )

        dash_resp = await client.get(TEST_SECRET_PATH)
        assert dash_resp.status_code == 200
        assert "Dispatched (Yes)" in dash_resp.text
        assert "Not Dispatched" in dash_resp.text
        assert "YES &#10003;" in dash_resp.text or "YES ✓" in dash_resp.text
        assert "NO" in dash_resp.text

        undisp_xlsx_resp = await client.get(f"{TEST_SECRET_PATH}/download-undispatched.xlsx")
        assert undisp_xlsx_resp.status_code == 200
        wb_undisp = openpyxl.load_workbook(BytesIO(undisp_xlsx_resp.content))
        ws_undisp = wb_undisp.active
        assert ws_undisp is not None
        exported_rows = list(ws_undisp.iter_rows(values_only=True))
        wb_undisp.close()
        # Header + 1 undispatched participant (p_002 who answered NO; p_001 answered YES so skipped)
        assert len(exported_rows) == 2
        assert exported_rows[1][0] == "p_002"
        assert exported_rows[1][4] == "NO"

        disp_rem_zip = await client.post(
            f"{TEST_SECRET_PATH}/email-action",
            data={
                "email_kind": "dispatch_reminders",
                "delivery_mode": "zip",
                "arrival_date": "18th Dec",
            },
        )
        assert disp_rem_zip.status_code == 200
        assert disp_rem_zip.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(BytesIO(disp_rem_zip.content), "r") as zf:
            names = zf.namelist()
            assert len(names) == 1
            assert "p_002_dispatch_reminder.eml" in names[0]
            eml_raw = zf.read(names[0]).decode("utf-8", errors="replace")
            assert "Urgent Gift Dispatch Reminder" in eml_raw
            assert "18th Dec" in eml_raw
