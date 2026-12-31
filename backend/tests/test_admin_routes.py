"""Tests for organizer JSON API routes, MFA session controls, CSRF/replay checks, and exports."""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from typing import Any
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
    ADMIN_SUBROUTE_ACTIONS_PAGE,
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
    ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
    ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
    ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_EMAIL_PAGE,
    ADMIN_SUBROUTE_EMAIL_REVIEW,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_LOGOUT,
    ADMIN_SUBROUTE_PAIRING_EDITOR,
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    ADMIN_SUBROUTE_REGISTRATION_ENTRY,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_SETTINGS,
    ADMIN_SUBROUTE_SETUP_PAGE,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    API_PREFIX,
    EMAIL_CONSUMER_AUTH_HEADER,
    EXPECTED_INPUT_HEADERS,
    MAX_EXCEL_FILE_BYTES,
    PAIRINGS_EXPORT_HEADERS,
    ROUTE_CHECK_IN_EMAIL,
    ROUTE_DISPATCH_STATUS,
    ROUTE_EMAIL_CONSUMER_CLAIM,
    ROUTE_EMAIL_CONSUMER_FINISH,
    ROUTE_INDEX,
    ROUTE_RECOVER_PIN,
    ROUTE_REGISTER,
    ROUTE_REVEAL,
    AdminCheckInState,
    AdminPrivilegeAction,
    AppEnv,
    AutomationMilestone,
    CheckInPurpose,
    DispatchAnswer,
    DispatchExportLabel,
    EmailCampaignKind,
    EmailDeliveryMode,
    EmailReviewAction,
    EmailWorkerPlugin,
    EnvironmentSettingName,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
    RegistrationAction,
    RegistrationEntryAction,
    ResetScope,
)
from backend.database import ManifestRepository, ManifestStorageError
from backend.database.repository import RelationalManifestRepository
from backend.main import create_app
from backend.models.domain import (
    EncryptedThankYouRecord,
    EnvironmentSettings,
    ParticipantInput,
)
from backend.security.mfa import AdminAuthenticator, AdminSession, AdminSessionManager
from backend.services.excel_io import read_unrevealed_excel
from backend.services.matcher import (
    DrawGenerationBundle,
    generate_verified_draw,
    verify_pairing_invariants,
)
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin, InMemoryDriver, InMemoryEmailPlugin

TEST_MFA_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
TEST_ADMIN_PIN = "SantaAdmin#2026"
TEST_SECRET_PATH = "/reveal_yourself/admin/superuser"
ADMIN_API = f"{TEST_SECRET_PATH}{API_PREFIX}"
BASE_URL = "http://testserver"
API_HEADERS = {"Origin": BASE_URL, "X-Requested-With": "XMLHttpRequest"}
XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _participants() -> list[ParticipantInput]:
    """Return three fake participants used across these tests."""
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


def _database(repo: ManifestRepository) -> InMemoryDatabasePlugin:
    """Serve one repository through the plugin API with its own in-memory queue."""
    return InMemoryDatabasePlugin(manifests=repo)


async def _build_admin_env(
    _tmp_path: Path,
) -> tuple[AppSettings, RelationalManifestRepository, DrawGenerationBundle]:
    """Build admin test settings, make a verified draw and store it in a fresh repository."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        admin_secret_path=TEST_SECRET_PATH,
        admin_pin=SecretStr(TEST_ADMIN_PIN),
        admin_mfa_secret=SecretStr(TEST_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr("m" * 48),
        google_script_webhook_url="https://script.google.com/macros/s/test/exec",
        google_script_secret=SecretStr("test-webhook-secret"),
    )
    bundle = generate_verified_draw(_participants(), settings, pbkdf2_iterations=1_000)
    repo = InMemoryDriver().fresh_repository()
    await repo.initialize_manifest(bundle.manifest)
    return settings, repo, bundle


def _xlsx_rows(payload: bytes) -> list[tuple[Any, ...]]:
    """Read every row of the first sheet of an .xlsx file given as bytes."""
    workbook = openpyxl.load_workbook(BytesIO(payload), read_only=True)
    try:
        worksheet = workbook.active
        assert worksheet is not None
        return [tuple(row) for row in worksheet.iter_rows(values_only=True)]
    finally:
        workbook.close()


def _admin_client(app: Any) -> httpx.AsyncClient:
    """Return an async test client for the app with the usual origin headers."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
    )


async def _submission_id(client: httpx.AsyncClient, action: str) -> str:
    """Fetch the one-time submission id the admin page issues for an action."""
    subroute = action if action.startswith("/") else f"/{action}"
    if subroute == ADMIN_SUBROUTE_SETTINGS:
        page = ADMIN_SUBROUTE_SETTINGS
    else:
        page = (
            ADMIN_SUBROUTE_SETUP_PAGE
            if subroute
            in {
                ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
                ADMIN_SUBROUTE_REGISTRATION_ENTRY,
                ADMIN_SUBROUTE_INIT_DRAW,
                ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
            }
            else (
                ADMIN_SUBROUTE_EMAIL_PAGE
                if subroute in {ADMIN_SUBROUTE_EMAIL_ACTION, ADMIN_SUBROUTE_EMAIL_REVIEW}
                else ADMIN_SUBROUTE_ACTIONS_PAGE
            )
        )
    response = await client.get(f"{ADMIN_API}{page}")
    assert response.status_code == HTTPStatus.OK
    submissions: dict[str, str] = response.json()["submissions"]
    return submissions[subroute]


async def test_admin_email_page_requires_session_and_returns_private_mail_state(
    tmp_path: Path,
) -> None:
    """The organizer Email page returns delivery and queue state without participant emails."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        email_url = f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}"
        assert (await client.get(email_url)).status_code == HTTPStatus.UNAUTHORIZED
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        response = await client.get(email_url)
        assert response.status_code == HTTPStatus.OK
        payload = response.json()
        assert payload["draw_id"] == bundle.manifest.draw_id
        assert "deliveries" in payload
        assert "queue" in payload
        assert "provider_label" in payload
        assert "worker_stale" in payload
        assert set(payload["queue"]) == {
            "counts",
            "oldest_seconds",
            "checked_at",
            "reviews",
        }
        assert ADMIN_SUBROUTE_EMAIL_ACTION in payload["submissions"]
        assert ADMIN_SUBROUTE_EMAIL_REVIEW in payload["submissions"]
        assert all(entry["giver_email"] is None for entry in payload["entries"])


async def test_admin_manual_check_in_status_contract(tmp_path: Path) -> None:
    """Manual check-ins require one-time auth and persist tri-state values safely."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        action = f"{ADMIN_API}{ADMIN_SUBROUTE_CHECK_IN_STATUS}"
        base_data = {
            "draw_id": bundle.manifest.draw_id,
            "giver_id": "p_001",
            "purpose": CheckInPurpose.DISPATCH,
            "status_value": AdminCheckInState.YES,
            "return_to": "activity",
        }
        denied = await client.post(action, data=base_data)
        assert denied.status_code == HTTPStatus.UNAUTHORIZED

        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        submission_id = await _submission_id(client, ADMIN_SUBROUTE_CHECK_IN_STATUS)
        updated = await client.post(
            action,
            data={**base_data, "submission_id": submission_id},
        )
        assert updated.status_code == HTTPStatus.OK
        assert updated.json()["destination"] == f"{TEST_SECRET_PATH}/activity"
        current = await repo.fetch_manifest()
        assert current is not None
        assert current.entries[0].dispatched is True
        assert current.entries[0].dispatched_at is not None

        replay = await client.post(
            action,
            data={**base_data, "submission_id": submission_id},
        )
        assert replay.status_code == HTTPStatus.CONFLICT

        submission_id = await _submission_id(client, ADMIN_SUBROUTE_CHECK_IN_STATUS)
        cleared = await client.post(
            action,
            data={
                **base_data,
                "status_value": AdminCheckInState.UNANSWERED,
                "return_to": "actions",
                "submission_id": submission_id,
            },
        )
        assert cleared.status_code == HTTPStatus.OK
        assert cleared.json()["destination"] == f"{TEST_SECRET_PATH}/actions"
        current = await repo.fetch_manifest()
        assert current is not None
        assert current.entries[0].dispatched is None
        assert current.entries[0].dispatched_at is None

        submission_id = await _submission_id(client, ADMIN_SUBROUTE_CHECK_IN_STATUS)
        invalid_return = await client.post(
            action,
            data={
                **base_data,
                "return_to": "https://example.invalid",
                "submission_id": submission_id,
            },
        )
        assert invalid_return.status_code == HTTPStatus.BAD_REQUEST


async def test_admin_manual_receipt_locks_thank_you_and_hides_storage_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Receipt lock conflicts and storage failures never leak as client successes."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    database = _database(repo)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    thank_you = EncryptedThankYouRecord(
        draw_id=bundle.manifest.draw_id,
        recipient_giver_id="p_001",
        message_ciphertext=b"encrypted-note",
        created_at="2026-12-20T10:00:00+00:00",
    )
    await repo.record_positive_receipt_thank_you(
        "p_001",
        thank_you=thank_you,
        updated_at_iso=thank_you.created_at,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        action = f"{ADMIN_API}{ADMIN_SUBROUTE_CHECK_IN_STATUS}"
        submission_id = await _submission_id(client, ADMIN_SUBROUTE_CHECK_IN_STATUS)
        locked = await client.post(
            action,
            data={
                "draw_id": bundle.manifest.draw_id,
                "giver_id": "p_001",
                "purpose": CheckInPurpose.RECEIPT,
                "status_value": AdminCheckInState.NO,
                "return_to": "actions",
                "submission_id": submission_id,
            },
        )
        assert locked.status_code == HTTPStatus.CONFLICT
        assert "thank-you" in locked.json()["detail"]

        submission_id = await _submission_id(client, ADMIN_SUBROUTE_CHECK_IN_STATUS)
        fail = AsyncMock(side_effect=ManifestStorageError("postgres://secret@internal"))
        monkeypatch.setattr(repo, "record_dispatch_status", fail)
        unavailable = await client.post(
            action,
            data={
                "draw_id": bundle.manifest.draw_id,
                "giver_id": "p_001",
                "purpose": CheckInPurpose.DISPATCH,
                "status_value": AdminCheckInState.YES,
                "return_to": "actions",
                "submission_id": submission_id,
            },
        )
        assert unavailable.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "postgres" not in unavailable.text


async def test_admin_settings_page_requires_session_and_exposes_only_runtime_settings(
    tmp_path: Path,
) -> None:
    """The organizer settings page is private and returns no bootstrap secrets."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    database = _database(repo)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=database, admin_authenticator=auth)
    async with _admin_client(app) as client:
        denied = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        assert denied.status_code == HTTPStatus.UNAUTHORIZED

        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        response = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")

    assert response.status_code == HTTPStatus.OK
    payload = response.json()
    assert set(payload["settings"]) == {name.value for name in EnvironmentSettingName}
    assert payload["environment"] == AppEnv.TEST
    assert payload["expected_updated_at"] is None
    assert payload["automation_milestone_labels"][AutomationMilestone.DRAW] == (
        "Draw and invitations"
    )
    assert ADMIN_SUBROUTE_SETTINGS in payload["submissions"]
    assert "database_url" not in response.text
    assert "admin_mfa_secret" not in response.text
    assert TEST_ADMIN_PIN not in response.text


async def test_admin_settings_save_restores_default_and_preserves_runtime_state(
    tmp_path: Path,
) -> None:
    """A versioned organizer save changes only selected fields and can restore one default."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    database = _database(repo)
    heartbeat = datetime.now(UTC)
    row = EnvironmentSettings.from_app_settings(settings).model_copy(
        update={
            "active_draw_id": "draw-1",
            "registration_open": False,
            "event_name": "Winter Exchange",
            "email_worker_plugin": EmailWorkerPlugin.SMTP,
            "email_worker_checked_at": heartbeat,
        }
    )
    await database.environment_settings.write_environment_settings(row)
    stored = await database.environment_settings.read_environment_settings()
    assert stored is not None
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=database, admin_authenticator=auth)
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        submission_id = page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS]
        response = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}",
            data={
                "submission_id": submission_id,
                "expected_updated_at": page.json()["expected_updated_at"],
                "event_budget": "750.00",
                "reset_name": EnvironmentSettingName.EVENT_NAME,
            },
        )

    assert response.status_code == HTTPStatus.OK
    updated = await database.environment_settings.read_environment_settings()
    assert updated is not None
    assert updated.event_name == EnvironmentSettings.defaults(AppEnv.TEST).event_name
    assert updated.event_budget == 750
    assert updated.active_draw_id == stored.active_draw_id
    assert updated.registration_open is stored.registration_open
    assert updated.email_worker_plugin is stored.email_worker_plugin
    assert updated.email_worker_checked_at == stored.email_worker_checked_at
    assert settings.event_budget == updated.event_budget


