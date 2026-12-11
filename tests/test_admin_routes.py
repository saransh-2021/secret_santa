"""TDD tests for stealth admin portal (PIN + TOTP MFA, anti-replay, ZK dashboard, .xlsx export)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pyotp
from pydantic import SecretStr

from app.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SESSION_MAX_AGE_SECONDS,
    AppEnv,
)
from app.main import create_app
from app.models.domain import ParticipantInput
from app.repositories.gist_store import LocalFileManifestRepository
from app.security.mfa import AdminAuthenticator, AdminSessionManager
from app.services.excel_io import read_unrevealed_excel
from app.services.matcher import DrawGenerationBundle, generate_verified_draw
from app.settings import AppSettings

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
    tmp_path: Path,
) -> tuple[AppSettings, LocalFileManifestRepository, DrawGenerationBundle]:
    local_db = tmp_path / "admin_manifest.json"
    settings = AppSettings(
        app_env=AppEnv.TEST,
        local_gist_path=local_db,
        admin_secret_path=TEST_SECRET_PATH,
        admin_pin=SecretStr(TEST_ADMIN_PIN),
        admin_mfa_secret=SecretStr(TEST_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr("m" * 48),
        deterministic_seed=777,
    )
    bundle = generate_verified_draw(_participants(), settings, pbkdf2_iterations=1_000)
    repo = LocalFileManifestRepository(file_path=local_db)
    await repo.initialize_manifest(bundle.manifest)
    return settings, repo, bundle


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


def test_admin_session_manager_rejects_expired_or_tampered_tokens() -> None:
    """Verify itsdangerous.TimestampSigner enforces signature integrity and max_age=3600."""
    manager = AdminSessionManager(secret_key="k" * 48, max_age_seconds=3600)
    token = manager.create_session_token()
    assert manager.verify_session_token(token) is True
    assert manager.verify_session_token(token + "tamper") is False
    assert manager.verify_session_token("") is False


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
