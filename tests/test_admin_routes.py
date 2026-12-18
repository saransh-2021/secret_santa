"""TDD tests for stealth admin portal (PIN + TOTP MFA, anti-replay, ZK dashboard, .xlsx export)."""

from __future__ import annotations

import re
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import openpyxl
import pyotp
import pytest
from pydantic import SecretStr

from app.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SESSION_MAX_AGE_SECONDS,
    ROUTE_DISPATCH_EMAIL,
    AppEnv,
    DispatchCampaign,
)
from app.main import create_app
from app.models.domain import ParticipantInput
from app.repositories.gist_store import GitHubGistRepository
from app.routes.templating import format_activity_utc
from app.security.crypto import build_entry_aad, decrypt_recipient_payload
from app.security.mfa import AdminAuthenticator, AdminSessionManager
from app.services.excel_io import read_unrevealed_excel
from app.services.mailer import draft_dispatch_eml_files
from app.services.matcher import DrawGenerationBundle, generate_verified_draw
from app.settings import AppSettings
from tests.conftest import MockGistBackend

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
            drafts = await draft_dispatch_eml_files(
                entries=bundle.manifest.entries,
                draw_id=bundle.manifest.draw_id,
                campaign=DispatchCampaign.REQUEST,
                output_dir=tmp_path,
                settings=settings,
            )
        for giver_id, dispatched in (("p_001", True), ("p_002", False)):
            if not from_email:
                await repo.record_dispatch_status(
                    giver_id,
                    draw_id=bundle.manifest.draw_id,
                    dispatched=dispatched,
                    updated_at_iso="now",
                )
                continue
            path = next(path for path, _ in drafts if giver_id in path.name)
            message = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
            body = message.get_body(preferencelist=("plain",))
            assert body is not None
            label = "Dispatched!: " if dispatched else "Not Yet: "
            lines = str(body.get_content()).splitlines()
            link = urlsplit(
                next(line.removeprefix(label) for line in lines if line.startswith(label))
            )
            assert link.path == ROUTE_DISPATCH_EMAIL and not link.query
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
    download_url = f"{TEST_SECRET_PATH}/download-unrevealed.xlsx"
    logout_url = f"{TEST_SECRET_PATH}/logout"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Unauthenticated download is blocked with 401
        unauth_dl = await client.get(download_url)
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
        dl_resp = await client.get(download_url)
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
        after_logout = await client.get(download_url)
        assert after_logout.status_code == 401


async def test_lifespan_shutdown_and_admin_routes_flush_batched_reveals(tmp_path: Path) -> None:
    """Lifespan exit, Admin Dashboard, and .xlsx download all flush dirty reveals immediately."""
    import json

    from app.constants import GIST_MANIFEST_FILENAME
    from app.repositories.gist_store import GitHubGistRepository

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

    from app.constants import PAIRINGS_EXPORT_HEADERS
    from app.services.matcher import verify_pairing_invariants

    settings_off, repo, bundle = await _build_admin_env(tmp_path)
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
        expected_pairings = {
            (
                decrypt_recipient_payload(
                    entry.user_encrypted_blob,
                    bundle.pins_by_giver_id[entry.giver_id],
                    iterations=1_000,
                    associated_data=build_entry_aad(bundle.manifest.draw_id, entry.giver_id),
                ).name,
                entry.giver_name,
                entry.giver_email,
                entry.giver_id,
            )
            for entry in bundle.manifest.entries
        }
        actual_pairings = set(
            re.findall(
                r'<tr\s+data-recipient="([^"]+)"\s+data-santa="([^"]+)"\s+'
                r'data-santa-email="([^"]+)"\s+data-santa-id="([^"]+)"\s*>',
                pairings_page.text,
            )
        )
        assert actual_pairings == expected_pairings
        recipient_emails = {participant.name: participant.email for participant in _participants()}
        expected_rows = sorted(
            (santa_id, recipient, recipient_emails[recipient])
            for recipient, _, _, santa_id in expected_pairings
        )
        actual_rows = re.findall(
            r'<td class="col-id"><code>([^<]+)</code></td>\s+'
            r'<td class="col-recipient"><strong>([^<]+)</strong></td>\s+'
            r'<td class="col-recipient-email">([^<]+)</td>',
            pairings_page.text,
        )
        assert actual_rows == expected_rows
        assert "max-width: 1120px" in pairings_page.text
        assert "max-width: 1000px" in pairings_page.text
        assert "table-layout: fixed" in pairings_page.text
        assert '<th class="col-id">Santa ID</th>' in pairings_page.text
        assert '<th class="col-recipient">Recipient</th>' in pairings_page.text
        assert '<th class="col-recipient-email">Recipient Email ID</th>' in pairings_page.text
        assert '<th class="col-santa">Secret Santa</th>' in pairings_page.text
        assert "Santa Portal Status" not in pairings_page.text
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