async def test_admin_settings_rejects_replay_and_stale_worker_version(tmp_path: Path) -> None:
    """Replay and a worker heartbeat written after GET both return conflicts."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    database = _database(repo)
    original = EnvironmentSettings.from_app_settings(settings)
    await database.environment_settings.write_environment_settings(original)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=database, admin_authenticator=auth)
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        data = {
            "submission_id": page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS],
            "expected_updated_at": page.json()["expected_updated_at"],
            "event_name": "Winter Exchange",
        }
        saved = await client.post(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}", data=data)
        replay = await client.post(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}", data=data)
        assert saved.status_code == HTTPStatus.OK
        assert replay.status_code == HTTPStatus.CONFLICT

        fresh_page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        stale_data = {
            "submission_id": fresh_page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS],
            "expected_updated_at": fresh_page.json()["expected_updated_at"],
            "event_budget": "800",
        }
        current = await database.environment_settings.read_environment_settings()
        assert current is not None
        await database.environment_settings.write_environment_settings(
            current.model_copy(
                update={
                    "email_worker_checked_at": datetime.now(UTC),
                    "updated_at": current.updated_at + timedelta(microseconds=1),
                }
            ),
            expected_updated_at=current.updated_at,
        )
        stale = await client.post(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}", data=stale_data)

    assert stale.status_code == HTTPStatus.CONFLICT


async def test_admin_settings_rejects_foreign_origin_and_unsupported_fields(
    tmp_path: Path,
) -> None:
    """Settings writes require the browser origin and reject unknown form fields."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    database = _database(repo)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=database, admin_authenticator=auth)
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        base_data = {
            "submission_id": page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS],
            "expected_updated_at": "",
            "unknown_setting": "value",
        }
        foreign = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}",
            data=base_data,
            headers={"Origin": "https://foreign.example"},
        )
        fresh_page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        base_data["submission_id"] = fresh_page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS]
        unsupported = await client.post(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}", data=base_data)

    assert foreign.status_code == HTTPStatus.FORBIDDEN
    assert unsupported.status_code == HTTPStatus.BAD_REQUEST


async def test_admin_settings_returns_explicit_storage_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settings read outage is visible as a service failure instead of an empty form."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    database = _database(repo)
    monkeypatch.setattr(
        database.environment_settings,
        "read_environment_settings",
        AsyncMock(side_effect=ManifestStorageError("read failed")),
    )
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=database, admin_authenticator=auth)
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        response = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE


async def test_admin_settings_save_keeps_active_draw_labels_and_updates_runtime_settings(
    tmp_path: Path,
) -> None:
    """New runtime values take effect without changing an existing draw's saved labels."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    database = _database(repo)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        saved = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}",
            data={
                "submission_id": page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS],
                "expected_updated_at": "",
                "email_worker_poll_seconds": "90",
                "event_name": "Winter Exchange",
                "event_budget": "750.00",
                "event_currency": "USD",
                "dispatch_date": "2026-12-10",
                "reveal_date": "2026-12-24",
            },
        )
        public = await client.get(f"{API_PREFIX}{ROUTE_INDEX}")
        editor = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRING_EDITOR}")

    assert saved.status_code == HTTPStatus.OK
    assert public.status_code == HTTPStatus.OK
    assert public.json()["event"] == {
        "event_title": bundle.manifest.event_title,
        "budget_label": bundle.manifest.budget_label,
        "dispatch_date_label": bundle.manifest.dispatch_date_label,
        "arrival_date_label": bundle.manifest.arrival_date_label,
        "reveal_date_label": bundle.manifest.reveal_date_label,
    }
    assert settings.event_name == "Winter Exchange"
    assert settings.email_worker_poll_seconds == 90
    assert editor.status_code == HTTPStatus.OK


async def test_admin_settings_live_write_requires_explicit_confirmation() -> None:
    """LIVE organizer writes refuse to proceed without the environment confirmation."""
    settings = AppSettings(
        app_env=AppEnv.LIVE,
        admin_secret_path=TEST_SECRET_PATH,
        database_plugin="postgres",
        database_url="postgresql://johndoe@example.com/santa",
        admin_pin=SecretStr(TEST_ADMIN_PIN),
        admin_mfa_secret=SecretStr(TEST_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr("m" * 48),
    )
    database = InMemoryDatabasePlugin()
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=database, admin_authenticator=auth)
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        data = {
            "submission_id": page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS],
            "expected_updated_at": "",
            "event_name": "Winter Exchange",
        }
        rejected = await client.post(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}", data=data)

        fresh_page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        data["submission_id"] = fresh_page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS]
        data["confirmed_environment"] = AppEnv.LIVE
        saved = await client.post(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}", data=data)

    assert rejected.status_code == HTTPStatus.BAD_REQUEST
    assert saved.status_code == HTTPStatus.OK


async def test_admin_settings_reports_validation_and_write_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid typed values and storage write errors stay explicit failures."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    database = _database(repo)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=database, admin_authenticator=auth)
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        invalid = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}",
            data={
                "submission_id": page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS],
                "expected_updated_at": "",
                "event_budget": "0",
            },
        )
        assert invalid.status_code == HTTPStatus.BAD_REQUEST

        fresh_page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}")
        monkeypatch.setattr(
            database.environment_settings,
            "write_environment_settings",
            AsyncMock(side_effect=ManifestStorageError("write failed")),
        )
        unavailable = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}",
            data={
                "submission_id": fresh_page.json()["submissions"][ADMIN_SUBROUTE_SETTINGS],
                "expected_updated_at": "",
                "event_name": "Winter Exchange",
            },
        )

    assert unavailable.status_code == HTTPStatus.SERVICE_UNAVAILABLE


async def test_active_draw_keeps_its_event_details_after_settings_change(tmp_path: Path) -> None:
    """Pages and emails keep the draw's own event details after the settings change."""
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
        settings=changed,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
    ) as client:
        index = await client.get(f"{API_PREFIX}{ROUTE_INDEX}")
        reveal = await client.post(
            f"{API_PREFIX}{ROUTE_REVEAL}",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        for page in (index, reveal):
            assert page.status_code == HTTPStatus.OK
            event_data = page.json()["event"]
            assert event_data == {
                "event_title": draw.event_title,
                "budget_label": draw.budget_label,
                "dispatch_date_label": draw.dispatch_date_label,
                "arrival_date_label": draw.arrival_date_label,
                "reveal_date_label": draw.reveal_date_label,
            }
            assert changed.event_title not in page.text
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        actions = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_ACTIONS_PAGE}")
        assert actions.status_code == HTTPStatus.OK
        assert actions.json()["event"]["event_title"] == draw.event_title
        assert actions.json()["event"]["reveal_date_label"] == draw.reveal_date_label
        archive = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
                "delivery_mode": EmailDeliveryMode.ZIP,
            },
        )
        assert archive.status_code == HTTPStatus.OK
        with zipfile.ZipFile(BytesIO(archive.content)) as files:
            email = BytesParser(policy=policy.default).parsebytes(files.read(files.namelist()[0]))
        assert draw.event_title in str(email["Subject"])
        body = email.get_body(preferencelist=("plain",))
        assert body is not None
        assert draw.dispatch_date_label in str(body.get_content())
        assert draw.reveal_date_label in str(body.get_content())
        assert changed.event_title == "Next season"


async def test_dashboard_reports_outlook_backlog_and_worker(tmp_path: Path) -> None:
    """The dashboard shows queued Outlook jobs per kind and when the worker last checked in."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings._runtime_environment = settings._runtime_environment.model_copy(
        update={"email_worker_plugin": EmailWorkerPlugin.OUTLOOK}
    )
    settings.google_script_webhook_url = ""
    settings.database_url = SecretStr(f"sqlite:///{(tmp_path / 'queue.db').as_posix()}")
    driver = InMemoryDriver()
    queue = driver.queue
    draw = bundle.manifest
    assert await queue.enqueue(draw, "p_001", RecoveryKind.PIN)
    assert await queue.enqueue(draw, "p_002", RecoveryKind.DISPATCH)
    assert await queue.enqueue(draw, "p_003", RecoveryKind.DISPATCH)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=repo),
        admin_authenticator=auth,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        initial = await client.get(ADMIN_API)
        assert initial.status_code == HTTPStatus.OK
        initial_data = initial.json()
        assert initial_data["queue_enabled"] is True
        assert initial_data["relay"] is False
        assert initial_data["queue"]["checked_at"] is None
        assert initial_data["queue"]["oldest_seconds"] is not None
        assert initial_data["queue"]["counts"][RecoveryKind.PIN] == {
            RecoveryState.PENDING: 1,
            RecoveryState.SENDING: 0,
            RecoveryState.SENT: 0,
            RecoveryState.FAILED: 0,
            RecoveryState.NEEDS_REVIEW: 0,
            RecoveryState.SKIPPED: 0,
        }
        assert initial_data["queue"]["counts"][RecoveryKind.DISPATCH] == {
            RecoveryState.PENDING: 2,
            RecoveryState.SENDING: 0,
            RecoveryState.SENT: 0,
            RecoveryState.FAILED: 0,
            RecoveryState.NEEDS_REVIEW: 0,
            RecoveryState.SKIPPED: 0,
        }
        await queue.check_in(draw)
        for job in await queue.pending(draw, retry_failed=False):
            if job.kind == RecoveryKind.DISPATCH:
                claim = await queue.claim(job, retry_failed=False)
                assert claim
                await queue.finish(claim, sent=job.giver_id == "p_002")
        response = await client.get(ADMIN_API)
        assert response.status_code == HTTPStatus.OK
        after_data = response.json()
        assert after_data["queue"]["checked_at"] is not None
        assert after_data["queue"]["oldest_seconds"] is not None
        assert after_data["queue"]["counts"][RecoveryKind.PIN] == {
            RecoveryState.PENDING: 1,
            RecoveryState.SENDING: 0,
            RecoveryState.SENT: 0,
            RecoveryState.FAILED: 0,
            RecoveryState.NEEDS_REVIEW: 0,
            RecoveryState.SKIPPED: 0,
        }
        assert after_data["queue"]["counts"][RecoveryKind.DISPATCH] == {
            RecoveryState.PENDING: 0,
            RecoveryState.SENDING: 0,
            RecoveryState.SENT: 1,
            RecoveryState.FAILED: 1,
            RecoveryState.NEEDS_REVIEW: 0,
            RecoveryState.SKIPPED: 0,
        }


async def test_admin_campaign_uses_injected_email_plugin(tmp_path: Path) -> None:
    """An injected EmailPlugin delivers organizer campaigns without monkey-patching."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    email = InMemoryEmailPlugin()
    app = create_app(
        settings=settings,
        database=_database(repo),
        email=email,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        response = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
                "delivery_mode": EmailDeliveryMode.WEBHOOK,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
    assert response.status_code == HTTPStatus.OK
    assert len(email.sent_batches) == 1
    assert len(email.sent_batches[0]) == len(bundle.manifest.entries)


async def test_dashboard_exposes_dynamic_worker_provider_contract(tmp_path: Path) -> None:
    """Overview and Email expose provider routing plus per-campaign queue progress."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.google_script_webhook_url = ""
    settings.google_script_secret = SecretStr("")
    settings.apply_environment_settings(
        EnvironmentSettings.from_app_settings(settings).model_copy(
            update={
                "email_worker_plugin": EmailWorkerPlugin.SMTP,
                "email_worker_checked_at": datetime.now(UTC),
            }
        )
    )
    database = _database(repo)
    await database.recovery_queue.enqueue_campaign(
        bundle.manifest,
        giver_ids=(bundle.manifest.entries[0].giver_id,),
        kind=EmailCampaignKind.INVITES,
    )
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        for route in (ADMIN_API, f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}"):
            response = await client.get(route)
            assert response.status_code == HTTPStatus.OK
            payload = response.json()
            assert payload["email_provider"] == "local_worker"
            assert payload["delivery_mode"] == EmailDeliveryMode.QUEUE
            assert payload["provider_label"] == "Queue for active worker (SMTP)"
            assert payload["provider_ready"] is True
            assert payload["provider_note"] is None
            assert payload["worker_checked_at"] is not None
            assert payload["worker_stale"] is False
            assert payload["automation_enabled"] is False
            assert payload["event_timezone"] == "UTC"
            assert payload["automation_timeline"] == []
            assert payload["campaign_labels"][EmailCampaignKind.EVENT_THANK_YOU] == (
                "Closing thank-you"
            )
            progress = payload["deliveries"][EmailCampaignKind.INVITES]["queued_count"]
            assert progress == 1
            assert payload["deliveries"][EmailCampaignKind.INVITES]["sending_count"] == 0
            assert payload["deliveries"][EmailCampaignKind.INVITES]["skipped_count"] == 0


async def test_admin_campaign_queues_intent_without_decryption_when_worker_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An active worker accepts campaign IDs without preparing or decrypting messages."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.google_script_webhook_url = ""
    settings.google_script_secret = SecretStr("")
    settings.apply_environment_settings(
        EnvironmentSettings.from_app_settings(settings).model_copy(
            update={
                "email_worker_plugin": EmailWorkerPlugin.SMTP,
                "email_worker_checked_at": datetime.now(UTC),
            }
        )
    )
    database = _database(repo)
    auth = AdminAuthenticator(settings=settings)
    prepare = AsyncMock(side_effect=AssertionError("queued mail must not be decrypted"))
    monkeypatch.setattr("backend.routes.admin.build_campaign_batch", prepare)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        response = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.INVITES,
                "delivery_mode": EmailDeliveryMode.QUEUE,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
    assert response.status_code == HTTPStatus.OK
    prepare.assert_not_awaited()
    jobs = await database.recovery_queue.ready_jobs(bundle.manifest, retry_failed=False)
    assert {(job.giver_id, job.kind) for job in jobs} == {
        (entry.giver_id, EmailCampaignKind.INVITES) for entry in bundle.manifest.entries
    }


async def test_admin_queues_grouped_thank_you_on_participant_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One grouped closing-email queue row uses an existing participant anchor."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.google_script_webhook_url = ""
    settings.google_script_secret = SecretStr("")
    settings.apply_environment_settings(
        EnvironmentSettings.from_app_settings(settings).model_copy(
            update={
                "email_worker_plugin": EmailWorkerPlugin.SMTP,
                "email_worker_checked_at": datetime.now(UTC),
            }
        )
    )
    database = _database(repo)
    auth = AdminAuthenticator(settings=settings)
    prepare = AsyncMock(side_effect=AssertionError("queued mail must not be rendered"))
    monkeypatch.setattr("backend.routes.admin.build_campaign_batch", prepare)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        response = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.EVENT_THANK_YOU,
                "delivery_mode": EmailDeliveryMode.QUEUE,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )

    assert response.status_code == HTTPStatus.OK
    prepare.assert_not_awaited()
    jobs = await database.recovery_queue.ready_jobs(bundle.manifest, retry_failed=False)
    assert {(job.giver_id, job.kind) for job in jobs} == {
        (bundle.manifest.entries[0].giver_id, EmailCampaignKind.EVENT_THANK_YOU)
    }


async def test_admin_queues_stale_safe_campaign_retry(tmp_path: Path) -> None:
    """Queued retry requeues only failed recipients and refuses an old concurrency token."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.google_script_webhook_url = ""
    settings.google_script_secret = SecretStr("")
    settings.apply_environment_settings(
        EnvironmentSettings.from_app_settings(settings).model_copy(
            update={
                "email_worker_plugin": EmailWorkerPlugin.SMTP,
                "email_worker_checked_at": datetime.now(UTC),
            }
        )
    )
    database = _database(repo)
    await database.recovery_queue.enqueue_campaign(
        bundle.manifest,
        giver_ids=tuple(entry.giver_id for entry in bundle.manifest.entries),
        kind=EmailCampaignKind.INVITES,
    )
    jobs = await database.recovery_queue.ready_jobs(bundle.manifest, retry_failed=False)
    first = await database.recovery_queue.claim(jobs[0], retry_failed=False)
    assert first is not None
    await database.recovery_queue.finish(first, sent=False)
    retry_at = await database.recovery_queue.campaign_retry_at(
        bundle.manifest, EmailCampaignKind.INVITES
    )
    assert retry_at is not None
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        stale = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.INVITES,
                "delivery_mode": EmailDeliveryMode.QUEUE,
                "draw_id": bundle.manifest.draw_id,
                "retry_at": (retry_at - timedelta(seconds=1)).isoformat(),
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
        retried = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.INVITES,
                "delivery_mode": EmailDeliveryMode.QUEUE,
                "draw_id": bundle.manifest.draw_id,
                "retry_at": retry_at.isoformat(),
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
    assert stale.status_code == HTTPStatus.CONFLICT
    assert retried.status_code == HTTPStatus.OK
    ready = await database.recovery_queue.ready_jobs(bundle.manifest, retry_failed=False)
    assert jobs[0].giver_id in {job.giver_id for job in ready}
    assert (
        await database.recovery_queue.failed_campaign_targets(
            bundle.manifest, EmailCampaignKind.INVITES
        )
        == ()
    )


async def test_admin_queue_accepts_without_consumer_and_keeps_zip_available(
    tmp_path: Path,
) -> None:
    """A durable queue accepts work before any consumer and ZIP drafts remain available."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    settings.google_script_webhook_url = ""
    settings.google_script_secret = SecretStr("")
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        queue_response = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.INVITES,
                "delivery_mode": EmailDeliveryMode.QUEUE,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
        zip_response = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.INVITES,
                "delivery_mode": EmailDeliveryMode.ZIP,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
    assert queue_response.status_code == HTTPStatus.OK
    assert zip_response.status_code == HTTPStatus.OK
    assert zip_response.headers["content-type"].startswith("application/zip")


async def test_admin_queue_accepts_registered_offline_worker(tmp_path: Path) -> None:
    """A registered worker accepts durable campaigns without a current heartbeat."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.google_script_webhook_url = ""
    settings.google_script_secret = SecretStr("")
    database = _database(repo)
    worker_row = EnvironmentSettings.from_app_settings(settings).model_copy(
        update={"email_worker_plugin": EmailWorkerPlugin.SMTP, "email_worker_checked_at": None}
    )
    await database.environment_settings.write_environment_settings(worker_row)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        response = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.INVITES,
                "delivery_mode": EmailDeliveryMode.QUEUE,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
    assert response.status_code == HTTPStatus.OK
    jobs = await database.recovery_queue.ready_jobs(bundle.manifest, retry_failed=False)
    assert {job.giver_id for job in jobs} == {entry.giver_id for entry in bundle.manifest.entries}


async def test_apps_script_consumer_claims_and_settles_queued_mail(tmp_path: Path) -> None:
    """Apps Script authenticates, renders a leased job and confirms its send outcome."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    database = _database(repo)
    giver_id = bundle.manifest.entries[0].giver_id
    await database.recovery_queue.enqueue_campaign(
        bundle.manifest,
        giver_ids=(giver_id,),
        kind=EmailCampaignKind.DISPATCH_REQUEST,
    )
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    headers = {EMAIL_CONSUMER_AUTH_HEADER: settings.google_script_secret.get_secret_value()}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL
    ) as client:
        denied = await client.post(
            f"{API_PREFIX}{ROUTE_EMAIL_CONSUMER_CLAIM}",
            headers={EMAIL_CONSUMER_AUTH_HEADER: "wrong-secret"},
        )
        claimed = await client.post(f"{API_PREFIX}{ROUTE_EMAIL_CONSUMER_CLAIM}", headers=headers)
        assert denied.status_code == HTTPStatus.UNAUTHORIZED
        assert claimed.status_code == HTTPStatus.OK
        jobs = claimed.json()["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["message"]["to"] == bundle.manifest.entries[0].giver_email
        finished = await client.post(
            f"{API_PREFIX}{ROUTE_EMAIL_CONSUMER_FINISH}",
            headers=headers,
            json={"settlement_receipt": jobs[0]["settlement_receipt"], "sent": True},
        )
    assert finished.status_code == HTTPStatus.OK
    assert finished.json()["state"] == RecoveryState.SENT
    stored = await repo.fetch_manifest()
    assert stored is not None
    assert stored.entries[0].dispatch_request is not None
    assert await database.recovery_queue.ready_jobs(stored, retry_failed=False) == []


async def test_apps_script_consumer_persists_one_time_pin_link(tmp_path: Path) -> None:
    """A queued PIN link remains consumable after the Apps Script send is settled."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.portal_base_url = "https://santa.example.com"
    database = _database(repo)
    giver = bundle.manifest.entries[0]
    await database.recovery_queue.enqueue(bundle.manifest, giver.giver_id, RecoveryKind.PIN)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    headers = {EMAIL_CONSUMER_AUTH_HEADER: settings.google_script_secret.get_secret_value()}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL
    ) as client:
        claimed = await client.post(f"{API_PREFIX}{ROUTE_EMAIL_CONSUMER_CLAIM}", headers=headers)
        job = claimed.json()["jobs"][0]
        finished = await client.post(
            f"{API_PREFIX}{ROUTE_EMAIL_CONSUMER_FINISH}",
            headers=headers,
            json={"settlement_receipt": job["settlement_receipt"], "sent": True},
        )
        assert finished.status_code == HTTPStatus.OK
        email_link = urlsplit(
            next(word for word in job["message"]["plain_body"].split() if word.startswith("https:"))
        )
        first = await client.post(
            f"{API_PREFIX}{ROUTE_RECOVER_PIN}",
            data={"token": email_link.fragment},
            headers={"Origin": BASE_URL, "X-Requested-With": "XMLHttpRequest"},
        )
        replay = await client.post(
            f"{API_PREFIX}{ROUTE_RECOVER_PIN}",
            data={"token": email_link.fragment},
            headers={"Origin": BASE_URL, "X-Requested-With": "XMLHttpRequest"},
        )
    assert first.status_code == HTTPStatus.OK
    assert first.json()["pin"] == bundle.pins_by_giver_id[giver.giver_id]
    assert replay.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize("review_action", [EmailReviewAction.MARK_SENT, EmailReviewAction.RETRY])
async def test_admin_resolves_uncertain_campaign(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    review_action: EmailReviewAction,
) -> None:
    """Organizer review decisions settle uncertain mail and return to the Email page."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    now = 100
    monkeypatch.setattr("backend.tests.fakes.time.time", lambda: now)
    database = _database(repo)
    giver = bundle.manifest.entries[0]
    assert (
        await database.recovery_queue.enqueue_campaign(
            bundle.manifest,
            giver_ids=(giver.giver_id,),
            kind=EmailCampaignKind.DISPATCH_REQUEST,
        )
        == 1
    )
    job = (await database.recovery_queue.ready_jobs(bundle.manifest, retry_failed=False))[0]
    assert await database.recovery_queue.claim(job, retry_failed=False) is not None
    now += 301
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        email_page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}")
        assert email_page.status_code == HTTPStatus.OK
        assert email_page.json()["queue"]["reviews"] == [
            {
                "giver_id": giver.giver_id,
                "kind": EmailCampaignKind.DISPATCH_REQUEST,
                "draw_id": bundle.manifest.draw_id,
            }
        ]
        reviewed = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_REVIEW}",
            data={
                "giver_id": giver.giver_id,
                "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
                "draw_id": bundle.manifest.draw_id,
                "review_action": review_action,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_REVIEW),
            },
        )
        assert reviewed.status_code == HTTPStatus.OK
        assert reviewed.json() == {"destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_EMAIL_PAGE}"}
        email_page = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}")
        assert email_page.status_code == HTTPStatus.OK
        assert email_page.json()["message"]
    assert await database.recovery_queue.review_jobs(bundle.manifest) == []
    stored = await repo.fetch_manifest()
    assert stored is not None
    if review_action == EmailReviewAction.MARK_SENT:
        assert stored.entries[0].dispatch_request is not None
    else:
        assert stored.entries[0].dispatch_request is None
        ready = await database.recovery_queue.ready_jobs(stored, retry_failed=False)
        assert any(item.giver_id == giver.giver_id for item in ready)


async def test_admin_partial_campaign_and_manual_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partly failed campaign can retry only the failures and then be marked sent by hand."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.test_safe_recipient_override = ""
    auth = AdminAuthenticator(settings=settings)
    email = InMemoryEmailPlugin(failed_indexes=[1])
    app = create_app(
        settings=settings,
        database=_database(repo),
        email=email,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        url = f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}"
        kind = EmailCampaignKind.DISPATCH_REQUEST
        data = {
            "email_kind": kind.value,
            "delivery_mode": EmailDeliveryMode.WEBHOOK,
            "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
        }
        partial = await client.post(url, data=data)
        assert partial.status_code == HTTPStatus.BAD_GATEWAY
        assert "Sent 2. Failed 1." in partial.json()["detail"]
        email_state = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}")
        assert email_state.json()["deliveries"][kind.value]["failed"] == ["p_002"]
        draw = await repo.refresh_if_clean()
        assert draw is not None
        assert draw.deliveries[kind].failed == ("p_002",)
        assert [bool(entry.dispatch_request) for entry in draw.entries] == [True, False, True]
        retry = {
            **data,
            "retry_at": draw.deliveries[kind].recorded_at,
            "draw_id": draw.draw_id,
            "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
        }
        retry_ok = await client.post(url, data=retry)
        assert retry_ok.status_code == HTTPStatus.OK
        assert retry_ok.json() == {"destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_EMAIL_PAGE}"}
        retry["submission_id"] = await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION)
        assert (await client.post(url, data=retry)).status_code == HTTPStatus.CONFLICT
        assert len(email.sent_batches) == 2
        assert [message.to for message in email.sent_batches[-1]] == [
            bundle.manifest.entries[1].giver_email
        ]
        confirm = f"{ADMIN_API}{ADMIN_SUBROUTE_CONFIRM_FALLBACK}"
        manual = {
            "giver_id": "p_002",
            "draw_id": draw.draw_id,
            "confirmed": "yes",
            "submission_id": await _submission_id(client, ADMIN_SUBROUTE_CONFIRM_FALLBACK),
        }
        manual_ok = await client.post(confirm, data=manual)
        assert manual_ok.status_code == HTTPStatus.OK
        assert manual_ok.json() == {
            "destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_ACTIONS_PAGE}"
        }
        updated = await repo.refresh_if_clean()
        assert updated is not None
        assert updated.entries[1].status == ParticipantStatus.FALLBACK_SENT
        assert updated.entries[0].status == ParticipantStatus.PENDING
        manual["submission_id"] = await _submission_id(client, ADMIN_SUBROUTE_CONFIRM_FALLBACK)
        assert (await client.post(confirm, data=manual)).status_code == HTTPStatus.CONFLICT


async def test_dispatch_aside_opens_only_after_confirmed_admin_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Givers see the dispatch panel only after the admin's mail send is confirmed."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    email = InMemoryEmailPlugin(failed_indexes=[0, 1, 2])
    app = create_app(
        settings=settings,
        database=_database(repo),
        email=email,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    pin = bundle.pins_by_giver_id["p_001"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
    ) as client:

        async def participant() -> dict[str, Any]:
            """Reveal as the first giver and return the response data."""
            response = await client.post(
                f"{API_PREFIX}{ROUTE_REVEAL}",
                data={"giver_id": "p_001", "pin": pin},
            )
            assert response.status_code == HTTPStatus.OK
            payload: dict[str, Any] = response.json()
            assert payload["recipient"]["name"]
            return payload

        before = await participant()
        assert before["dispatch_visible"] is False
        assert before["dispatch_request"] is None
        blocked = await client.post(
            f"{API_PREFIX}{ROUTE_DISPATCH_STATUS}",
            data={"giver_id": "p_001", "pin": pin, "dispatched": DispatchAnswer.YES},
        )
        assert blocked.status_code == HTTPStatus.FORBIDDEN

        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        url = f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}"
        data: dict[str, str] = {
            "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
            "delivery_mode": EmailDeliveryMode.WEBHOOK,
        }
        archive = await client.post(url, data={**data, "delivery_mode": EmailDeliveryMode.ZIP})
        assert archive.status_code == HTTPStatus.OK
        assert (await participant())["dispatch_visible"] is False

        data["submission_id"] = await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION)
        assert (await client.post(url, data=data)).status_code == HTTPStatus.BAD_GATEWAY
        assert (await participant())["dispatch_visible"] is False

        email.failed_indexes = ()
        data["submission_id"] = await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION)
        sent = await client.post(url, data=data)
        assert sent.status_code == HTTPStatus.OK
        assert sent.json() == {"destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_EMAIL_PAGE}"}

        after = await participant()
        assert after["dispatch_visible"] is True
        assert after["event"]["dispatch_date_label"] == bundle.manifest.dispatch_date_label
        assert after["dispatch_request"]["arrival_date_label"] == bundle.manifest.reveal_date_label
        allowed = await client.post(
            f"{API_PREFIX}{ROUTE_DISPATCH_STATUS}",
            data={"giver_id": "p_001", "pin": pin, "dispatched": DispatchAnswer.YES},
        )
        assert allowed.status_code == HTTPStatus.OK
        assert allowed.json()["dispatched"] is True


async def test_dispatch_delivery_storage_failure_reports_sent_without_opening_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If saving fails after mail is sent, the admin is told it was sent and no panel opens."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    email = InMemoryEmailPlugin()
    app = create_app(
        settings=settings,
        database=_database(repo),
        email=email,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    storage_err = ManifestStorageError("internal storage details", retryable=False)
    monkeypatch.setattr(repo._store, "record_campaign_result", AsyncMock(side_effect=storage_err))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        result = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
                "delivery_mode": EmailDeliveryMode.WEBHOOK,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
        assert result.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "Mail sent" in result.json()["detail"]
        assert "internal storage details" not in result.text
        assert len(email.sent_batches) == 1
    current = await repo.fetch_manifest()
    assert current is not None
    assert all(entry.dispatch_request is None for entry in current.entries)


async def test_receipt_campaign_gate_dashboard_and_unreceived_export(tmp_path: Path) -> None:
    """Receipt campaigns gate early sends, then report and export independent answers."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    authenticator = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, authenticator.sessions.create_session_token())
        for kind in (EmailCampaignKind.RECEIPT_REQUEST, EmailCampaignKind.RECEIPT_REMINDERS):
            blocked = await client.post(
                f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
                data={
                    "email_kind": kind,
                    "delivery_mode": EmailDeliveryMode.ZIP,
                    "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
                },
            )
            assert blocked.status_code == HTTPStatus.CONFLICT
            assert "1 dispatched gifts" in blocked.json()["detail"]

        forced = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            data={
                "email_kind": EmailCampaignKind.RECEIPT_REQUEST,
                "delivery_mode": EmailDeliveryMode.ZIP,
                "force_early": "true",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
        assert forced.status_code == HTTPStatus.OK
        unchanged = await repo.fetch_manifest()
        assert unchanged is not None
        assert all(entry.receipt_request is None for entry in unchanged.entries)

        await repo.record_receipt_status("p_001", received=True, updated_at_iso="receipt-yes")
        await repo.record_receipt_status("p_002", received=False, updated_at_iso="receipt-no")
        dash = await client.get(ADMIN_API)
        assert dash.status_code == HTTPStatus.OK
        data = dash.json()
        assert data["receipt_min_dispatched_percent"] == 30
        assert data["receipt_required_dispatched"] == 1
        assert data["counts"]["received_yes_count"] == 1
        assert data["counts"]["received_no_count"] == 1
        assert data["counts"]["not_received_count"] == 2
        assert [entry["received"] for entry in data["entries"]] == [True, False, None]

        export = await client.get(f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED}")
        assert export.status_code == HTTPStatus.OK
        rows = _xlsx_rows(export.content)
        assert rows[0][4] == "Gift Received"
        assert [row[0] for row in rows[1:]] == ["p_002", "p_003"]
        assert [row[4] for row in rows[1:]] == [
            DispatchExportLabel.NO,
            DispatchExportLabel.UNANSWERED,
        ]

    assert bundle.manifest.draw_id == unchanged.draw_id


@pytest.mark.parametrize("from_email", [False, True])
async def test_dispatch_dashboard_and_undispatched_export(tmp_path: Path, from_email: bool) -> None:
    """Dispatch answers show in dashboard counts and the not-dispatched export."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    recorded_iso = "2026-12-15T14:12:57.300658+00:00"
    await repo.record_reveal("p_001", recorded_iso)
    authenticator = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
    ) as client:
        drafts: dict[str, bytes] = {}
        if from_email:
            client.cookies.set(
                ADMIN_SESSION_COOKIE_NAME, authenticator.sessions.create_session_token()
            )
            email = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}")
            assert email.status_code == HTTPStatus.OK
            assert ADMIN_SUBROUTE_EMAIL_ACTION in email.json()["submissions"]
            archive = await client.post(
                f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
                data={
                    "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
                    "delivery_mode": EmailDeliveryMode.ZIP,
                },
            )
            assert archive.status_code == HTTPStatus.OK
            client.cookies.clear()
            with zipfile.ZipFile(BytesIO(archive.content)) as files:
                drafts = {name: files.read(name) for name in files.namelist()}
            assert len(drafts) == len(bundle.manifest.entries)
            await repo.mark_dispatch_requested(
                draw_id=bundle.manifest.draw_id,
                giver_ids=tuple(entry.giver_id for entry in bundle.manifest.entries),
                arrival_date_label=settings.target_arrival(),
            )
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
            lines = str(body.get_content()).splitlines()
            link = urlsplit(
                next(
                    line.removeprefix("Review and confirm: ")
                    for line in lines
                    if line.startswith("Review and confirm: ")
                )
            )
            assert link.path == ROUTE_CHECK_IN_EMAIL
            assert not link.query
            api_link_path = f"{API_PREFIX}{link.path}"
            assert (await client.get(api_link_path)).status_code == HTTPStatus.OK
            data = {"check_in_token": link.fragment}
            preview = await client.post(api_link_path, data=data)
            assert preview.status_code == HTTPStatus.OK
            assert preview.json()["purposes"] == [CheckInPurpose.DISPATCH]
            response = await client.post(
                api_link_path,
                data={
                    **data,
                    "check_in_purpose": CheckInPurpose.DISPATCH,
                    "answer": DispatchAnswer.YES if dispatched else DispatchAnswer.NO,
                    "confirm": "1",
                },
            )
            assert response.status_code == HTTPStatus.OK
            assert "Thank you" in response.json()["message"]
        export_url = f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED}"
        assert (await client.get(export_url)).status_code == HTTPStatus.UNAUTHORIZED
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, authenticator.sessions.create_session_token())
        dashboard = await client.get(ADMIN_API)
        assert dashboard.status_code == HTTPStatus.OK
        dash_data = dashboard.json()
        assert dash_data["counts"]["dispatched_yes_count"] == 1
        assert dash_data["counts"]["dispatched_no_count"] == 1
        assert dash_data["counts"]["not_dispatched_count"] == 2
        assert [row["dispatched"] for row in dash_data["entries"]] == [True, False, None]
        assert dash_data["entries"][0]["first_revealed_at"] == recorded_iso
        response = await client.get(export_url)
        assert response.status_code == HTTPStatus.OK
        workbook = openpyxl.load_workbook(BytesIO(response.content), read_only=True)
        try:
            worksheet = workbook.active
            assert worksheet is not None
            rows = list(worksheet.values)
        finally:
            workbook.close()
        assert [row[0] for row in rows[1:]] == ["p_002", "p_003"]
        assert [row[4] for row in rows[1:]] == [
            DispatchExportLabel.NO,
            DispatchExportLabel.UNANSWERED,
        ]


async def test_stealth_admin_returns_404_on_all_unconfigured_paths(tmp_path: Path) -> None:
    """Requests to /admin, /login, or partial secret paths must return 404 Not Found."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as client:
        for wrong_path in (
            "/admin",
            "/api/admin",
            "/login",
            "/superuser",
            "/reveal_yourself",
            "/reveal_yourself/admin",
            f"/admin{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}",
        ):
            resp = await client.get(wrong_path)
            assert resp.status_code == HTTPStatus.NOT_FOUND


async def test_admin_pin_and_totp_mfa_auth_cookie_and_anti_replay(tmp_path: Path) -> None:
    """Require both constant-time PIN and TOTP MFA, enforce TOTP anti-replay, and sign cookies."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    fixed_ts = 1_765_440_000.0
    authenticator = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )
    totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as client:
        unauth = await client.get(ADMIN_API)
        assert unauth.status_code == HTTPStatus.UNAUTHORIZED
        assert unauth.json() == {"detail": "Unauthorized", "renewable": False}
        assert bundle.manifest.manifest_hash not in unauth.text
        assert "johndoe" not in unauth.text

        bad_pin = await client.post(
            ADMIN_API,
            data={"admin_pin": "WrongPin!", "totp_code": totp_code},
        )
        assert bad_pin.status_code == HTTPStatus.UNAUTHORIZED
        assert bad_pin.json()["detail"]
        assert bad_pin.json()["renewable"] is False
        assert ADMIN_SESSION_COOKIE_NAME not in bad_pin.headers.get("set-cookie", "")
        assert TEST_ADMIN_PIN not in bad_pin.text

        bad_totp = await client.post(
            ADMIN_API,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": "000000"},
        )
        assert bad_totp.status_code == HTTPStatus.UNAUTHORIZED

        ok_login = await client.post(
            ADMIN_API,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
        )
        assert ok_login.status_code == HTTPStatus.OK
        assert ok_login.json() == {"destination": TEST_SECRET_PATH}
        set_cookie_hdr = ok_login.headers.get("set-cookie", "")
        assert ADMIN_SESSION_COOKIE_NAME in set_cookie_hdr
        assert "HttpOnly" in set_cookie_hdr
        assert "samesite=strict" in set_cookie_hdr.lower()
        assert f"Max-Age={ADMIN_SESSION_MAX_AGE_SECONDS}" in set_cookie_hdr
        assert f"Path={TEST_SECRET_PATH}" in set_cookie_hdr

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers=API_HEADERS,
        ) as second_client:
            replay_attempt = await second_client.post(
                ADMIN_API,
                data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
            )
            assert replay_attempt.status_code == HTTPStatus.UNAUTHORIZED


def test_admin_session_manager_rejects_expired_tampered_or_restarted_tokens() -> None:
    """Verify TimestampSigner enforces integrity, max_age=3600, and server restart."""
    manager_boot_1 = AdminSessionManager(secret_key="k" * 48, max_age_seconds=3600)
    token = manager_boot_1.create_session_token()
    assert manager_boot_1.verify_session_token(token) is True
    assert manager_boot_1.verify_session_token(token + "tamper") is False
    assert manager_boot_1.verify_session_token("") is False

    manager_boot_2 = AdminSessionManager(secret_key="k" * 48, max_age_seconds=3600)
    assert manager_boot_2.verify_session_token(token) is False


async def test_failed_admin_actions_keep_the_originating_page(tmp_path: Path) -> None:
    """A failed admin action returns an error, burns its id and leaves the page unchanged."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    cases: list[tuple[str, str, dict[str, str], HTTPStatus]] = [
        (ADMIN_SUBROUTE_SETUP_PAGE, ADMIN_SUBROUTE_INIT_DRAW, {}, HTTPStatus.BAD_REQUEST),
        (
            ADMIN_SUBROUTE_SETUP_PAGE,
            ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
            {},
            HTTPStatus.BAD_REQUEST,
        ),
        (
            ADMIN_SUBROUTE_SETUP_PAGE,
            ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
            {"action": "unknown"},
            HTTPStatus.BAD_REQUEST,
        ),
        (
            ADMIN_SUBROUTE_ACTIONS_PAGE,
            ADMIN_SUBROUTE_RESET_STATUS,
            {"reset_scope": ResetScope.SINGLE, "giver_id": "unknown"},
            HTTPStatus.BAD_REQUEST,
        ),
        (
            ADMIN_SUBROUTE_ACTIONS_PAGE,
            ADMIN_SUBROUTE_CONFIRM_FALLBACK,
            {"draw_id": bundle.manifest.draw_id, "giver_id": "p_001"},
            HTTPStatus.CONFLICT,
        ),
        (
            ADMIN_SUBROUTE_EMAIL_PAGE,
            ADMIN_SUBROUTE_EMAIL_ACTION,
            {
                "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
                "delivery_mode": EmailDeliveryMode.WEBHOOK,
            },
            HTTPStatus.CONFLICT,
        ),
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        for page, action, data, status in cases:
            identifier = await _submission_id(client, action)
            response = await client.post(
                f"{ADMIN_API}{action}", data={**data, "submission_id": identifier}
            )
            assert response.status_code == status, action
            assert response.json()["detail"], action
            assert response.json()["renewable"] is False, action
            assert identifier not in response.text
            replayed = await client.post(
                f"{ADMIN_API}{action}", data={**data, "submission_id": identifier}
            )
            assert replayed.status_code == HTTPStatus.CONFLICT
            assert "already submitted or expired" in replayed.json()["detail"]
            refreshed = await client.get(f"{ADMIN_API}{page}")
            assert refreshed.status_code == HTTPStatus.OK
            assert refreshed.json()["message"] is None
            assert refreshed.json()["submissions"][action] != identifier
    assert await repo.refresh_if_clean() == bundle.manifest


async def test_campaign_queue_redirect_and_repeated_submission(tmp_path: Path) -> None:
    """A campaign queues, redirects and rejects a repeated form submission."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        url = f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}"
        submission_id = await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION)
        cross_origin = await client.post(
            url,
            data={"submission_id": submission_id},
            headers={"Origin": "https://evil.invalid", "X-Requested-With": "XMLHttpRequest"},
        )
        assert cross_origin.status_code == HTTPStatus.FORBIDDEN
        missing_xhr = await client.post(
            url,
            data={"submission_id": submission_id},
            headers={"Origin": BASE_URL, "X-Requested-With": ""},
        )
        assert missing_xhr.status_code == HTTPStatus.FORBIDDEN
        wrong_action = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_RESET_STATUS}",
            data={
                "reset_scope": ResetScope.ALL,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_TOGGLE_REGISTRATION),
            },
        )
        assert wrong_action.status_code == HTTPStatus.CONFLICT

        data = {
            "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
            "delivery_mode": EmailDeliveryMode.QUEUE,
            "submission_id": submission_id,
        }
        result = await client.post(url, data=data)
        assert result.status_code == HTTPStatus.OK
        assert result.json() == {"destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_EMAIL_PAGE}"}
        email_url = f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}"
        page = await client.get(email_url)
        assert page.status_code == HTTPStatus.OK
        assert "Queued 3" in (page.json()["message"] or "")
        assert (await client.get(email_url)).json()["message"] is None
        assert (await client.post(url, data=data)).status_code == HTTPStatus.CONFLICT


async def test_reset_requires_explicit_scope_and_valid_target(tmp_path: Path) -> None:
    """Reset requests with a bad scope or target are refused and change nothing."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=_database(repo), admin_authenticator=auth)
    before = await repo.mark_fallback_sent(["p_002", "p_003"], "2026-12-13T11:00:00+00:00")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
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
            data["submission_id"] = await _submission_id(client, ADMIN_SUBROUTE_RESET_STATUS)
            response = await client.post(f"{ADMIN_API}{ADMIN_SUBROUTE_RESET_STATUS}", data=data)
            assert response.status_code == HTTPStatus.BAD_REQUEST
            assert await repo.refresh_if_clean() == before


async def test_public_registration_does_not_extend_admin_idle_timeout(tmp_path: Path) -> None:
    """Public page traffic does not keep an idle admin session alive."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    assert settings.admin_session_idle_seconds == 15 * 60
    settings.admin_session_idle_seconds = 60
    now = 1_765_460_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: now)
    app = create_app(settings=settings, database=_database(repo), admin_authenticator=auth)
    setup = f"{ADMIN_API}{ADMIN_SUBROUTE_SETUP_PAGE}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL, headers=API_HEADERS
    ) as client:
        login = await client.post(
            ADMIN_API,
            data={
                "admin_pin": TEST_ADMIN_PIN,
                "totp_code": pyotp.TOTP(TEST_MFA_SECRET).at(int(now)),
            },
        )
        assert login.status_code == HTTPStatus.OK
        assert login.json() == {"destination": TEST_SECRET_PATH}
        now += 45
        active = await client.get(setup)
        assert active.status_code == HTTPStatus.OK
        assert int(active.headers["X-Session-Seconds"]) == 60
        now += 45
        assert (await client.get(f"{API_PREFIX}{ROUTE_REGISTER}")).status_code == HTTPStatus.OK
        now += 15
        expired = await client.get(setup)
        assert expired.status_code == HTTPStatus.UNAUTHORIZED
        assert expired.json() == {"detail": "Unauthorized", "renewable": False}
        assert "X-Session-Seconds" not in expired.headers
        root_expired = await client.get(ADMIN_API)
        assert root_expired.status_code == HTTPStatus.UNAUTHORIZED
        assert ADMIN_SESSION_COOKIE_NAME in root_expired.headers.get("set-cookie", "")


async def test_expired_admin_browser_actions_return_to_login_without_repeating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an expired session every admin action gets 401 and nothing is run or changed."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    now = 1_765_460_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: now)
    app = create_app(settings=settings, database=_database(repo), admin_authenticator=auth)
    relay = AsyncMock()
    monkeypatch.setattr("backend.services.mailer.dispatch_messages_via_google_script", relay)
    before = await repo.fetch_manifest()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        send_id = await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION)
        toggle_id = await _submission_id(client, ADMIN_SUBROUTE_TOGGLE_REGISTRATION)
        now += settings.admin_session_idle_seconds + 1
        cases: list[tuple[str, str, dict[str, str]]] = [
            (
                "POST",
                f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
                {"delivery_mode": EmailDeliveryMode.WEBHOOK, "submission_id": send_id},
            ),
            (
                "POST",
                f"{ADMIN_API}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}",
                {"action": RegistrationAction.OPEN, "submission_id": toggle_id},
            ),
            ("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW}", {}),
            ("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}", {}),
            ("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_RESET_STATUS}", {"reset_scope": ResetScope.ALL}),
            (
                "POST",
                f"{ADMIN_API}{ADMIN_SUBROUTE_CONFIRM_FALLBACK}",
                {"draw_id": "test", "giver_id": "p_001"},
            ),
            ("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRING_EDITOR}", {}),
            ("GET", f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS}", {}),
            ("GET", f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE}", {}),
            ("GET", f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}", {}),
            ("GET", f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED}", {}),
            ("GET", f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}", {}),
        ]
        for method, url, data in cases:
            response = await client.request(method, url, data=data)
            assert response.status_code == HTTPStatus.UNAUTHORIZED, url
            assert response.json() == {"detail": "Unauthorized", "renewable": False}
    relay.assert_not_awaited()
    assert await repo.refresh_if_clean() == before
    assert not await repo.is_registration_open()


def test_admin_activity_does_not_extend_absolute_lifetime() -> None:
    """An admin session token stops working at its maximum age, however active it is."""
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
    """Reloading the admin API keeps session active, while restarting the app invalidates it."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    fixed_ts = 1_765_460_000.0
    auth_boot_1 = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app1 = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth_boot_1,
        pbkdf2_iterations=1_000,
    )
    totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app1),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as client:
        login_resp = await client.post(
            ADMIN_API,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
        )
        assert login_resp.status_code == HTTPStatus.OK
        assert login_resp.json() == {"destination": TEST_SECRET_PATH}
        session_cookie = client.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert session_cookie is not None

        for _ in range(2):
            reload_resp = await client.get(ADMIN_API)
            assert reload_resp.status_code == HTTPStatus.OK
            assert reload_resp.json()["draw_id"] == bundle.manifest.draw_id
            assert int(reload_resp.headers["X-Session-Seconds"]) > 0

    app2 = create_app(
        settings=settings,
        database=_database(repo),
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2),
        base_url=BASE_URL,
        headers=API_HEADERS,
        cookies={ADMIN_SESSION_COOKIE_NAME: session_cookie},
    ) as client_after_restart:
        after_restart_resp = await client_after_restart.get(ADMIN_API)
        assert after_restart_resp.status_code == HTTPStatus.UNAUTHORIZED
        assert after_restart_resp.json() == {"detail": "Unauthorized", "renewable": False}
        assert ADMIN_SESSION_COOKIE_NAME in after_restart_resp.headers.get("set-cookie", "")

        dl_after_restart = await client_after_restart.get(
            f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}",
        )
        assert dl_after_restart.status_code == HTTPStatus.UNAUTHORIZED


async def test_admin_login_rate_limiting_blocks_brute_force(tmp_path: Path) -> None:
    """Exceeding 5 failed admin login attempts returns 429, even for valid credentials."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    fixed_ts = 1_765_470_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as client:
        for _ in range(ADMIN_RATE_LIMIT_MAX_ATTEMPTS):
            resp = await client.post(
                ADMIN_API,
                data={"admin_pin": "WrongPin", "totp_code": "123456"},
            )
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

        locked_resp = await client.post(
            ADMIN_API,
            data={
                "admin_pin": TEST_ADMIN_PIN,
                "totp_code": pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts)),
            },
        )
        assert locked_resp.status_code == HTTPStatus.TOO_MANY_REQUESTS
        assert locked_resp.json()["detail"]
        assert locked_resp.json()["renewable"] is False
        assert ADMIN_SESSION_COOKIE_NAME not in locked_resp.headers.get("set-cookie", "")
        assert (await client.get(ADMIN_API)).status_code == HTTPStatus.UNAUTHORIZED


async def test_admin_dashboard_zk_proof_zero_spoilers_and_xlsx_download(tmp_path: Path) -> None:
    """Dashboard returns live stats + ZK proof without spoilers and exports unrevealed .xlsx."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    await repo.record_reveal("p_001", "2026-12-11T10:00:00+00:00")
    await repo.mark_fallback_sent(["p_003"], "2026-12-11T12:00:00+00:00")

    fixed_ts = 1_765_441_800.0
    authenticator = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )
    unrevealed_download_url = f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}"
    logout_url = f"{ADMIN_API}{ADMIN_SUBROUTE_LOGOUT}"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as client:
        unauth_dl = await client.get(unrevealed_download_url)
        assert unauth_dl.status_code == HTTPStatus.UNAUTHORIZED

        totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))
        login_resp = await client.post(
            ADMIN_API,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
        )
        assert login_resp.status_code == HTTPStatus.OK
        assert login_resp.json() == {"destination": TEST_SECRET_PATH}

        dash_resp = await client.get(ADMIN_API)
        assert dash_resp.status_code == HTTPStatus.OK
        dash_data = dash_resp.json()

        assert dash_data["manifest_hash"] == bundle.manifest.manifest_hash
        assert dash_data["integrity_ok"] is True
        assert dash_data["proof"]["single_cycle_verified"] is True
        assert dash_data["proof"]["cycle_length"] == 3
        assert dash_data["counts"]["revealed_count"] == 1
        assert dash_data["counts"]["pending_count"] == 1
        assert dash_data["counts"]["fallback_count"] == 1
        assert [row["status"] for row in dash_data["entries"]] == [
            ParticipantStatus.REVEALED,
            ParticipantStatus.PENDING,
            ParticipantStatus.FALLBACK_SENT,
        ]

        assert "101 Secret Recipient Lane" not in dash_resp.text
        assert "202 Confidential Blvd" not in dash_resp.text
        assert "9876543210" not in dash_resp.text
        assert "encrypted_blob" not in dash_resp.text

        dl_resp = await client.get(unrevealed_download_url)
        assert dl_resp.status_code == HTTPStatus.OK
        assert dl_resp.headers["content-type"] == XLSX_CONTENT_TYPE
        assert "attachment;" in dl_resp.headers.get("content-disposition", "")

        out_xlsx = tmp_path / "downloaded_unrevealed.xlsx"
        out_xlsx.write_bytes(dl_resp.content)
        rows = read_unrevealed_excel(out_xlsx)
        assert len(rows) == 1
        assert rows[0].giver_id == "p_002"
        assert rows[0].email == "janedoe@example.com"

        token = client.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert token is not None
        logout_resp = await client.post(logout_url)
        assert logout_resp.status_code == HTTPStatus.OK
        assert logout_resp.json() == {"destination": TEST_SECRET_PATH}
        cleared = logout_resp.headers.get("set-cookie", "")
        assert f'{ADMIN_SESSION_COOKIE_NAME}=""' in cleared
        assert "Max-Age=0" in cleared
        assert f"Path={TEST_SECRET_PATH}" in cleared
        after_logout = await client.get(unrevealed_download_url)
        assert after_logout.status_code == HTTPStatus.UNAUTHORIZED
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, token)
        assert (await client.get(ADMIN_API)).status_code == HTTPStatus.UNAUTHORIZED
        assert (await client.get(unrevealed_download_url)).status_code == HTTPStatus.UNAUTHORIZED


async def test_lifespan_and_admin_routes_keep_targeted_reveals_committed(tmp_path: Path) -> None:
    """Targeted reveals are committed immediately through dashboard and download flows."""
    settings, _, bundle = await _build_admin_env(tmp_path)
    driver = InMemoryDriver()
    repository = driver.fresh_repository()
    await repository.initialize_manifest(bundle.manifest)
    store = driver.store
    store.manifest_writes = store.registration_writes = 0

    def legacy_write_count() -> int:
        """Return whole-manifest and registration writes, which reveals must not use."""
        return store.manifest_writes + store.registration_writes

    fixed_ts = 1_765_445_400.0
    authenticator = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=repository),
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE_URL,
            headers=API_HEADERS,
        ) as client,
    ):
        for giver_id in ("p_001", "p_002", "p_003"):
            response = await client.post(
                f"{API_PREFIX}{ROUTE_REVEAL}",
                data={"giver_id": giver_id, "pin": bundle.pins_by_giver_id[giver_id]},
            )
            assert response.status_code == HTTPStatus.OK
            assert legacy_write_count() == 0
            assert repository.is_dirty is False

        login_resp = await client.post(
            ADMIN_API,
            data={
                "admin_pin": TEST_ADMIN_PIN,
                "totp_code": pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts)),
            },
        )
        assert login_resp.status_code == HTTPStatus.OK
        assert (await client.get(ADMIN_API)).status_code == HTTPStatus.OK
        download = await client.get(f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}")
        assert download.status_code == HTTPStatus.OK
        assert legacy_write_count() == 0
        assert repository.is_dirty is False

    assert legacy_write_count() == 0
    assert repository.is_dirty is False


async def test_reveal_day_pairings_are_gated_after_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pairings stay encrypted until Reveal Day and relock after a future schedule save."""
    from backend.services.campaigns import decrypt_pairings_map as real_decrypt

    settings, repo, _ = await _build_admin_env(tmp_path)
    settings.reveal_date = date(2099, 1, 2)
    settings.event_timezone = "Asia/Kolkata"
    database = _database(repo)
    await database.environment_settings.write_environment_settings(
        EnvironmentSettings.from_app_settings(settings)
    )
    fixed_ts = 1_765_450_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    pairings_page_url = f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRINGS_PAGE}"
    pairings_dl_url = f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}"
    decrypt = AsyncMock(side_effect=AssertionError("locked pairings must not decrypt"))
    monkeypatch.setattr("backend.routes.admin.decrypt_pairings_map", decrypt)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as client:
        assert (await client.get(pairings_page_url)).status_code == HTTPStatus.UNAUTHORIZED
        assert (await client.get(pairings_dl_url)).status_code == HTTPStatus.UNAUTHORIZED

        totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))
        login = await client.post(
            ADMIN_API,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
        )
        assert login.status_code == HTTPStatus.OK
        dashboard = await client.get(ADMIN_API)
        assert dashboard.status_code == HTTPStatus.OK
        assert "board" not in dashboard.json()
        assert "editor" not in dashboard.json()
        assert all("recipient" not in entry for entry in dashboard.json()["entries"])

        locked_page = await client.get(pairings_page_url)
        assert locked_page.status_code == HTTPStatus.OK
        locked = locked_page.json()
        assert locked["locked"] is True
        assert locked["pairs"] == []
        assert locked["draw_ready"] is True
        assert locked["participant_count"] == 3
        assert locked["reveal_at_utc"].endswith(("Z", "+00:00"))
        assert locked["server_now_utc"].endswith(("Z", "+00:00"))
        assert "Jan 2nd" in locked["reveal_at_label"]
        assert (await client.get(pairings_dl_url)).status_code == HTTPStatus.FORBIDDEN
        decrypt.assert_not_awaited()

        current = await database.environment_settings.read_environment_settings()
        assert current is not None
        unlocked_settings = current.model_copy(
            update={"reveal_date": date(2000, 1, 1), "updated_at": datetime.now(UTC)}
        )
        await database.environment_settings.write_environment_settings(
            unlocked_settings, expected_updated_at=current.updated_at
        )
        monkeypatch.setattr(
            "backend.routes.admin.decrypt_pairings_map", AsyncMock(wraps=real_decrypt)
        )

        pairings_page = await client.get(pairings_page_url)
        assert pairings_page.status_code == HTTPStatus.OK
        unlocked = pairings_page.json()
        assert unlocked["locked"] is False
        pairs = unlocked["pairs"]
        assert len(pairs) == 3
        assert {pair["giver"] for pair in pairs} == {"johndoe", "janedoe", "alexroe"}
        assert {pair["recipient"] for pair in pairs} == {"johndoe", "janedoe", "alexroe"}
        assert {pair["recipient_email"] for pair in pairs} == {
            "johndoe@example.com",
            "janedoe@example.com",
            "alexroe@example.com",
        }
        assert "101 Secret Recipient Lane" not in pairings_page.text
        assert "9876543210" not in pairings_page.text

        dl_pairings = await client.get(pairings_dl_url)
        assert dl_pairings.status_code == HTTPStatus.OK
        assert dl_pairings.headers["content-type"] == XLSX_CONTENT_TYPE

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

        relocked_settings = unlocked_settings.model_copy(
            update={"reveal_date": date(2099, 1, 3), "updated_at": datetime.now(UTC)}
        )
        await database.environment_settings.write_environment_settings(
            relocked_settings, expected_updated_at=unlocked_settings.updated_at
        )
        relocked = await client.get(pairings_page_url)
        assert relocked.status_code == HTTPStatus.OK
        assert relocked.json()["locked"] is True
        assert relocked.json()["pairs"] == []
        assert (await client.get(pairings_dl_url)).status_code == HTTPStatus.FORBIDDEN


async def test_online_admin_init_draw_email_center_and_status_reset() -> None:
    """Verify online draw upload, registration lifecycle, .zip campaigns, and status resets."""
    master_key = "m" * 48
    settings = AppSettings(
        app_env=AppEnv.TEST,
        admin_secret_path=TEST_SECRET_PATH,
        admin_pin=SecretStr(TEST_ADMIN_PIN),
        admin_mfa_secret=SecretStr(TEST_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=2026,
    )
    repo = InMemoryDriver().fresh_repository()
    fixed_ts = 1_765_460_000.0
    authenticator = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )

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

    setup_api = f"{ADMIN_API}{ADMIN_SUBROUTE_SETUP_PAGE}"
    actions_api = f"{ADMIN_API}{ADMIN_SUBROUTE_ACTIONS_PAGE}"
    init_draw_api = f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW}"
    init_reg_api = f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}"
    toggle_reg_api = f"{ADMIN_API}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}"
    email_action_api = f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}"
    reset_status_api = f"{ADMIN_API}{ADMIN_SUBROUTE_RESET_STATUS}"
    public_register_api = f"{API_PREFIX}{ROUTE_REGISTER}"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as client:
        assert (await client.get(setup_api)).status_code == HTTPStatus.UNAUTHORIZED
        assert (await client.get(actions_api)).status_code == HTTPStatus.UNAUTHORIZED
        assert (
            await client.get(f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE}")
        ).status_code == HTTPStatus.UNAUTHORIZED
        assert (await client.post(init_draw_api)).status_code == HTTPStatus.UNAUTHORIZED
        assert (await client.post(email_action_api)).status_code == HTTPStatus.UNAUTHORIZED
        assert (await client.post(reset_status_api)).status_code == HTTPStatus.UNAUTHORIZED

        totp_code = pyotp.TOTP(TEST_MFA_SECRET).at(int(fixed_ts))
        login_resp = await client.post(
            ADMIN_API,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": totp_code},
        )
        assert login_resp.status_code == HTTPStatus.OK
        assert login_resp.json() == {"destination": TEST_SECRET_PATH}

        setup_resp = await client.get(setup_api)
        assert setup_resp.status_code == HTTPStatus.OK
        assert setup_resp.json()["registration_open"] is True
        assert setup_resp.json()["registrations"] == []
        public_form = await client.get(public_register_api)
        assert public_form.status_code == HTTPStatus.OK
        assert public_form.json()["registration_open"] is True
        assert public_form.json()["draw_ready"] is False
        assert TEST_SECRET_PATH not in public_form.text
        assert not await repo.fetch_registrations()

        email_resp = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}")
        assert email_resp.status_code == HTTPStatus.OK
        assert ADMIN_SUBROUTE_EMAIL_ACTION in email_resp.json()["submissions"]

        tpl_resp = await client.get(f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE}")
        assert tpl_resp.status_code == HTTPStatus.OK
        assert tpl_resp.headers["content-type"] == XLSX_CONTENT_TYPE
        assert "attachment;" in tpl_resp.headers["content-disposition"]
        assert _xlsx_rows(tpl_resp.content)[0] == EXPECTED_INPUT_HEADERS

        init_resp = await client.post(
            init_draw_api,
            files={"excel_file": ("team.xlsx", xlsx_bytes, XLSX_CONTENT_TYPE)},
            data={
                "sheet_name": "",
                "force_reinitialize": "",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_INIT_DRAW),
            },
        )
        assert init_resp.status_code == HTTPStatus.OK
        assert init_resp.json() == {"destination": TEST_SECRET_PATH}
        dash_after_init = await client.get(ADMIN_API)
        assert dash_after_init.status_code == HTTPStatus.OK
        assert "VERIFIED" in (dash_after_init.json()["message"] or "")
        assert {row["giver_name"] for row in dash_after_init.json()["entries"]} == {
            "johndoe",
            "janedoe",
            "alexroe",
        }
        assert all(
            str(row["giver_email"]).endswith("@example.com")
            for row in dash_after_init.json()["entries"]
        )
        setup_redacted = await client.get(setup_api)
        assert all(row["giver_email"] is None for row in setup_redacted.json()["entries"])
        actions_redacted = await client.get(actions_api)
        assert all(row["giver_email"] is None for row in actions_redacted.json()["entries"])

        overwrite_resp = await client.post(
            init_draw_api,
            files={"excel_file": ("team.xlsx", xlsx_bytes, XLSX_CONTENT_TYPE)},
            data={
                "sheet_name": "",
                "force_reinitialize": "",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_INIT_DRAW),
            },
        )
        assert overwrite_resp.status_code == HTTPStatus.CONFLICT
        assert "already exists" in overwrite_resp.json()["detail"]

        invites_zip_resp = await client.post(
            email_action_api,
            data={
                "email_kind": EmailCampaignKind.INVITES,
                "delivery_mode": EmailDeliveryMode.ZIP,
            },
        )
        assert invites_zip_resp.status_code == HTTPStatus.OK
        assert invites_zip_resp.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(BytesIO(invites_zip_resp.content), "r") as zf:
            assert len(zf.namelist()) == 3

        await repo.record_reveal("p_001", "2026-12-13T10:00:00+00:00")

        rem_zip_resp = await client.post(
            email_action_api,
            data={
                "email_kind": EmailCampaignKind.REMINDERS,
                "delivery_mode": EmailDeliveryMode.ZIP,
                "arrival_date": "20th Dec",
            },
        )
        assert rem_zip_resp.status_code == HTTPStatus.OK
        with zipfile.ZipFile(BytesIO(rem_zip_resp.content), "r") as zf:
            assert len(zf.namelist()) == 2

        manifest_after_rem = await repo.fetch_manifest()
        assert manifest_after_rem is not None
        assert manifest_after_rem.entries[1].status == ParticipantStatus.PENDING
        assert manifest_after_rem.entries[2].status == ParticipantStatus.PENDING

        fb_zip_resp = await client.post(
            email_action_api,
            data={
                "email_kind": EmailCampaignKind.UNREVEALED_FALLBACK,
                "delivery_mode": EmailDeliveryMode.ZIP,
            },
        )
        assert fb_zip_resp.status_code == HTTPStatus.OK
        with zipfile.ZipFile(BytesIO(fb_zip_resp.content), "r") as zf:
            assert len(zf.namelist()) == 2

        manifest_after_fb = await repo.fetch_manifest()
        assert manifest_after_fb is not None
        assert manifest_after_fb.entries[0].status == ParticipantStatus.REVEALED
        assert manifest_after_fb.entries[1].status == ParticipantStatus.PENDING
        assert manifest_after_fb.entries[2].status == ParticipantStatus.PENDING
        await repo.mark_fallback_sent(["p_002", "p_003"], "2026-12-13T11:00:00+00:00")

        reset_fb_resp = await client.post(
            reset_status_api,
            data={
                "reset_scope": ResetScope.FALLBACK_ONLY,
                "giver_id": "",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_RESET_STATUS),
            },
        )
        assert reset_fb_resp.status_code == HTTPStatus.OK
        assert reset_fb_resp.json() == {
            "destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_ACTIONS_PAGE}"
        }
        manifest_after_reset_fb = await repo.fetch_manifest()
        assert manifest_after_reset_fb is not None
        assert manifest_after_reset_fb.entries[0].status == ParticipantStatus.REVEALED
        assert manifest_after_reset_fb.entries[1].status == ParticipantStatus.PENDING
        assert manifest_after_reset_fb.entries[2].status == ParticipantStatus.PENDING

        reset_one_resp = await client.post(
            reset_status_api,
            data={
                "reset_scope": ResetScope.SINGLE,
                "giver_id": "p_001",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_RESET_STATUS),
            },
        )
        assert reset_one_resp.status_code == HTTPStatus.OK
        manifest_after_reset_one = await repo.fetch_manifest()
        assert manifest_after_reset_one is not None
        assert manifest_after_reset_one.entries[0].status == ParticipantStatus.PENDING
        assert manifest_after_reset_one.entries[0].reveal_count == 0

        closed_attempt = await client.post(
            public_register_api,
            data={
                "name": "patdoe",
                "email": "patdoe@example.com",
                "address": "999 Late Ave",
            },
        )
        assert closed_attempt.status_code == HTTPStatus.FORBIDDEN
        assert "closed" in closed_attempt.json()["detail"].lower()

        close_with_draw_resp = await client.post(
            toggle_reg_api,
            data={
                "action": RegistrationAction.CLOSE,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_TOGGLE_REGISTRATION),
            },
        )
        assert close_with_draw_resp.status_code == HTTPStatus.OK

        reopen_without_confirmation = await client.post(
            toggle_reg_api,
            data={
                "action": RegistrationAction.OPEN,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_TOGGLE_REGISTRATION),
            },
        )
        assert reopen_without_confirmation.status_code == HTTPStatus.CONFLICT

        reopen_resp = await client.post(
            toggle_reg_api,
            data={
                "action": RegistrationAction.OPEN,
                "force_reopen": "true",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_TOGGLE_REGISTRATION),
            },
        )
        assert reopen_resp.status_code == HTTPStatus.OK
        assert reopen_resp.json() == {
            "destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_SETUP_PAGE}"
        }
        reopened_setup = await client.get(setup_api)
        assert reopened_setup.json()["registration_open"] is True
        assert "OPEN" in (reopened_setup.json()["message"] or "")

        assert (
            await client.post(
                public_register_api,
                data={
                    "name": "johndoe",
                    "email": "johndoe@example.com",
                    "address": "101 Oak St, Building A",
                    "phone": "+91 98765 43210",
                    "interests": "Mountain climbing",
                    "please_avoid": "Allergic to peanuts",
                },
            )
        ).status_code == HTTPStatus.OK
        assert (
            await client.post(
                public_register_api,
                data={
                    "name": "janedoe",
                    "email": "janedoe@example.com",
                    "address": "202 Pine St",
                    "phone": "+91 98765 43211",
                    "interests": "Books",
                    "please_avoid": "",
                },
            )
        ).status_code == HTTPStatus.OK
        assert (
            await client.post(
                public_register_api,
                data={
                    "name": "alexroe",
                    "email": "alexroe@example.com",
                    "address": "303 Elm St",
                    "phone": "+91 98765 43212",
                    "interests": "Tea",
                    "please_avoid": "",
                },
            )
        ).status_code == HTTPStatus.OK

        close_resp = await client.post(
            toggle_reg_api,
            data={
                "action": RegistrationAction.CLOSE,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_TOGGLE_REGISTRATION),
            },
        )
        assert close_resp.status_code == HTTPStatus.OK
        closed_setup = await client.get(setup_api)
        assert closed_setup.json()["registration_open"] is False
        assert "CLOSED" in (closed_setup.json()["message"] or "")
        assert set(closed_setup.json()["registrations"]) == {"johndoe", "janedoe", "alexroe"}
        assert await repo.is_registration_open() is False

        reg_dl = await client.get(f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS}")
        assert reg_dl.status_code == HTTPStatus.OK
        assert reg_dl.headers["content-type"] == XLSX_CONTENT_TYPE
        assert "attachment;" in reg_dl.headers["content-disposition"]
        reg_rows = _xlsx_rows(reg_dl.content)
        assert reg_rows[0] == EXPECTED_INPUT_HEADERS
        assert {row[0] for row in reg_rows[1:]} == {"johndoe", "janedoe", "alexroe"}

        draw_form = {
            "force_reinitialize": "true",
            "submission_id": await _submission_id(
                client, ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS
            ),
        }
        init_from_reg = await client.post(init_reg_api, data=draw_form)
        assert init_from_reg.status_code == HTTPStatus.OK
        assert init_from_reg.json() == {"destination": TEST_SECRET_PATH}
        dash_from_reg = await client.get(ADMIN_API)
        assert "VERIFIED" in (dash_from_reg.json()["message"] or "")
        assert "johndoe" in [row["giver_name"] for row in dash_from_reg.json()["entries"]]
        before_repeat = await repo.fetch_manifest()
        repeat = await client.post(init_reg_api, data=draw_form)
        assert repeat.status_code == HTTPStatus.CONFLICT
        assert await repo.refresh_if_clean() == before_repeat

        csv_bytes = (
            b"Name,Interests,Address,Phone Number,Email-id,Please Avoid (Optional)\n"
            b"johndoe,Climbing,101 Oak St,9876543210,johndoe@example.com,Peanuts\n"
            b"janedoe,Books,202 Pine St,9876543211,janedoe@example.com,\n"
        )
        csv_init_resp = await client.post(
            init_draw_api,
            files={"excel_file": ("team.csv", csv_bytes, "text/csv")},
            data={
                "sheet_name": "",
                "force_reinitialize": "true",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_INIT_DRAW),
            },
        )
        assert csv_init_resp.status_code == HTTPStatus.OK
        assert csv_init_resp.json() == {"destination": TEST_SECRET_PATH}
        dash_after_csv = await client.get(ADMIN_API)
        assert "VERIFIED" in (dash_after_csv.json()["message"] or "")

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

        dash_resp = await client.get(ADMIN_API)
        assert dash_resp.status_code == HTTPStatus.OK
        dash_counts = dash_resp.json()["counts"]
        assert dash_counts["dispatched_yes_count"] == 1
        assert dash_counts["dispatched_no_count"] == 1
        assert dash_counts["not_dispatched_count"] == 1
        assert [row["dispatched"] for row in dash_resp.json()["entries"]] == [True, False]

        undisp_xlsx_resp = await client.get(
            f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED}"
        )
        assert undisp_xlsx_resp.status_code == HTTPStatus.OK
        wb_undisp = openpyxl.load_workbook(BytesIO(undisp_xlsx_resp.content))
        ws_undisp = wb_undisp.active
        assert ws_undisp is not None
        exported_rows = list(ws_undisp.iter_rows(values_only=True))
        wb_undisp.close()
        assert len(exported_rows) == 2
        assert exported_rows[1][0] == "p_002"
        assert exported_rows[1][4] == DispatchExportLabel.NO

        disp_rem_zip = await client.post(
            email_action_api,
            data={
                "email_kind": EmailCampaignKind.DISPATCH_REMINDERS,
                "delivery_mode": EmailDeliveryMode.ZIP,
                "arrival_date": "18th Dec",
            },
        )
        assert disp_rem_zip.status_code == HTTPStatus.OK
        assert disp_rem_zip.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(BytesIO(disp_rem_zip.content), "r") as zf:
            names = zf.namelist()
            assert len(names) == 1
            assert "p_002_dispatch_reminder.eml" in names[0]
            eml_raw = zf.read(names[0]).decode("utf-8", errors="replace")
            assert "Urgent Gift Dispatch Reminder" in eml_raw
            assert "18th Dec" in eml_raw


@dataclass(slots=True)
class _RoleSession(AdminSession):
    """Test session subclass carrying a future multi-user role claim."""

    role: str = "superadmin"


@pytest.mark.parametrize(
    "action",
    [AdminPrivilegeAction.REOPEN_AFTER_DRAW, AdminPrivilegeAction.REPLACE_ACTIVE_DRAW],
)
@pytest.mark.parametrize("role", [None, "superadmin", "admin"])
def test_draw_override_authorization_allows_bootstrap_and_privileged_roles(
    action: AdminPrivilegeAction, role: str | None
) -> None:
    """Bootstrap, superadmin, and admin sessions may perform explicit draw overrides."""
    from backend.routes.admin import authorize_draw_override

    session: AdminSession = (
        AdminSession(expires=2.0, idle_until=1.0)
        if role is None
        else _RoleSession(expires=2.0, idle_until=1.0, role=role)
    )

    assert authorize_draw_override(session, action) is None


@pytest.mark.parametrize(
    "action",
    [AdminPrivilegeAction.REOPEN_AFTER_DRAW, AdminPrivilegeAction.REPLACE_ACTIVE_DRAW],
)
@pytest.mark.parametrize("role", ["coordinator", "auditor", "revealer"])
def test_draw_override_authorization_forbids_limited_roles(
    action: AdminPrivilegeAction, role: str
) -> None:
    """Limited organizer roles cannot perform privileged active-draw overrides."""
    from backend.routes.admin import authorize_draw_override

    session = _RoleSession(expires=2.0, idle_until=1.0, role=role)

    response = authorize_draw_override(session, action)

    assert response is not None
    assert response.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize(
    ("role", "expected_status"),
    [
        ("coordinator", HTTPStatus.FORBIDDEN),
        ("admin", HTTPStatus.OK),
        ("superadmin", HTTPStatus.OK),
    ],
)
async def test_draw_override_role_gate_applies_over_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    expected_status: HTTPStatus,
) -> None:
    """HTTP draw overrides enforce the session role before changing storage."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    await repo.set_registration_open(True, force_reopen=True)
    await repo.add_registration(
        name="johndoe",
        email="johndoe@example.invalid",
        address="opaque address fixture",
        phone="+10000000001",
    )
    await repo.add_registration(
        name="janedoe",
        email="janedoe@example.invalid",
        address="opaque address fixture",
        phone="+10000000002",
    )
    await repo.set_registration_open(False)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    toggle_url = f"{ADMIN_API}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}"
    init_url = f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}"

    async with _admin_client(app) as client:
        token = auth.sessions.create_session_token()
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, token)
        base_session = auth.sessions.active_session(token, touch=False)
        assert base_session is not None
        role_session = _RoleSession(
            expires=base_session.expires,
            idle_until=base_session.idle_until,
            role=role,
        )
        original_active = auth.sessions.active_session

        def _active_with_role(cookie_val: str | None, *, touch: bool = True) -> AdminSession | None:
            resolved = original_active(cookie_val, touch=touch)
            if resolved is None:
                return None
            role_session.expires = resolved.expires
            role_session.idle_until = resolved.idle_until
            return role_session

        monkeypatch.setattr(auth.sessions, "active_session", _active_with_role)

        toggle_response = await client.post(
            toggle_url,
            data={
                "action": RegistrationAction.OPEN,
                "force_reopen": "true",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_TOGGLE_REGISTRATION),
            },
        )
        assert toggle_response.status_code == expected_status

        init_response = await client.post(
            init_url,
            data={
                "force_reinitialize": "true",
                "submission_id": await _submission_id(
                    client, ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS
                ),
            },
        )
        assert init_response.status_code == expected_status


async def test_registration_toggle_requires_no_force_before_a_draw(tmp_path: Path) -> None:
    """Opening and closing registration before a draw needs no override confirmation."""
    settings, _, _ = await _build_admin_env(tmp_path)
    repo = InMemoryDriver().fresh_repository()
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=_database(repo), admin_authenticator=auth)
    url = f"{ADMIN_API}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}"

    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        for action, expected_open in (
            (RegistrationAction.OPEN, True),
            (RegistrationAction.CLOSE, False),
        ):
            response = await client.post(
                url,
                data={
                    "action": action,
                    "submission_id": await _submission_id(
                        client, ADMIN_SUBROUTE_TOGGLE_REGISTRATION
                    ),
                },
            )
            assert response.status_code == HTTPStatus.OK
            assert await repo.is_registration_open() is expected_open


@pytest.mark.parametrize("registration_open", [True, False])
async def test_admin_registration_entry_pre_draw_contract(
    tmp_path: Path, registration_open: bool
) -> None:
    """Organizer registration edits validate input, replay, sorting, and reindexing."""
    settings, _, _ = await _build_admin_env(tmp_path)
    repo = InMemoryDriver().fresh_repository()
    await repo.add_registration(
        name="janedoe",
        email="janedoe@example.invalid",
        address="opaque address fixture",
        phone="+10000000001",
    )
    await repo.add_registration(
        name="johndoe",
        email="johndoe@example.invalid",
        address="opaque address fixture",
        phone="+10000000002",
    )
    await repo.set_registration_open(registration_open)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=_database(repo), admin_authenticator=auth)
    url = f"{ADMIN_API}{ADMIN_SUBROUTE_REGISTRATION_ENTRY}"
    setup_url = f"{ADMIN_API}{ADMIN_SUBROUTE_SETUP_PAGE}"

    async with _admin_client(app) as client:
        unauthenticated = await client.post(url, data={})
        assert unauthenticated.status_code == HTTPStatus.UNAUTHORIZED

        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        missing_submission = await client.post(
            url,
            data={
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "p_003",
                "expected_name": "johndoe",
                "name": "alexroe",
                "submission_id": "",
            },
        )
        assert missing_submission.status_code == HTTPStatus.CONFLICT

        replay_id = await _submission_id(client, ADMIN_SUBROUTE_REGISTRATION_ENTRY)
        invalid_action_data = {
            "action": "unknown",
            "giver_id": "p_003",
            "expected_name": "johndoe",
            "name": "alexroe",
            "submission_id": replay_id,
        }
        invalid_action = await client.post(url, data=invalid_action_data)
        assert invalid_action.status_code == HTTPStatus.BAD_REQUEST
        replayed = await client.post(url, data=invalid_action_data)
        assert replayed.status_code == HTTPStatus.CONFLICT

        await repo.set_registration_open(True)
        stale_submission_id = await _submission_id(client, ADMIN_SUBROUTE_REGISTRATION_ENTRY)
        await repo.add_registration(
            name="alexroe",
            email="alexroe@example.invalid",
            address="opaque address fixture",
            phone="+10000000003",
        )
        await repo.set_registration_open(registration_open)

        invalid_fields = (
            {
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "",
                "expected_name": "johndoe",
                "name": "alexroe",
            },
            {
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "p_003",
                "expected_name": "",
                "name": "alexroe",
            },
            {
                "action": RegistrationEntryAction.DELETE,
                "giver_id": "",
                "expected_name": "johndoe",
            },
            {
                "action": RegistrationEntryAction.DELETE,
                "giver_id": "p_003",
                "expected_name": "",
            },
            {
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "p_003",
                "expected_name": "johndoe",
                "name": "",
            },
            {
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "p_001",
                "expected_name": "alexroe",
                "name": "janedoe",
            },
        )
        for fields in invalid_fields:
            response = await client.post(
                url,
                data={
                    **fields,
                    "submission_id": await _submission_id(
                        client, ADMIN_SUBROUTE_REGISTRATION_ENTRY
                    ),
                },
            )
            assert response.status_code == HTTPStatus.BAD_REQUEST, fields

        unknown = await client.post(
            url,
            data={
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "p_999",
                "expected_name": "johndoe",
                "name": "alexroe",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_REGISTRATION_ENTRY),
            },
        )
        assert unknown.status_code == HTTPStatus.NOT_FOUND

        before_stale = await repo.fetch_registrations()
        stale = await client.post(
            url,
            data={
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "p_002",
                "expected_name": "johndoe",
                "name": "alexroe",
                "submission_id": stale_submission_id,
            },
        )
        assert stale.status_code == HTTPStatus.CONFLICT
        assert await repo.fetch_registrations() == before_stale

        deleted = await client.post(
            url,
            data={
                "action": RegistrationEntryAction.DELETE,
                "giver_id": "p_001",
                "expected_name": "alexroe",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_REGISTRATION_ENTRY),
            },
        )
        assert deleted.status_code == HTTPStatus.OK
        assert deleted.json() == {"destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_SETUP_PAGE}"}
        assert [(row.giver_id, row.name) for row in await repo.fetch_registrations()] == [
            ("p_001", "janedoe"),
            ("p_002", "johndoe"),
        ]

        renamed = await client.post(
            url,
            data={
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "p_002",
                "expected_name": "johndoe",
                "name": "alexroe",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_REGISTRATION_ENTRY),
            },
        )
        assert renamed.status_code == HTTPStatus.OK
        assert renamed.json() == {"destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_SETUP_PAGE}"}
        setup = await client.get(setup_url)
        assert setup.status_code == HTTPStatus.OK
        assert setup.json()["message"]
        assert setup.json()["registrations"] == ["alexroe", "janedoe"]
        assert setup.json()["registration_ids"] == ["p_001", "p_002"]
        assert [(row.giver_id, row.name) for row in await repo.fetch_registrations()] == [
            ("p_001", "alexroe"),
            ("p_002", "janedoe"),
        ]


async def test_admin_registration_entry_requires_reopen_during_active_draw(
    tmp_path: Path,
) -> None:
    """An active closed draw locks signup edits until registration is explicitly reopened."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    await repo.set_registration_open(True, force_reopen=True)
    await repo.add_registration(
        name="johndoe",
        email="johndoe@example.invalid",
        address="opaque address fixture",
        phone="+10000000001",
    )
    await repo.add_registration(
        name="janedoe",
        email="janedoe@example.invalid",
        address="opaque address fixture",
        phone="+10000000002",
    )
    await repo.set_registration_open(False)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=_database(repo), admin_authenticator=auth)
    entry_url = f"{ADMIN_API}{ADMIN_SUBROUTE_REGISTRATION_ENTRY}"

    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        for action in (RegistrationEntryAction.RENAME, RegistrationEntryAction.DELETE):
            response = await client.post(
                entry_url,
                data={
                    "action": action,
                    "giver_id": "p_002",
                    "expected_name": "johndoe",
                    "name": "alexroe",
                    "submission_id": await _submission_id(
                        client, ADMIN_SUBROUTE_REGISTRATION_ENTRY
                    ),
                },
            )
            assert response.status_code == HTTPStatus.CONFLICT

        reopened = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}",
            data={
                "action": RegistrationAction.OPEN,
                "force_reopen": "true",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_TOGGLE_REGISTRATION),
            },
        )
        assert reopened.status_code == HTTPStatus.OK

        renamed = await client.post(
            entry_url,
            data={
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "p_002",
                "expected_name": "johndoe",
                "name": "alexroe",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_REGISTRATION_ENTRY),
            },
        )
        assert renamed.status_code == HTTPStatus.OK

        deleted = await client.post(
            entry_url,
            data={
                "action": RegistrationEntryAction.DELETE,
                "giver_id": "p_002",
                "expected_name": "janedoe",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_REGISTRATION_ENTRY),
            },
        )
        assert deleted.status_code == HTTPStatus.OK
        assert [(row.giver_id, row.name) for row in await repo.fetch_registrations()] == [
            ("p_001", "alexroe")
        ]


async def test_admin_registration_entry_storage_failure_does_not_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registration-entry storage outage returns 503 without exposing internal details."""
    settings, _, _ = await _build_admin_env(tmp_path)
    repo = InMemoryDriver().fresh_repository()
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=_database(repo), admin_authenticator=auth)
    leak = "postgres://db_admin:SuperSecretDbPass99@internal-pg.corp.local:5432"
    monkeypatch.setattr(
        repo,
        "rename_registration",
        AsyncMock(side_effect=ManifestStorageError(leak, retryable=True)),
    )

    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        response = await client.post(
            f"{ADMIN_API}{ADMIN_SUBROUTE_REGISTRATION_ENTRY}",
            data={
                "action": RegistrationEntryAction.RENAME,
                "giver_id": "p_001",
                "expected_name": "johndoe",
                "name": "alexroe",
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_REGISTRATION_ENTRY),
            },
        )
        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert response.json()["detail"]
        assert leak not in response.text


async def test_reset_all_returns_every_participant_to_pending(tmp_path: Path) -> None:
    """Reset all puts every participant back to pending with a zero reveal count."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    await repo.record_reveal("p_001", "2026-12-13T10:00:00+00:00")
    await repo.mark_fallback_sent(["p_003"], "2026-12-13T11:00:00+00:00")
    auth = AdminAuthenticator(settings=settings)
    app = create_app(settings=settings, database=_database(repo), admin_authenticator=auth)
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        data = {
            "reset_scope": ResetScope.ALL,
            "giver_id": "",
            "submission_id": await _submission_id(client, ADMIN_SUBROUTE_RESET_STATUS),
        }
        response = await client.post(f"{ADMIN_API}{ADMIN_SUBROUTE_RESET_STATUS}", data=data)
        assert response.status_code == HTTPStatus.OK
        assert response.json() == {
            "destination": f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_ACTIONS_PAGE}"
        }
        actions = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_ACTIONS_PAGE}")
        assert "Reset all" in (actions.json()["message"] or "")
    manifest = await repo.fetch_manifest()
    assert manifest is not None
    assert {entry.status for entry in manifest.entries} == {ParticipantStatus.PENDING}
    assert all(entry.reveal_count == 0 for entry in manifest.entries)


async def test_workbook_upload_rejects_missing_oversized_and_invalid_files(
    tmp_path: Path,
) -> None:
    """Uploads that are missing, too big or not valid are refused and the draw is unchanged."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    single = b",".join(header.encode() for header in EXPECTED_INPUT_HEADERS) + (
        b"\njohndoe,Chess,101 Oak St,9876543210,johndoe@example.com,\n"
    )
    cases: list[tuple[dict[str, tuple[str, bytes, str]] | None, HTTPStatus]] = [
        (None, HTTPStatus.BAD_REQUEST),
        (
            {"excel_file": ("team.xlsx", b"\0" * (MAX_EXCEL_FILE_BYTES + 1), XLSX_CONTENT_TYPE)},
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        ),
        (
            {"excel_file": ("team.xlsx", b"not a workbook", XLSX_CONTENT_TYPE)},
            HTTPStatus.BAD_REQUEST,
        ),
        ({"excel_file": ("team.csv", b"Wrong,Headers\nx,y\n", "text/csv")}, HTTPStatus.BAD_REQUEST),
        ({"excel_file": ("team.csv", single, "text/csv")}, HTTPStatus.BAD_REQUEST),
    ]
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        for files, status in cases:
            response = await client.post(
                f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW}",
                files=files,
                data={
                    "force_reinitialize": "true",
                    "submission_id": await _submission_id(client, ADMIN_SUBROUTE_INIT_DRAW),
                },
            )
            assert response.status_code == status, files
            assert response.json()["detail"]
            assert response.json()["renewable"] is False
            assert "Traceback" not in response.text
    assert await repo.refresh_if_clean() == bundle.manifest


async def test_campaign_rejects_unknown_kind_and_legacy_webhook_mode(tmp_path: Path) -> None:
    """Unknown campaigns and the removed immediate-webhook mode are rejected."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.google_script_webhook_url = ""
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    url = f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}"
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        unknown = await client.post(
            url, data={"email_kind": "unknown", "delivery_mode": EmailDeliveryMode.ZIP}
        )
        assert unknown.status_code == HTTPStatus.BAD_REQUEST
        assert unknown.json()["renewable"] is False
        unconfigured = await client.post(
            url,
            data={
                "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
                "delivery_mode": EmailDeliveryMode.WEBHOOK,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
        assert unconfigured.status_code == HTTPStatus.CONFLICT
        assert "configuration changed" in unconfigured.json()["detail"].lower()
        settings.deterministic_seed = 1
        seeded = await client.post(
            url,
            data={
                "email_kind": EmailCampaignKind.INVITES,
                "delivery_mode": EmailDeliveryMode.WEBHOOK,
                "submission_id": await _submission_id(client, ADMIN_SUBROUTE_EMAIL_ACTION),
            },
        )
        assert seeded.status_code == HTTPStatus.CONFLICT
        assert "DETERMINISTIC_SEED" in seeded.json()["detail"]
    assert await repo.refresh_if_clean() == bundle.manifest


async def test_admin_reads_fail_closed_without_leaking_storage_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Admin reads report a missing draw or a storage failure without exposing internals."""
    settings, _, _ = await _build_admin_env(tmp_path)
    repo = InMemoryDriver().fresh_repository()
    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=_database(repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    manifest_downloads = [
        f"{TEST_SECRET_PATH}{subroute}"
        for subroute in (
            ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
            ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
            ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED,
            ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
        )
    ]
    email_url = f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}"
    zip_campaign = {
        "email_kind": EmailCampaignKind.INVITES,
        "delivery_mode": EmailDeliveryMode.ZIP,
    }
    async with _admin_client(app) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        for url in manifest_downloads:
            missing = await client.get(url)
            assert missing.status_code == HTTPStatus.NOT_FOUND, url
            assert missing.json() == {"detail": "No active draw manifest", "renewable": False}
        assert (await client.post(email_url, data=zip_campaign)).status_code == (
            HTTPStatus.NOT_FOUND
        )
        empty = await client.get(ADMIN_API)
        assert empty.status_code == HTTPStatus.OK
        assert empty.json()["draw_id"] is None
        assert empty.json()["entries"] == []
        assert empty.json()["counts"] == {
            "total_count": 0,
            "revealed_count": 0,
            "pending_count": 0,
            "fallback_count": 0,
            "dispatched_yes_count": 0,
            "dispatched_no_count": 0,
            "not_dispatched_count": 0,
            "received_yes_count": 0,
            "received_no_count": 0,
            "not_received_count": 0,
        }
        board = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRINGS_PAGE}")
        assert board.status_code == HTTPStatus.OK
        assert board.json()["pairs"] == []

        leak = ManifestStorageError("internal storage details", retryable=False)
        monkeypatch.setattr(repo, "refresh_if_clean", AsyncMock(side_effect=leak))
        monkeypatch.setattr(repo, "fetch_registrations", AsyncMock(side_effect=leak))
        reads = [
            *manifest_downloads,
            f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS}",
            ADMIN_API,
            f"{ADMIN_API}{ADMIN_SUBROUTE_SETUP_PAGE}",
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}",
            f"{ADMIN_API}{ADMIN_SUBROUTE_ACTIONS_PAGE}",
            f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRINGS_PAGE}",
        ]
        for url in reads:
            failed = await client.get(url)
            assert failed.status_code == HTTPStatus.SERVICE_UNAVAILABLE, url
            assert failed.json()["detail"], url
            assert failed.json()["renewable"] is False, url
            assert "internal storage details" not in failed.text, url
        failed_zip = await client.post(email_url, data=zip_campaign)
        assert failed_zip.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "internal storage details" not in failed_zip.text
