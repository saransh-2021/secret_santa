"""Tests for FastAPI participant JSON API, rate limiting, and security headers."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx
import pytest
from itsdangerous import TimestampSigner, URLSafeTimedSerializer
from pydantic import SecretStr

import cli
from backend.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    API_PREFIX,
    BASE62_PIN_LENGTH,
    CHECK_IN_SPECS,
    HEADER_CACHE_CONTROL,
    HEADER_CSP,
    HEADER_REFERRER_POLICY,
    HEADER_X_CONTENT_TYPE_OPTIONS,
    HEADER_X_FRAME_OPTIONS,
    MAX_CREDENTIAL_INPUT_LENGTH,
    RECOVERY_POLL_SECONDS,
    REGISTRATION_PIN_RATE_LIMIT_MAX_ATTEMPTS,
    ROUTE_CHECK_IN_EMAIL,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_DISPATCH_STATUS,
    ROUTE_FORGOT_PIN,
    ROUTE_RECEIPT_EMAIL,
    ROUTE_RECEIPT_STATUS,
    ROUTE_REGISTER,
    ROUTE_REGISTER_EDIT,
    ROUTE_REGISTER_LOOKUP,
    ROUTE_RESEND_CHECK_IN,
    ROUTE_RESEND_DISPATCH,
    ROUTE_RESEND_RECEIPT,
    ROUTE_REVEAL,
    AppEnv,
    CheckInPurpose,
    DispatchAnswer,
    EmailWorkerPlugin,
    OrganizerCommand,
    ParticipantStatus,
    RecoveryKind,
)
from backend.database import ManifestStorageError
from backend.database.repository import RelationalManifestRepository
from backend.email import EmailTransportError
from backend.main import create_app
from backend.models.domain import (
    DrawManifest,
    EncryptedEntry,
    EnvironmentSettings,
    ParticipantInput,
)
from backend.security.check_in_email import create_check_in_update_link
from backend.security.dispatch_email import create_check_in_email_link, create_dispatch_email_link
from backend.security.mfa import (
    create_check_in_token,
    create_dispatch_token,
    parse_dispatch_token,
    verify_dispatch_token,
)
from backend.services import mailer
from backend.services.email_worker import EmailQueueWorker
from backend.services.matcher import DrawGenerationBundle, generate_verified_draw
from backend.settings import AppSettings
from backend.tests.fakes import (
    TEST_COOLDOWN_SECONDS,
    InMemoryDatabasePlugin,
    InMemoryDriver,
    InMemoryEmailPlugin,
    InMemoryRecoveryQueue,
)
from backend.tests.test_admin_routes import _database

API_HEADERS = {"Origin": "http://testserver", "X-Requested-With": "XMLHttpRequest"}


def _sample_participants() -> list[ParticipantInput]:
    """Return three fake participants used across these tests."""
    return [
        ParticipantInput(
            giver_id="p_001",
            name="johndoe",
            email="johndoe@example.com",
            address="101 Maple Street, Apt 3B",
            phone="9876543210",
            interests="Mechanical keyboards, dark roast coffee",
            please_avoid="Scented candles",
        ),
        ParticipantInput(
            giver_id="p_002",
            name="janedoe",
            email="janedoe@example.com",
            address="202 Cedar Avenue, Floor 5",
            phone="9876543211",
            interests="Watercolor sketchbooks",
            please_avoid="",
        ),
        ParticipantInput(
            giver_id="p_003",
            name="alexroe",
            email="alexroe@example.com",
            address="303 Pine Boulevard",
            phone="9876543212",
            interests="",
            please_avoid="Peanuts",
        ),
    ]


async def _setup_draw(
    _tmp_path: Path,
    participants: list[ParticipantInput] | None = None,
) -> tuple[AppSettings, RelationalManifestRepository, DrawGenerationBundle, InMemoryDriver]:
    """Build test settings, make a verified draw and store it in a fresh repository."""
    driver = InMemoryDriver()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr("m" * 40),
    )
    bundle = generate_verified_draw(
        participants or _sample_participants(),
        settings,
        pbkdf2_iterations=1_000,
    )
    repo = driver.fresh_repository()
    await repo.initialize_manifest(bundle.manifest)
    return settings, repo, bundle, driver


def _email_token(settings: AppSettings, manifest: DrawManifest, answer: DispatchAnswer) -> str:
    """Return the token from a dispatch email link for the first giver."""
    link = create_dispatch_email_link(
        settings=settings, draw_id=manifest.draw_id, giver_id="p_001", answer=answer
    )
    return urlsplit(link).fragment


def _check_in_email_token(
    settings: AppSettings,
    manifest: DrawManifest,
    answer: DispatchAnswer,
    purpose: CheckInPurpose,
) -> str:
    """Return a purpose-scoped email token for the first giver."""
    link = create_check_in_email_link(
        settings=settings,
        draw_id=manifest.draw_id,
        giver_id="p_001",
        answer=answer,
        purpose=purpose,
    )
    return urlsplit(link).fragment


@pytest.mark.parametrize(
    ("answer", "expected_choice"),
    [(DispatchAnswer.YES, True), (DispatchAnswer.NO, False)],
)
async def test_email_preview_never_records_an_answer(
    tmp_path: Path, answer: DispatchAnswer, expected_choice: bool
) -> None:
    """Previewing an email link shows the choice but never saves an answer."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    original = bundle.manifest.model_copy(deep=True)
    token = _email_token(settings, original, answer)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    route = API_PREFIX + ROUTE_DISPATCH_EMAIL
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        page = await client.get(route)
        assert page.status_code == HTTPStatus.OK
        assert page.json()["choice"] is None
        preview = await client.post(route, data={"dispatch_token": token})
        assert preview.status_code == HTTPStatus.OK
        assert preview.json()["choice"] is expected_choice
        assert token not in preview.text
        assert not any(entry.giver_name in preview.text for entry in original.entries)
        invalid = await client.post(route, data={"dispatch_token": "invalid"})
        assert invalid.status_code == HTTPStatus.FORBIDDEN
    assert await repo.fetch_manifest() == original


async def test_receipt_status_supports_pin_and_one_way_email_confirmation(
    tmp_path: Path,
) -> None:
    """The recipient can answer by PIN and email cannot downgrade a confirmed receipt."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    await repo.mark_receipt_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=["p_001"],
        arrival_date_label="Dec 24th",
    )
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        revealed = await client.post(
            API_PREFIX + ROUTE_REVEAL,
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert revealed.status_code == HTTPStatus.OK
        assert revealed.json()["receipt_visible"] is True
        assert revealed.json()["receipt_request"]["arrival_date_label"] == "Dec 24th"

        pin_result = await client.post(
            API_PREFIX + ROUTE_RECEIPT_STATUS,
            data={
                "giver_id": "p_001",
                "pin": bundle.pins_by_giver_id["p_001"],
                "received": DispatchAnswer.NO,
            },
        )
        assert pin_result.status_code == HTTPStatus.OK
        assert pin_result.json()["received"] is False

        yes = _check_in_email_token(
            settings, bundle.manifest, DispatchAnswer.YES, CheckInPurpose.RECEIPT
        )
        no = _check_in_email_token(
            settings, bundle.manifest, DispatchAnswer.NO, CheckInPurpose.RECEIPT
        )
        route = API_PREFIX + ROUTE_RECEIPT_EMAIL
        preview = await client.post(route, data={"receipt_token": yes})
        assert preview.status_code == HTTPStatus.OK
        assert preview.json()["choice"] is True
        confirmed = await client.post(route, data={"receipt_token": yes, "confirm": "1"})
        assert confirmed.status_code == HTTPStatus.OK
        downgraded = await client.post(route, data={"receipt_token": no, "confirm": "1"})
        assert downgraded.status_code == HTTPStatus.OK
        assert "already marked as received" in downgraded.json()["message"]

    saved = await repo.fetch_manifest()
    assert saved is not None
    assert saved.entries[0].received is True
    assert saved.entries[0].received_at


async def test_dispatch_and_receipt_tokens_are_not_interchangeable(tmp_path: Path) -> None:
    """Purpose-specific salts and prefixes reject cross-route authentication."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    for mark in (repo.mark_dispatch_requested, repo.mark_receipt_requested):
        await mark(
            draw_id=bundle.manifest.draw_id,
            giver_ids=["p_001"],
            arrival_date_label="Dec 24th",
        )
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    key = settings.admin_session_secret.get_secret_value()
    receipt_token = create_check_in_token(
        secret_key=key,
        draw_id=bundle.manifest.draw_id,
        giver_id="p_001",
        purpose=CheckInPurpose.RECEIPT,
    )
    dispatch_token = create_check_in_token(
        secret_key=key,
        draw_id=bundle.manifest.draw_id,
        giver_id="p_001",
        purpose=CheckInPurpose.DISPATCH,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        dispatch_on_receipt = await client.post(
            API_PREFIX + ROUTE_RECEIPT_STATUS,
            data={"giver_id": "p_001", "receipt_token": dispatch_token, "received": "yes"},
        )
        receipt_on_dispatch = await client.post(
            API_PREFIX + ROUTE_DISPATCH_STATUS,
            data={"giver_id": "p_001", "dispatch_token": receipt_token, "dispatched": "yes"},
        )
        assert dispatch_on_receipt.status_code == HTTPStatus.FORBIDDEN
        assert receipt_on_dispatch.status_code == HTTPStatus.FORBIDDEN


async def test_combined_update_link_previews_both_stages_and_confirms_one(
    tmp_path: Path,
) -> None:
    """A combined fragment preview is read-only and requires an explicit stage and answer."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    entry = bundle.manifest.entries[0]
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=[entry.giver_id],
        arrival_date_label="Dec 21st",
    )
    await repo.mark_receipt_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=[entry.giver_id],
        arrival_date_label="Dec 24th",
    )
    link = create_check_in_update_link(
        settings=settings,
        draw_id=bundle.manifest.draw_id,
        giver_id=entry.giver_id,
        purposes=(CheckInPurpose.DISPATCH, CheckInPurpose.RECEIPT),
    )
    token = urlsplit(link).fragment
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        route = API_PREFIX + ROUTE_CHECK_IN_EMAIL
        preview = await client.post(route, data={"check_in_token": token})
        assert preview.status_code == HTTPStatus.OK
        assert preview.json()["purposes"] == ["dispatch", "receipt"]
        unchanged = await repo.fetch_manifest()
        assert unchanged is not None
        assert unchanged.entries[0].dispatched is None
        assert unchanged.entries[0].received is None

        confirm = await client.post(
            route,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
            },
        )
        assert confirm.status_code == HTTPStatus.OK
        saved = await repo.fetch_manifest()
        assert saved is not None
        assert saved.entries[0].dispatched is None
        assert saved.entries[0].received is True


async def test_expired_combined_link_renews_only_its_original_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired receipt-only token cannot widen renewal to include dispatch."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    entry = bundle.manifest.entries[0]
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=[entry.giver_id],
        arrival_date_label="Dec 21st",
    )
    await repo.mark_receipt_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=[entry.giver_id],
        arrival_date_label="Dec 24th",
    )
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr("backend.security.check_in_email.time.time", lambda: 1)
        link = create_check_in_update_link(
            settings=settings,
            draw_id=bundle.manifest.draw_id,
            giver_id=entry.giver_id,
            purposes=(CheckInPurpose.RECEIPT,),
        )
    database = _database(repo)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        route = API_PREFIX + ROUTE_CHECK_IN_EMAIL
        token = urlsplit(link).fragment
        preview = await client.post(route, data={"check_in_token": token})
        assert preview.status_code == HTTPStatus.FORBIDDEN
        assert preview.json()["renewable"] is True

        renewed = await client.post(route, data={"check_in_token": token, "resend": "1"})
        assert renewed.status_code == HTTPStatus.ACCEPTED
        relay.assert_not_awaited()
        message = await _process_one_queued_email(settings, database)
        assert message.html_body.count(f"{ROUTE_CHECK_IN_EMAIL}#") == 1
        assert ROUTE_RECEIPT_EMAIL not in message.html_body
        assert "Have you received your gift?" in message.plain_body
        assert "Gift dispatch" not in message.plain_body


async def test_expired_completed_combined_link_reports_caught_up_without_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completed participant sees no renewal action from an expired signed link."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    entry = bundle.manifest.entries[0]
    await repo.mark_receipt_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=[entry.giver_id],
        arrival_date_label="Dec 24th",
    )
    await repo.record_receipt_status(
        entry.giver_id,
        received=True,
        updated_at_iso="2026-12-18T10:00:00+00:00",
    )
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr("backend.security.check_in_email.time.time", lambda: 1)
        link = create_check_in_update_link(
            settings=settings,
            draw_id=bundle.manifest.draw_id,
            giver_id=entry.giver_id,
            purposes=(CheckInPurpose.RECEIPT,),
        )
    app = create_app(
        settings=settings,
        database=_database(repo),
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={"check_in_token": urlsplit(link).fragment, "resend": "1"},
        )

    assert response.status_code == HTTPStatus.OK
    assert response.json()["purposes"] == []
    assert response.json()["message"] == (
        "You're all caught up. There are no pending requests from the organizer, "
        "so no new check-in email will be sent."
    )


async def test_unified_resend_sends_one_link_for_only_unanswered_check_ins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One update email includes only open questions whose answer is not true."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    entry = bundle.manifest.entries[0]
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=[entry.giver_id],
        arrival_date_label="Dec 21st",
    )
    await repo.mark_receipt_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=[entry.giver_id],
        arrival_date_label="Dec 24th",
    )
    database = _database(repo)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        route = API_PREFIX + ROUTE_RESEND_CHECK_IN
        dispatch = await client.post(
            route,
            data={"email": entry.giver_email, "check_in_scope": "receipt"},
        )
        assert dispatch.status_code == HTTPStatus.ACCEPTED
        relay.assert_not_awaited()
        message = await _process_one_queued_email(settings, database)
        assert message.html_body.count(f"{ROUTE_CHECK_IN_EMAIL}#") == 1
        assert "Gift dispatch" in message.plain_body
        assert "Gift receipt" in message.plain_body
        assert ROUTE_DISPATCH_EMAIL not in message.html_body

    relay.reset_mock()
    await repo.record_dispatch_status(
        entry.giver_id,
        dispatched=True,
        updated_at_iso="2026-12-18T10:00:00+00:00",
    )
    database = _database(repo)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        receipt = await client.post(route, data={"email": entry.giver_email})
        assert receipt.status_code == HTTPStatus.ACCEPTED
        relay.assert_not_awaited()
        message = await _process_one_queued_email(settings, database)
        assert message.html_body.count(f"{ROUTE_CHECK_IN_EMAIL}#") == 1
        assert ROUTE_RECEIPT_EMAIL not in message.html_body
        assert "Have you received your gift?" in message.plain_body
        assert "Gift dispatch" not in message.plain_body

    relay.reset_mock()
    await repo.record_receipt_status(
        entry.giver_id,
        received=True,
        updated_at_iso="2026-12-18T11:00:00+00:00",
    )
    await repo.record_dispatch_status(
        entry.giver_id,
        dispatched=False,
        updated_at_iso="2026-12-18T12:00:00+00:00",
    )
    database = _database(repo)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        dispatch_only = await client.post(route, data={"email": entry.giver_email})
        assert dispatch_only.status_code == HTTPStatus.ACCEPTED
        relay.assert_not_awaited()
        message = await _process_one_queued_email(settings, database)
        assert message.html_body.count(f"{ROUTE_CHECK_IN_EMAIL}#") == 1
        assert ROUTE_DISPATCH_EMAIL not in message.html_body
        assert "Have you dispatched your gift?" in message.plain_body
        assert "Gift receipt" not in message.plain_body

    relay.reset_mock()
    await repo.record_dispatch_status(
        entry.giver_id,
        dispatched=True,
        updated_at_iso="2026-12-18T13:00:00+00:00",
    )
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        complete = await client.post(route, data={"email": entry.giver_email})
        assert complete.status_code == HTTPStatus.ACCEPTED
        assert "If you're all caught up, no new check-in email will be sent." in complete.text
        relay.assert_not_awaited()


async def test_receipt_resend_requires_delivered_request_and_uses_generic_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Receipt resend cannot open the panel early and has the same response for every address."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    database = _database(repo)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    route = API_PREFIX + ROUTE_RESEND_RECEIPT
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        blocked = await client.post(route, data={"email": "p_001@example.com"})
        assert blocked.status_code == HTTPStatus.ACCEPTED
        relay.assert_not_awaited()
        original = await repo.fetch_manifest()
        assert original is not None
        assert await database.recovery_queue.ready_jobs(original, retry_failed=False) == []

        await repo.mark_receipt_requested(
            draw_id=bundle.manifest.draw_id,
            giver_ids=["p_001"],
            arrival_date_label="Dec 24th",
        )
        accepted = await client.post(route, data={"email": bundle.manifest.entries[0].giver_email})
        assert accepted.status_code == HTTPStatus.ACCEPTED
        relay.assert_not_awaited()
        current = await repo.fetch_manifest()
        assert current is not None
        jobs = await database.recovery_queue.ready_jobs(current, retry_failed=False)
        assert [(job.giver_id, job.kind) for job in jobs] == [
            (bundle.manifest.entries[0].giver_id, RecoveryKind.RECEIPT)
        ]
        message = await _process_one_queued_email(settings, database)
        assert message.html_body.count(f"{ROUTE_CHECK_IN_EMAIL}#") == 1
        assert ROUTE_RECEIPT_EMAIL not in message.html_body
        assert "dispatch" not in message.plain_body.lower()


async def test_email_expiry_between_preview_and_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link that expires after the preview is refused on confirm and nothing is saved."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    token = _email_token(settings, bundle.manifest, DispatchAnswer.YES)
    route = API_PREFIX + ROUTE_DISPATCH_EMAIL
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        data = {"dispatch_token": token}
        preview = await client.post(route, data=data)
        assert preview.status_code == HTTPStatus.OK
        now += settings.dispatch_email_max_age_seconds + 1
        result = await client.post(route, data={**data, "confirm": "1"})
        assert result.status_code == HTTPStatus.FORBIDDEN
        assert token not in result.text
        assert "expired" in result.json()["detail"]
    assert await repo.fetch_manifest() == bundle.manifest


def _mock_relay(settings: AppSettings, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Configure the mail relay in settings and replace its send call with a mock."""
    settings.google_script_webhook_url = "https://script.google.com/macros/s/example/exec"
    settings.google_script_secret = SecretStr(secrets.token_urlsafe())
    settings.test_safe_recipient_override = ""
    settings.portal_base_url = "https://example.com"
    relay = AsyncMock(return_value=1)
    monkeypatch.setattr(mailer, "dispatch_messages_via_google_script", relay)
    return relay


async def _process_one_queued_email(
    settings: AppSettings, database: InMemoryDatabasePlugin
) -> mailer.PreparedEmail:
    """Process and return the one queued participant email."""
    email = InMemoryEmailPlugin()
    worker = EmailQueueWorker(
        settings,
        database=database,
        email=email,
        pbkdf2_iterations=1_000,
    )
    counts = await worker.process()
    assert counts.sent == 1
    assert len(email.sent_batches) == 1
    (message,) = email.sent_batches[0]
    return message


async def test_forgot_pin_uses_injected_email_plugin(tmp_path: Path) -> None:
    """Injected email delivery handles participant recovery without monkey-patching."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    settings.test_safe_recipient_override = ""
    email = InMemoryEmailPlugin()
    app = create_app(
        settings=settings,
        database=_database(repo),
        email=email,
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            API_PREFIX + ROUTE_FORGOT_PIN,
            data={"email": bundle.manifest.entries[0].giver_email},
        )
    assert response.status_code == HTTPStatus.ACCEPTED
    assert len(email.sent_batches) == 1
    assert len(email.sent_batches[0]) == 1


@pytest.mark.parametrize("route", [ROUTE_FORGOT_PIN, ROUTE_RESEND_DISPATCH])
async def test_recovery_queues_for_active_or_offline_registered_worker(
    tmp_path: Path, route: str
) -> None:
    """Participant mail queues while a registered worker is active or offline."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    settings.google_script_webhook_url = ""
    settings.google_script_secret = SecretStr("")
    if route == ROUTE_RESEND_DISPATCH:
        await repo.mark_dispatch_requested(
            draw_id=bundle.manifest.draw_id,
            giver_ids=("p_001", "p_002"),
            arrival_date_label=settings.target_arrival(),
        )
    database = _database(repo)
    row = EnvironmentSettings.from_app_settings(settings).model_copy(
        update={
            "email_worker_plugin": EmailWorkerPlugin.SMTP,
            "email_worker_checked_at": datetime.now(UTC),
        }
    )
    settings.apply_environment_settings(row)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        queued = await client.post(
            API_PREFIX + route,
            data={"email": bundle.manifest.entries[0].giver_email},
        )
    assert queued.status_code == HTTPStatus.ACCEPTED

    stale = row.model_copy(
        update={"email_worker_checked_at": datetime.now(UTC) - timedelta(minutes=10)}
    )
    settings.apply_environment_settings(stale)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        offline_queued = await client.post(
            API_PREFIX + route,
            data={"email": bundle.manifest.entries[1].giver_email},
        )
    assert offline_queued.status_code == HTTPStatus.ACCEPTED
    jobs = await database.recovery_queue.ready_jobs(bundle.manifest, retry_failed=False)
    assert {job.giver_id for job in jobs} == {"p_001", "p_002"}


async def test_partial_apps_script_configuration_still_queues_durably(tmp_path: Path) -> None:
    """An incomplete Apps Script configuration cannot prevent durable queue acceptance."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    settings.google_script_webhook_url = "https://script.google.com/macros/s/test/exec"
    settings.google_script_secret = SecretStr("")
    settings.apply_environment_settings(
        EnvironmentSettings.from_app_settings(settings).model_copy(
            update={
                "email_worker_plugin": EmailWorkerPlugin.SMTP,
                "email_worker_checked_at": datetime.now(UTC),
            }
        )
    )
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            API_PREFIX + ROUTE_FORGOT_PIN,
            data={"email": bundle.manifest.entries[0].giver_email},
        )
    assert response.status_code == HTTPStatus.ACCEPTED


async def test_portal_dispatch_resend_requires_individual_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resend mails only a giver with an open request and gives every caller one reply."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    database = _database(repo)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    first, second, _ = bundle.manifest.entries
    route = API_PREFIX + ROUTE_RESEND_DISPATCH
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        home = await client.get("/api/")
        assert home.status_code == HTTPStatus.OK
        assert (await client.get(route)).status_code == HTTPStatus.OK
        data = {"email": first.giver_email.upper()}
        before = await client.post(route, data=data)
        assert before.status_code == HTTPStatus.ACCEPTED
        relay.assert_not_awaited()
        await repo.mark_dispatch_requested(
            draw_id=bundle.manifest.draw_id,
            giver_ids=(first.giver_id,),
            arrival_date_label="Dec 21st",
        )
        original = await repo.fetch_manifest()
        assert original is not None
        for address in (second.giver_email, "unknown@example.com", data["email"], data["email"]):
            result = await client.post(route, data={"email": address})
            assert result.status_code == before.status_code
            assert result.text == before.text
        relay.assert_not_awaited()
        jobs = await database.recovery_queue.ready_jobs(original, retry_failed=False)
        assert [(job.giver_id, job.kind) for job in jobs] == [
            (first.giver_id, RecoveryKind.DISPATCH)
        ]
        email = InMemoryEmailPlugin()
        worker = EmailQueueWorker(settings, database=database, email=email, pbkdf2_iterations=1_000)
        assert (await worker.process()).sent == 1
        (message,) = email.sent_batches[0]
        assert message.to == first.giver_email
        assert "Dec 21st" in message.plain_body
        assert message.html_body.count(f"{ROUTE_CHECK_IN_EMAIL}#") == 1
        assert ROUTE_DISPATCH_EMAIL not in message.html_body
        assert await repo.fetch_manifest() == original


def _enable_outlook(
    settings: AppSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncMock:
    """Turn on Outlook recovery with the relay off and return a mocked Outlook send."""
    settings.google_script_webhook_url = ""
    settings.google_script_secret = SecretStr("")
    settings.portal_base_url = "https://example.com"
    settings.test_safe_recipient_override = ""
    settings.database_url = SecretStr(f"sqlite:///{(tmp_path / 'mail.db').as_posix()}")
    settings._runtime_environment = settings._runtime_environment.model_copy(
        update={
            "email_worker_plugin": EmailWorkerPlugin.OUTLOOK,
            "email_worker_checked_at": datetime.now(UTC),
        }
    )
    outlook = AsyncMock(return_value=1)
    plugin = InMemoryEmailPlugin()
    monkeypatch.setattr(plugin, "send_messages", outlook)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "build_email_plugin", lambda *_args, **_kwargs: plugin)
    return outlook


async def test_outlook_requests_survive_restart_and_redeem_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queued Outlook requests persist across restarts and each recovery link works once."""
    settings, repo, bundle, driver = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    outlook = _enable_outlook(settings, tmp_path, monkeypatch)
    entry = bundle.manifest.entries[0]
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id, giver_ids=(entry.giver_id,), arrival_date_label="Dec 21st"
    )
    await repo.mark_receipt_requested(
        draw_id=bundle.manifest.draw_id, giver_ids=(entry.giver_id,), arrival_date_label="Dec 24th"
    )
    await repo.flush()
    original = await repo.fetch_manifest()
    monkeypatch.setattr(
        cli, "build_database", lambda config: InMemoryDatabasePlugin(driver=driver, manifests=repo)
    )

    def portal() -> httpx.AsyncClient:
        """Return a client for a freshly started app on the shared storage."""
        app = create_app(
            settings=settings,
            database=InMemoryDatabasePlugin(driver=driver, manifests=repo),
            pbkdf2_iterations=1_000,
        )
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Origin": "http://test", "X-Requested-With": "XMLHttpRequest"},
        )

    for _ in range(2):
        async with portal() as client:
            for route in (
                API_PREFIX + ROUTE_FORGOT_PIN,
                API_PREFIX + ROUTE_RESEND_DISPATCH,
                API_PREFIX + ROUTE_RESEND_RECEIPT,
            ):
                result = await client.post(route, data={"email": entry.giver_email})
                assert result.status_code == HTTPStatus.ACCEPTED
                assert "queued" in result.json()["message"]
                unknown = await client.post(route, data={"email": "unknown@example.com"})
                assert unknown.text == result.text
    relay.assert_not_awaited()
    outlook.assert_not_awaited()
    command = [OrganizerCommand.PROCESS_EMAIL_REQUESTS, "--outlook-send"]
    assert await asyncio.to_thread(cli.main, command) == 0
    assert await asyncio.to_thread(cli.main, command) == 0
    assert outlook.await_count == 3
    messages = [call.args[0][0] for call in outlook.await_args_list]
    assert all(message.to == entry.giver_email for message in messages)
    dispatch = next(msg for msg in messages if "Have you dispatched your gift?" in msg.plain_body)
    assert "Dec 21st" in dispatch.plain_body
    assert ROUTE_CHECK_IN_EMAIL in dispatch.html_body
    receipt = next(msg for msg in messages if "Have you received your gift?" in msg.plain_body)
    assert "Dec 24th" in receipt.plain_body
    assert ROUTE_CHECK_IN_EMAIL in receipt.html_body
    recovery = next(msg for msg in messages if msg not in {dispatch, receipt})
    link = urlsplit(next(word for word in recovery.plain_body.split() if word.startswith("https:")))
    assert link.fragment
    pin = bundle.pins_by_giver_id[entry.giver_id]
    assert pin not in recovery.plain_body + recovery.html_body
    async with portal() as client:
        responses = await asyncio.gather(
            *(client.post(API_PREFIX + link.path, data={"token": link.fragment}) for _ in range(2))
        )
        assert sorted(result.status_code for result in responses) == [
            HTTPStatus.OK,
            HTTPStatus.FORBIDDEN,
        ]
        assert sum(result.json().get("pin") == pin for result in responses) == 1
    assert await repo.fetch_manifest() == original


@pytest.mark.parametrize("com_failure", [False, True])
async def test_outlook_watch_failure_needs_explicit_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    com_failure: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed Outlook send is not retried until the organizer asks for a retry."""
    settings, repo, bundle, driver = await _setup_draw(tmp_path)
    outlook = _enable_outlook(settings, tmp_path, monkeypatch)
    monkeypatch.setattr(
        cli, "build_database", lambda config: InMemoryDatabasePlugin(driver=driver, manifests=repo)
    )
    queue = driver.queue
    manifest = bundle.manifest
    first = manifest.entries[0]
    assert await queue.enqueue(manifest, first.giver_id, RecoveryKind.PIN)
    outlook.return_value = 0
    if com_failure:
        outlook.side_effect = EmailTransportError("Outlook send failed.")
    command = [OrganizerCommand.PROCESS_EMAIL_REQUESTS, "--outlook-send"]
    with pytest.raises(SystemExit):
        cli.main([OrganizerCommand.WATCH_EMAIL_REQUESTS])
    with patch.object(cli, "asyncio", wraps=asyncio) as event_loop:
        event_loop.sleep = AsyncMock(side_effect=KeyboardInterrupt)
        assert (
            await asyncio.to_thread(
                cli.main, [OrganizerCommand.WATCH_EMAIL_REQUESTS, "--outlook-send"]
            )
            == 130
        )
        event_loop.sleep.assert_awaited_once_with(RECOVERY_POLL_SECONDS)
    outlook.assert_awaited_once()
    assert outlook.await_args is not None
    email = outlook.await_args.args[0][0]
    link = urlsplit(next(word for word in email.plain_body.split() if word.startswith("https:")))
    assert await queue.consume(manifest, link.fragment) is None
    now = time.time() + settings.recovery_email_cooldown_seconds + 1
    monkeypatch.setattr(time, "time", lambda: now)
    capsys.readouterr()
    assert await asyncio.to_thread(cli.main, command) == 0
    assert "awaiting_retry=1" in capsys.readouterr().out
    outlook.assert_awaited_once()
    outlook.side_effect = None
    outlook.return_value = 1
    assert await asyncio.to_thread(cli.main, [*command, "--retry-failed"]) == 0
    assert outlook.await_count == 2
    assert await queue.consume(manifest, link.fragment) is None
    assert await queue.pending(manifest, retry_failed=True) == []


async def test_outlook_queue_outage_does_not_confirm_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the queue is down, known and unknown emails both get an error, not 'queued'."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    outlook = _enable_outlook(settings, tmp_path, monkeypatch)
    queue = InMemoryRecoveryQueue(environment=AppEnv.TEST, cooldown_seconds=TEST_COOLDOWN_SECONDS)
    queue.available = False
    app = create_app(
        settings=settings,
        database=InMemoryDatabasePlugin(driver=InMemoryDriver(queue=queue), manifests=repo),
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        for address in (bundle.manifest.entries[0].giver_email, "unknown@example.com"):
            result = await client.post(API_PREFIX + ROUTE_FORGOT_PIN, data={"email": address})
            assert result.status_code == HTTPStatus.SERVICE_UNAVAILABLE
            assert "contact your organizer" in result.json()["detail"]
            assert "queued" not in result.text
    outlook.assert_not_awaited()


@pytest.mark.parametrize("purpose", list(CheckInPurpose))
async def test_expired_link_queues_fresh_choices_only_on_explicit_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    purpose: CheckInPurpose,
) -> None:
    """An expired purpose link queues fresh choices only after explicit renewal."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    database = _database(repo)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    spec = CHECK_IN_SPECS[purpose]
    token = _check_in_email_token(settings, bundle.manifest, DispatchAnswer.NO, purpose)
    route = API_PREFIX + spec.email_route
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        data = {spec.token_form_field: token, "resend": "1", "email": "ignored@example.com"}
        fresh = await client.post(route, data=data)
        assert fresh.status_code == HTTPStatus.BAD_REQUEST
        max_age = int(getattr(settings, spec.email_max_age_setting))
        now += max_age + 1
        invalid = await client.post(route, data={**data, spec.token_form_field: "bad"})
        assert invalid.status_code == HTTPStatus.FORBIDDEN
        blocked = await client.post(route, data=data)
        assert blocked.status_code == HTTPStatus.FORBIDDEN
        if purpose == CheckInPurpose.DISPATCH:
            await repo.mark_dispatch_requested(
                draw_id=bundle.manifest.draw_id,
                giver_ids=("p_001",),
                arrival_date_label=settings.reveal_date_label,
            )
        else:
            await repo.mark_receipt_requested(
                draw_id=bundle.manifest.draw_id,
                giver_ids=("p_001",),
                arrival_date_label=settings.reveal_date_label,
            )
        original = await repo.fetch_manifest()
        assert original is not None
        preview = await client.post(route, data={spec.token_form_field: token})
        assert preview.status_code == HTTPStatus.FORBIDDEN
        assert preview.json()["renewable"] is True
        relay.assert_not_awaited()
        result = await client.post(route, data=data)
        assert result.status_code == HTTPStatus.ACCEPTED
        assert token not in result.text
        assert "queued" in result.text.lower()
        repeat = await client.post(route, data=data)
        assert repeat.status_code == HTTPStatus.TOO_MANY_REQUESTS
        relay.assert_not_awaited()
        jobs = await database.recovery_queue.ready_jobs(original, retry_failed=False)
        assert [(job.giver_id, job.kind) for job in jobs] == [
            (bundle.manifest.entries[0].giver_id, spec.recovery_kind)
        ]
    assert await repo.fetch_manifest() == original


async def test_expired_dispatch_preview_checks_signature_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Previewing an expired link verifies the signature once and sends no mail."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    token = _email_token(settings, bundle.manifest, DispatchAnswer.YES)
    now += settings.dispatch_email_max_age_seconds + 1
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        with patch.object(
            URLSafeTimedSerializer, "loads", autospec=True, side_effect=URLSafeTimedSerializer.loads
        ) as loads:
            result = await client.post(
                API_PREFIX + ROUTE_DISPATCH_EMAIL, data={"dispatch_token": token}
            )
    assert result.status_code == HTTPStatus.FORBIDDEN
    assert result.json()["renewable"] is False
    relay.assert_not_awaited()
    assert loads.call_count == 1


async def test_pin_recovery_uses_registered_inbox_and_requires_one_time_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PIN recovery mails the registered inbox and the link shows the PIN only once."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    settings.test_safe_recipient_override = ""
    settings.portal_base_url = "https://example.com"
    email = InMemoryEmailPlugin()
    app = create_app(
        settings=settings,
        database=_database(repo),
        email=email,
        pbkdf2_iterations=1_000,
    )
    entry = bundle.manifest.entries[0]
    pin = bundle.pins_by_giver_id[entry.giver_id]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        assert (await client.get("/api/")).status_code == HTTPStatus.OK
        form = await client.get("/api/forgot-pin")
        assert form.status_code == HTTPStatus.OK
        unknown = await client.post("/api/forgot-pin", data={"email": "notregistered@example.com"})
        assert email.sent_batches == []
        data = {"email": entry.giver_email.upper(), "giver_id": "p_002"}
        accepted = await client.post("/api/forgot-pin", data=data)
        duplicate = await client.post("/api/forgot-pin", data=data)
        assert accepted.status_code == HTTPStatus.ACCEPTED
        assert unknown.text == accepted.text == duplicate.text
        assert pin not in accepted.text
        assert entry.giver_email not in accepted.text
        assert len(email.sent_batches) == 1
        (message,) = email.sent_batches[0]
        assert message.to == entry.giver_email
        assert pin not in message.html_body + message.plain_body
        assert message.html_body.count(f"Hi <strong>{entry.giver_name}</strong>,") == 1
        assert "60 minutes" in message.plain_body
        url = next(word for word in message.plain_body.split() if word.startswith("https://"))
        assert url in message.html_body
        link = urlsplit(url)
        assert link.fragment
        assert not link.query
        api_link_path = API_PREFIX + link.path
        landing = await client.get(api_link_path)
        assert landing.status_code == HTTPStatus.OK
        assert landing.json()["pin"] is None
        assert pin not in landing.text
        invalid = await client.post(api_link_path, data={"token": "bad"})
        assert invalid.status_code == HTTPStatus.FORBIDDEN
        assert pin not in invalid.text
        result = await client.post(api_link_path, data={"token": link.fragment})
        assert result.status_code == HTTPStatus.OK
        assert "no-store" in result.headers[HEADER_CACHE_CONTROL]
        assert result.json()["pin"] == pin
        assert link.fragment not in result.text
        assert not any(person.address in result.text for person in _sample_participants())
        replay = await client.post(api_link_path, data={"token": link.fragment})
        assert replay.status_code == HTTPStatus.FORBIDDEN
        assert pin not in replay.text
    assert await repo.fetch_manifest() == bundle.manifest


async def test_recovery_uses_configured_expiry_and_client_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recovery honours the configured link lifetime and per-client request limit."""
    monkeypatch.setenv("PIN_RECOVERY_MINUTES", "2")
    monkeypatch.setenv("RECOVERY_IP_MAX_REQUESTS", "1")
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    settings.portal_base_url = "https://example.com"
    email = InMemoryEmailPlugin()
    app = create_app(
        settings=settings,
        database=_database(repo),
        email=email,
        pbkdf2_iterations=1_000,
    )
    now = 100.0
    monkeypatch.setattr("backend.services.recovery.monotonic", lambda: now)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        data = {"email": bundle.manifest.entries[0].giver_email}
        assert (await client.post("/api/forgot-pin", data=data)).status_code == HTTPStatus.ACCEPTED
        assert len(email.sent_batches) == 1
        (message,) = email.sent_batches[0]
        assert "2 minutes" in message.plain_body
        response = await client.post(API_PREFIX + ROUTE_RESEND_RECEIPT, data=data)
        assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
        link = urlsplit(
            next(word for word in message.plain_body.split() if word.startswith("https://"))
        )
        now += 121
        result = await client.post(API_PREFIX + link.path, data={"token": link.fragment})
        assert result.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize("reason", ["expired", "replaced", "undelivered"])
async def test_pin_recovery_invalidation_and_test_recipient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """A recovery link is dead once expired, replaced or unsent, and goes to the test inbox."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    settings.portal_base_url = "https://example.com"
    email = InMemoryEmailPlugin(failed_indexes=[0] if reason == "undelivered" else [])
    settings.test_safe_recipient_override = "preview@example.com"
    app = create_app(
        settings=settings,
        database=_database(repo),
        email=email,
        pbkdf2_iterations=1_000,
    )
    now = 100.0
    monkeypatch.setattr("backend.services.recovery.monotonic", lambda: now)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        await client.post("/api/forgot-pin", data={"email": bundle.manifest.entries[0].giver_email})
        assert len(email.sent_batches) == 1
        (message,) = email.sent_batches[0]
        assert message.to == settings.test_safe_recipient_override
        link = urlsplit(
            next(word for word in message.plain_body.split() if word.startswith("https://"))
        )
        if reason == "expired":
            now += settings.pin_recovery_seconds + 1
        elif reason == "replaced":
            replacement = generate_verified_draw(
                _sample_participants(),
                settings.model_copy(update={"deterministic_seed": 101}),
                pbkdf2_iterations=1_000,
            )
            await repo.initialize_manifest(replacement.manifest, force_reinitialize=True)
        result = await client.post(API_PREFIX + link.path, data={"token": link.fragment})
        assert result.status_code == HTTPStatus.FORBIDDEN
        assert bundle.pins_by_giver_id["p_001"] not in result.text


async def test_pin_recovery_without_registered_consumer_remains_queueable(tmp_path: Path) -> None:
    """The portal accepts recovery requests before any consumer first registers."""
    settings, repo, _, _ = await _setup_draw(tmp_path)
    settings.google_script_webhook_url = ""
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.get("/api/forgot-pin")
        assert response.status_code == HTTPStatus.OK


async def test_confirm_email_response_preserves_first_yes(tmp_path: Path) -> None:
    """Confirming from email records one answer for the token's giver and keeps a first yes."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    links = {choice: _email_token(settings, bundle.manifest, choice) for choice in DispatchAnswer}
    route = API_PREFIX + ROUTE_DISPATCH_EMAIL
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:

        async def confirm(choice: DispatchAnswer, expected: bool) -> str:
            """Confirm one choice, check the stored state and return the saved time."""
            response = await client.post(
                route,
                data={
                    "dispatch_token": links[choice],
                    "confirm": "1",
                    "giver_id": "p_002",
                    "dispatched": DispatchAnswer.YES,
                },
            )
            assert response.status_code == HTTPStatus.OK
            assert response.json()["choice"] is None
            assert links[choice] not in response.text
            stale = choice == DispatchAnswer.NO and expected
            assert ("already" if stale else "Thank you") in response.json()["message"]
            if stale:
                assert "portal" in response.json()["message"]
            manifest = await repo.fetch_manifest()
            assert manifest is not None
            assert manifest.verify_integrity()
            for entry in manifest.entries:
                if entry.giver_id != "p_001":
                    assert entry.dispatched is None
            target = next(entry for entry in manifest.entries if entry.giver_id == "p_001")
            assert target.dispatched is expected
            assert target.dispatched_at is not None
            return target.dispatched_at

        first_no = await confirm(DispatchAnswer.NO, False)
        assert await confirm(DispatchAnswer.NO, False) == first_no
        first_yes = await confirm(DispatchAnswer.YES, True)
        assert await confirm(DispatchAnswer.YES, True) == first_yes
        assert await confirm(DispatchAnswer.NO, True) == first_yes
        assert await repo.flush() is False
        stored = await repo.refresh_if_clean()
        assert stored is not None
        assert next(item for item in stored.entries if item.giver_id == "p_001").dispatched is True


async def test_confirm_email_response_does_not_hide_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A storage failure on confirm gives a 503 with no thank-you and no internal details."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async def unavailable(*args: object, **kwargs: object) -> None:
        """Fail every dispatch status write with a storage error."""
        raise ManifestStorageError("storage details")

    monkeypatch.setattr(repo, "record_dispatch_status", unavailable)
    route = API_PREFIX + ROUTE_DISPATCH_EMAIL
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        token = _email_token(settings, bundle.manifest, DispatchAnswer.YES)
        response = await client.post(route, data={"confirm": "1", "dispatch_token": token})
        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "storage details" not in response.text
        assert "Thank you" not in response.text
        invalid = await client.post(route, data={"confirm": "1", "dispatch_token": "invalid"})
        assert invalid.status_code == HTTPStatus.FORBIDDEN


def test_dispatch_claim_expires_and_is_bound_to_the_draw(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dispatch token fails for another draw and once its time limit has passed."""
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 100)
    token = create_dispatch_token(secret_key="k" * 40, draw_id="draw-1", giver_id="p_001")
    assert verify_dispatch_token(token, secret_key="k" * 40, draw_id="draw-1", giver_id="p_001")
    assert not verify_dispatch_token(token, secret_key="k" * 40, draw_id="draw-2", giver_id="p_001")
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 3701)
    assert not verify_dispatch_token(token, secret_key="k" * 40, draw_id="draw-1", giver_id="p_001")


async def test_dispatch_confirmation_is_bound_to_the_authenticated_participant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dispatch answer is accepted only for the signed-in giver and fails safely on errors."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=("p_001",),
        arrival_date_label=settings.reveal_date_label,
    )
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    pin = bundle.pins_by_giver_id["p_001"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        reveal = await client.post("/api/reveal", data={"giver_id": "p_001", "pin": pin})
        assert reveal.status_code == 200
        assert reveal.json()["dispatch_visible"] is True
        token = create_dispatch_token(
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id=bundle.manifest.draw_id,
            giver_id="p_001",
        )
        data = {"giver_id": "p_001", "dispatched": "yes", "dispatch_token": token}
        assert (
            await client.post("/api/dispatch-status", data={**data, "dispatched": "maybe"})
        ).status_code == 400
        assert (
            await client.post("/api/dispatch-status", data={**data, "giver_id": "p_002"})
        ).status_code == 403
        assert (
            await client.post("/api/dispatch-status", data={**data, "dispatch_token": token + "x"})
        ).status_code == 403
        assert (await client.post("/api/dispatch-status", data=data)).status_code == 200
        manifest = await repo.fetch_manifest()
        assert manifest is not None
        assert manifest.entries[0].dispatched is True
        assert manifest.entries[1].dispatched is None
        assert (
            await client.post(
                "/api/dispatch-status",
                data={"giver_id": "p_001", "pin": pin, "dispatched": "no"},
            )
        ).status_code == 200
        manifest = await repo.fetch_manifest()
        assert manifest is not None
        assert manifest.entries[0].dispatched is False

        async def fail_dispatch_update(
            giver_id: str, *, dispatched: bool, updated_at_iso: str
        ) -> EncryptedEntry:
            """Fail every dispatch status write with a storage error."""
            raise ManifestStorageError("storage unavailable")

        monkeypatch.setattr(repo, "record_dispatch_status", fail_dispatch_update)
        response = await client.post("/api/dispatch-status", data=data)
        assert response.status_code == 503
        assert "storage unavailable" not in response.text
        manifest = await repo.fetch_manifest()
        assert manifest is not None
        assert manifest.entries[0].dispatched is False


async def test_health_and_index_security_headers_and_zero_spoilers(tmp_path: Path) -> None:
    """Verify /health, /api/, disabled docs/SSR routes, and strict HTTP security headers."""
    settings, repo, _, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        health_resp = await client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "ok"
        assert HEADER_CSP in health_resp.headers
        assert health_resp.headers[HEADER_X_CONTENT_TYPE_OPTIONS] == "nosniff"
        assert health_resp.headers[HEADER_X_FRAME_OPTIONS] == "DENY"
        assert health_resp.headers[HEADER_REFERRER_POLICY] == "no-referrer"
        assert "no-store" in health_resp.headers[HEADER_CACHE_CONTROL]

        index_resp = await client.get("/api/")
        assert index_resp.status_code == 200
        names = [p["name"] for p in index_resp.json()["participants"]]
        assert names == ["johndoe", "janedoe", "alexroe"]
        assert "johndoe@example.com" not in index_resp.text
        assert "101 Maple Street" not in index_resp.text
        assert "9876543210" not in index_resp.text

        # Legacy SSR and obvious / unconfigured paths return 404 on FastAPI
        for hidden in ("/", "/register", "/reveal", "/admin", "/login", "/docs", "/openapi.json"):
            resp_404 = await client.get(hidden)
            assert resp_404.status_code == 404


async def test_reveal_consistency_across_multiple_visits_and_wrong_pin(tmp_path: Path) -> None:
    """Repeated POST /api/reveal with a valid PIN returns the same match and counts each view."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    pin_p1 = bundle.pins_by_giver_id["p_001"]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        bad_resp = await client.post(
            "/api/reveal",
            data={"giver_id": "p_001", "pin": "WrongPin9"},
        )
        assert bad_resp.status_code == 401
        manifest_after_bad = await repo.fetch_manifest()
        assert manifest_after_bad is not None
        assert manifest_after_bad.entries[0].status == ParticipantStatus.PENDING

        revealed_names: list[str] = []
        for expected_count in (1, 2, 3):
            ok_resp = await client.post(
                "/api/reveal",
                data={"giver_id": "p_001", "pin": pin_p1},
            )
            assert ok_resp.status_code == 200
            payload = ok_resp.json()
            assert payload["reveal_count"] == expected_count
            revealed_names.append(payload["recipient"]["name"])

            updated = await repo.fetch_manifest()
            assert updated is not None
            assert updated.entries[0].status == ParticipantStatus.REVEALED
            assert updated.entries[0].reveal_count == expected_count

        assert len(set(revealed_names)) == 1
        assert revealed_names[0] in {"janedoe", "alexroe"}


async def test_reveal_wrong_pins_never_lock_out_other_participants(
    tmp_path: Path,
) -> None:
    """Repeated wrong PINs on /api/reveal never lock out the participant or friends on same IP."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(
        settings=settings,
        database=_database(repo),
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        assert ADMIN_RATE_LIMIT_MAX_ATTEMPTS < 10
        for _ in range(10):
            resp = await client.post(
                "/api/reveal",
                data={"giver_id": "p_001", "pin": "BadPin00"},
            )
            assert resp.status_code == 401
            assert (
                resp.json()["detail"]
                == "That PIN is not correct. Please check the private invite sent to you."
            )

        friend_resp = await client.post(
            "/api/reveal",
            data={"giver_id": "p_002", "pin": bundle.pins_by_giver_id["p_002"]},
        )
        assert friend_resp.status_code == 200
        assert friend_resp.json()["recipient"]["name"]

        user_resp = await client.post(
            "/api/reveal",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert user_resp.status_code == 200
        assert user_resp.json()["recipient"]["name"]


async def test_reveal_fails_closed_when_conditional_status_write_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A verified match is not returned unless its current status write is saved."""
    settings, _, bundle, driver = await _setup_draw(tmp_path)
    caplog.set_level(logging.ERROR)

    class WriteFailingRepo(RelationalManifestRepository):
        """Repository whose conditional reveal status write always fails."""

        async def record_current_reveal(
            self, entry: EncryptedEntry, revealed_at_iso: str
        ) -> EncryptedEntry:
            """Raise a storage error instead of saving the reveal."""
            msg = "Simulated transient storage outage during status write"
            raise ManifestStorageError(msg)

    failing_repo = WriteFailingRepo(driver.store)
    app = create_app(settings=settings, database=_database(failing_repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        resp = await client.post(
            "/api/reveal",
            data={"giver_id": "p_002", "pin": bundle.pins_by_giver_id["p_002"]},
        )
        assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert resp.json()["detail"] == "Could not confirm your match. Please reopen the portal."
        assert "Could not persist reveal status for giver_id=p_002" in caplog.text
        assert bundle.pins_by_giver_id["p_002"] not in caplog.text


@pytest.mark.asyncio
async def test_tampered_commitment_hash_fails_closed_on_reveal(tmp_path: Path) -> None:
    """If commitment hash does not match decrypted payload, POST /api/reveal fails closed."""
    settings, _, bundle, driver = await _setup_draw(tmp_path)

    class TamperedCommitmentRepo(RelationalManifestRepository):
        """Repository that returns a manifest with a wrong commitment hash."""

        async def fetch_manifest(self) -> DrawManifest | None:
            """Return the stored manifest with the first entry's hash corrupted."""
            raw = await self._store.read_active_draw()
            assert raw is not None
            raw.entries[0].match_commitment_hash = "0" * 64
            return raw

    tampered_repo = TamperedCommitmentRepo(driver.store)
    app = create_app(settings=settings, database=_database(tampered_repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        resp = await client.post(
            "/api/reveal",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert resp.status_code == 500
        assert "101 Maple Street" not in resp.text


async def test_reveal_api_optional_hints_and_nosniff_json_safety(tmp_path: Path) -> None:
    """Verify /api/reveal returns nosniff JSON with exact recipient fields and optional hints."""
    xss_participants = [
        ParticipantInput(
            giver_id="p_001",
            name="johndoe <script>alert('giver')</script>",
            email="johndoe@example.com",
            address="101 Safe Road <img src=x onerror=alert(1)>",
            phone="9876543210",
            interests="Chess <svg onload=alert(2)>",
            please_avoid="Perfume <b>tag</b>",
        ),
        ParticipantInput(
            giver_id="p_002",
            name="janedoe",
            email="janedoe@example.com",
            address="202 Plain Avenue",
            phone="9876543211",
            interests="",
            please_avoid="",
        ),
    ]
    settings, repo, bundle, _ = await _setup_draw(tmp_path, participants=xss_participants)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        resp_xss = await client.post(
            "/api/reveal",
            data={"giver_id": "p_002", "pin": bundle.pins_by_giver_id["p_002"]},
        )
        assert resp_xss.status_code == 200
        assert resp_xss.headers["content-type"].startswith("application/json")
        assert resp_xss.headers[HEADER_X_CONTENT_TYPE_OPTIONS] == "nosniff"
        recipient_xss = resp_xss.json()["recipient"]
        assert recipient_xss["email"] == "johndoe@example.com"
        assert recipient_xss["phone"] == "9876543210"
        assert recipient_xss["interests"] == "Chess <svg onload=alert(2)>"
        assert recipient_xss["please_avoid"] == "Perfume <b>tag</b>"

        resp_clean = await client.post(
            "/api/reveal",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert resp_clean.status_code == 200
        recipient_clean = resp_clean.json()["recipient"]
        assert recipient_clean["name"] == "janedoe"
        assert recipient_clean["email"] == "janedoe@example.com"
        assert recipient_clean["address"] == "202 Plain Avenue"
        assert recipient_clean["phone"] == "9876543211"
        assert recipient_clean["interests"] == ""
        assert recipient_clean["please_avoid"] == ""


async def test_index_immediately_opens_after_external_cli_init_draw() -> None:
    """If GET /api/ is opened while storage is empty, running init-draw opens it on next refresh."""
    driver = InMemoryDriver()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr("m" * 40),
        deterministic_seed=12,
    )
    server_repo = driver.fresh_repository()
    app = create_app(
        settings=settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=server_repo),
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        before_resp = await client.get("/api/")
        assert before_resp.status_code == HTTPStatus.OK
        home_fields: dict[str, object] = {
            "event": {
                "event_title": settings.event_title,
                "budget_label": settings.budget_label,
                "dispatch_date_label": settings.dispatch_date_label,
                "arrival_date_label": settings.arrival_date_label,
                "reveal_date_label": settings.reveal_date_label,
            },
            "message": None,
            "registration_open": True,
            "registered_count": 0,
            "event_timezone": "UTC",
            "registration_closes_at_utc": None,
            "registration_closes_label": None,
            "timeline": [],
        }
        assert before_resp.json() == {**home_fields, "draw_ready": False, "participants": []}

        cli_repo = driver.fresh_repository()
        bundle = generate_verified_draw(
            _sample_participants(),
            settings,
            pbkdf2_iterations=1_000,
        )
        await cli_repo.initialize_manifest(bundle.manifest)

        after_resp = await client.get("/api/")
        assert after_resp.status_code == HTTPStatus.OK
        assert after_resp.json() == {
            **home_fields,
            "draw_ready": True,
            "participants": [
                {"giver_id": "p_001", "name": "johndoe"},
                {"giver_id": "p_002", "name": "janedoe"},
                {"giver_id": "p_003", "name": "alexroe"},
            ],
        }


async def test_public_portal_exposes_timeline_and_registration_cutoff() -> None:
    """Participant pages expose the three dates and exact configured automation timeline."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        automation_enabled=True,
        event_timezone="Asia/Kolkata",
        reveal_date=date(2027, 12, 22),
        arrival_date=date(2027, 12, 19),
        dispatch_date=date(2027, 12, 15),
        draw_at="2027-12-10T18:00",
        reveal_reminder_at="2027-12-11T18:00",
        direct_reveal_at="2027-12-12T18:00",
        dispatch_request_at="2027-12-13T18:00",
        dispatch_reminder_at="2027-12-14T18:00",
        receipt_request_at="2027-12-15T18:00",
        receipt_reminder_at="2027-12-16T18:00",
        reveal_day_at="2027-12-17T18:00",
        thank_you_at="2027-12-23T18:00",
    )
    app = create_app(
        settings=settings,
        database=InMemoryDatabasePlugin(),
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        home = await client.get("/api/")
        register = await client.get("/api/register")

    assert home.status_code == HTTPStatus.OK
    assert register.status_code == HTTPStatus.OK
    for payload in (home.json(), register.json()):
        assert payload["event"]["arrival_date_label"] == "Dec 19th"
        assert payload["event_timezone"] == "Asia/Kolkata"
        assert payload["registration_closes_at_utc"] == "2027-12-10T12:30:00Z"
        assert payload["registration_closes_label"] == ("Dec 10th at 18:00 Asia/Kolkata")
        assert [step["milestone"] for step in payload["timeline"]] == [
            "draw_at",
            "reveal_reminder_at",
            "direct_reveal_at",
            "dispatch_request_at",
            "dispatch_reminder_at",
            "receipt_request_at",
            "receipt_reminder_at",
            "reveal_day_at",
            "thank_you_at",
        ]
        assert all(step["state"] == "upcoming" for step in payload["timeline"])


async def test_registration_wakes_automation_scheduler() -> None:
    """A successful signup wakes the scheduler without exposing scheduler state."""

    class _Automation:
        def __init__(self) -> None:
            self.wakes = 0

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

        def wake(self) -> None:
            self.wakes += 1

    automation = _Automation()
    app = create_app(
        settings=AppSettings(app_env=AppEnv.TEST),
        database=InMemoryDatabasePlugin(),
        automation_service=automation,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            "/api/register",
            data={
                "name": "johndoe",
                "email": "johndoe@example.com",
                "address": "101 Maple Street",
                "phone": "+91 98765 43210",
            },
        )

    assert response.status_code == HTTPStatus.OK
    assert automation.wakes == 1


async def test_self_service_participant_registration_form() -> None:
    """Verify signup returns a private PIN that public state and storage never expose."""
    master_key = "m" * 40
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr(master_key),
    )
    repo = InMemoryDriver().fresh_repository()
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    portal_keys = {
        "event",
        "message",
        "participants",
        "draw_ready",
        "registration_open",
        "registered_count",
        "event_timezone",
        "registration_closes_at_utc",
        "registration_closes_label",
        "timeline",
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        get_register = await client.get(API_PREFIX + ROUTE_REGISTER)
        get_home = await client.get(f"{API_PREFIX}/")
        assert get_register.status_code == HTTPStatus.OK
        assert get_home.status_code == HTTPStatus.OK
        assert set(get_register.json()) == portal_keys
        assert set(get_home.json()) == portal_keys
        assert "registration_pin" not in get_register.text
        assert "registration_pin" not in get_home.text
        assert get_register.json()["registration_open"] is True
        assert get_register.json()["registered_count"] == 0

        r1 = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "johndoe",
                "email": "johndoe@example.com",
                "address": "101 Maple Street",
                "phone": "+91 98765 43210",
                "interests": "Chess",
                "please_avoid": "Peanuts",
            },
        )
        assert r1.status_code == HTTPStatus.OK
        r1_payload = r1.json()
        assert set(r1_payload) == portal_keys | {"registration_pin"}
        pin_1 = r1_payload["registration_pin"]
        assert len(pin_1) == BASE62_PIN_LENGTH
        assert pin_1.isascii()
        assert pin_1.isalnum()
        assert r1_payload["message"] == (
            "You are registered, johndoe! (1 participant(s) in the encrypted vault)."
        )
        assert r1_payload["registered_count"] == 1

        r2 = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "janedoe",
                "email": "janedoe@example.com",
                "address": "202 Cedar Avenue",
                "phone": "+91 98765 43211",
                "interests": "Books",
                "please_avoid": "",
            },
        )
        assert r2.status_code == HTTPStatus.OK
        pin_2 = r2.json()["registration_pin"]
        assert set(r2.json()) == portal_keys | {"registration_pin"}

        for public_response in (
            await client.get(API_PREFIX + ROUTE_REGISTER),
            await client.get(f"{API_PREFIX}/"),
        ):
            assert public_response.status_code == HTTPStatus.OK
            assert set(public_response.json()) == portal_keys
            assert "registration_pin" not in public_response.text
            assert pin_1 not in public_response.text
            assert pin_2 not in public_response.text

        missing_phone_resp = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "alexroe",
                "email": "alexroe@example.com",
                "address": "303 Pine Boulevard",
                "phone": "",
            },
        )
        assert missing_phone_resp.status_code == HTTPStatus.BAD_REQUEST
        assert "phone number" in missing_phone_resp.json()["detail"].lower()

        dup_resp = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "johndoe",
                "email": "other@example.com",
                "address": "303 Pine Boulevard",
                "phone": "+91 98765 43212",
            },
        )
        assert dup_resp.status_code == HTTPStatus.BAD_REQUEST
        assert "duplicate" in dup_resp.json()["detail"].lower()

        loaded_regs = await repo.fetch_registrations()
        auth_rows, _ = await repo.committed_store.read_registration_auth_rows()
        assert len(loaded_regs) == 2
        assert [registration.name for registration in loaded_regs] == ["janedoe", "johndoe"]
        assert pin_1 not in repr(auth_rows)
        assert pin_2 not in repr(auth_rows)
        assert all(row.pin_verifier is not None for row in auth_rows)
        assert all(
            pin.encode() not in row.pin_verifier
            for pin in (pin_1, pin_2)
            for row in auth_rows
            if row.pin_verifier is not None
        )


async def test_registration_lookup_auth_contract_and_rate_limit() -> None:
    """Registration lookup is exact, private, non-enumerating, and rate limited."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr("m" * 40),
    )
    repo = InMemoryDriver().fresh_repository()
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    registration_keys = {"name", "email", "address", "phone", "interests", "please_avoid"}
    invalid_detail = "Invalid registered email or registration PIN."

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        created = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "johndoe",
                "email": "johndoe@example.com",
                "address": "101 Maple Street",
                "phone": "+91 98765 43210",
                "interests": "Chess",
                "please_avoid": "Peanuts",
            },
        )
        assert created.status_code == HTTPStatus.OK
        registration_pin = created.json()["registration_pin"]
        await repo.add_registration(
            name="alexroe",
            email="alexroe@example.com",
            address="303 Pine Boulevard",
            phone="+91 98765 43212",
            pin_verifier=None,
        )

        valid = await client.post(
            API_PREFIX + ROUTE_REGISTER_LOOKUP,
            data={
                "email": "JOHNDOE@EXAMPLE.COM",
                "pin": f"  {registration_pin}\n",
            },
        )
        assert valid.status_code == HTTPStatus.OK
        assert set(valid.json()) == {"event", "message", "registration"}
        assert set(valid.json()["registration"]) == registration_keys
        assert valid.json()["registration"]["email"] == "johndoe@example.com"

        invalid_attempts = [
            {"email": "johndoe@example.com", "pin": "BadPin00"},
            {"email": "unknown@example.com", "pin": registration_pin},
            {"email": "johndoe@example.com", "pin": ""},
            {
                "email": "johndoe@example.com",
                "pin": "x" * (MAX_CREDENTIAL_INPUT_LENGTH + 1),
            },
            {"email": "alexroe@example.com", "pin": registration_pin},
        ]
        assert len(invalid_attempts) == REGISTRATION_PIN_RATE_LIMIT_MAX_ATTEMPTS
        for attempt in invalid_attempts:
            response = await client.post(API_PREFIX + ROUTE_REGISTER_LOOKUP, data=attempt)
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            assert response.json() == {"detail": invalid_detail, "renewable": False}

        limited = await client.post(
            API_PREFIX + ROUTE_REGISTER_LOOKUP,
            data={"email": "johndoe@example.com", "pin": "BadPin00"},
        )
        assert limited.status_code == HTTPStatus.TOO_MANY_REQUESTS

    assert await repo.set_registration_open(False) is False
    closed_app = create_app(
        settings=settings,
        database=_database(repo),
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=closed_app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        closed = await client.post(
            API_PREFIX + ROUTE_REGISTER_LOOKUP,
            data={"email": "johndoe@example.com", "pin": registration_pin},
        )
        assert closed.status_code == HTTPStatus.FORBIDDEN
        assert "closed" in closed.json()["detail"].lower()


async def test_registration_edit_preserves_pin_through_roster_reindex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authenticated edits preserve identity through duplicate checks and ID reindexing."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr("m" * 40),
    )
    repo = InMemoryDriver().fresh_repository()
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    draft_keys = {"event", "message", "registration"}
    registration_keys = {"name", "email", "address", "phone", "interests", "please_avoid"}
    invalid_detail = "Invalid registered email or registration PIN."

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        john = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "johndoe",
                "email": "johndoe@example.com",
                "address": "101 Maple Street",
                "phone": "+91 98765 43210",
                "interests": "Chess",
                "please_avoid": "Peanuts",
            },
        )
        jane = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "janedoe",
                "email": "janedoe@example.com",
                "address": "202 Cedar Avenue",
                "phone": "+91 98765 43211",
                "interests": "Books",
                "please_avoid": "",
            },
        )
        assert john.status_code == HTTPStatus.OK
        assert jane.status_code == HTTPStatus.OK
        registration_pin = john.json()["registration_pin"]

        unchanged = {
            "current_email": "johndoe@example.com",
            "pin": registration_pin,
            "name": "johndoe",
            "email": "johndoe@example.com",
            "address": "101 Maple Street",
            "phone": "+91 98765 43210",
            "interests": "Chess",
            "please_avoid": "Peanuts",
        }
        own_edit = await client.post(API_PREFIX + ROUTE_REGISTER_EDIT, data=unchanged)
        assert own_edit.status_code == HTTPStatus.OK
        assert set(own_edit.json()) == draft_keys
        assert set(own_edit.json()["registration"]) == registration_keys

        duplicate_name = await client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            data={**unchanged, "name": "janedoe"},
        )
        assert duplicate_name.status_code == HTTPStatus.BAD_REQUEST
        duplicate_email = await client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            data={**unchanged, "email": "janedoe@example.com"},
        )
        assert duplicate_email.status_code == HTTPStatus.BAD_REQUEST

        wrong_pin = await client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            data={**unchanged, "pin": "BadPin00"},
        )
        assert wrong_pin.status_code == HTTPStatus.UNAUTHORIZED
        assert wrong_pin.json() == {"detail": invalid_detail, "renewable": False}
        unknown_email = await client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            data={**unchanged, "current_email": "unknown@example.com"},
        )
        assert unknown_email.status_code == HTTPStatus.UNAUTHORIZED
        assert unknown_email.json() == {"detail": invalid_detail, "renewable": False}

        before = await repo.fetch_registrations()
        assert [(row.giver_id, row.name) for row in before] == [
            ("p_001", "janedoe"),
            ("p_002", "johndoe"),
        ]
        reordered = {
            "current_email": "johndoe@example.com",
            "pin": registration_pin,
            "name": "alexroe",
            "email": "alexroe@example.com",
            "address": "303 Pine Boulevard",
            "phone": "+91 98765 43212",
            "interests": "Tea",
            "please_avoid": "Scented candles",
        }
        changed = await client.post(API_PREFIX + ROUTE_REGISTER_EDIT, data=reordered)
        assert changed.status_code == HTTPStatus.OK
        assert set(changed.json()) == draft_keys
        assert changed.json()["registration"] == {
            "name": "alexroe",
            "email": "alexroe@example.com",
            "address": "303 Pine Boulevard",
            "phone": "+91 98765 43212",
            "interests": "Tea",
            "please_avoid": "Scented candles",
        }
        after = await repo.fetch_registrations()
        assert [(row.giver_id, row.name) for row in after] == [
            ("p_001", "alexroe"),
            ("p_002", "janedoe"),
        ]

        new_email_lookup = await client.post(
            API_PREFIX + ROUTE_REGISTER_LOOKUP,
            data={"email": "ALEXROE@EXAMPLE.COM", "pin": f" {registration_pin} "},
        )
        assert new_email_lookup.status_code == HTTPStatus.OK
        assert set(new_email_lookup.json()) == draft_keys
        new_email_edit = await client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            data={
                **reordered,
                "current_email": "alexroe@example.com",
                "interests": "Tea and books",
            },
        )
        assert new_email_edit.status_code == HTTPStatus.OK
        assert new_email_edit.json()["registration"]["interests"] == "Tea and books"

        sensitive_dsn = "postgresql://johndoe:secret@127.0.0.1/secret_santa"

        async def unavailable_update(
            **kwargs: object,
        ) -> tuple[list[ParticipantInput], ParticipantInput]:
            """Raise a storage failure carrying text that must never reach the client."""
            raise ManifestStorageError(sensitive_dsn)

        monkeypatch.setattr(repo, "update_registration", unavailable_update)
        unavailable = await client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            data={
                **reordered,
                "current_email": "alexroe@example.com",
                "interests": "Tea and chess",
            },
        )
        assert unavailable.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert sensitive_dsn not in unavailable.text

    monkeypatch.undo()
    assert await repo.set_registration_open(False) is False
    closed_app = create_app(
        settings=settings,
        database=_database(repo),
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=closed_app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        closed = await client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            data={**reordered, "current_email": "alexroe@example.com"},
        )
        assert closed.status_code == HTTPStatus.FORBIDDEN
        assert "closed" in closed.json()["detail"].lower()


async def test_registration_pins_are_permanently_cut_off_at_draw_boundaries() -> None:
    """Draw initialization invalidates signup PINs without affecting reveal PINs."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr("m" * 40),
    )
    repo = InMemoryDriver().fresh_repository()
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        john = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "johndoe",
                "email": "johndoe@example.com",
                "address": "101 Maple Street",
                "phone": "+91 98765 43210",
            },
        )
        jane = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "janedoe",
                "email": "janedoe@example.com",
                "address": "202 Cedar Avenue",
                "phone": "+91 98765 43211",
            },
        )
        assert john.status_code == HTTPStatus.OK
        assert jane.status_code == HTTPStatus.OK
        pin_1 = john.json()["registration_pin"]
        pin_2 = jane.json()["registration_pin"]
        registrations = await repo.fetch_registrations()
        bundle = generate_verified_draw(registrations, settings, pbkdf2_iterations=1_000)
        await repo.initialize_manifest(bundle.manifest)
        john_giver_id = next(
            row.giver_id for row in registrations if row.email == "johndoe@example.com"
        )

        old_pin_reveal = await client.post(
            API_PREFIX + ROUTE_REVEAL,
            data={"giver_id": john_giver_id, "pin": pin_1},
        )
        assert old_pin_reveal.status_code in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
        draw_pin_reveal = await client.post(
            API_PREFIX + ROUTE_REVEAL,
            data={
                "giver_id": john_giver_id,
                "pin": bundle.pins_by_giver_id[john_giver_id],
            },
        )
        assert draw_pin_reveal.status_code == HTTPStatus.OK

        assert await repo.set_registration_open(True, force_reopen=True)
        for email, pin in (
            ("johndoe@example.com", pin_1),
            ("janedoe@example.com", pin_2),
        ):
            lookup = await client.post(
                API_PREFIX + ROUTE_REGISTER_LOOKUP,
                data={"email": email, "pin": pin},
            )
            assert lookup.status_code == HTTPStatus.UNAUTHORIZED
            edit = await client.post(
                API_PREFIX + ROUTE_REGISTER_EDIT,
                data={
                    "current_email": email,
                    "pin": pin,
                    "name": email.split("@", 1)[0],
                    "email": email,
                    "address": "401 Oak Street",
                    "phone": "+91 98765 43213",
                    "interests": "Books",
                    "please_avoid": "",
                },
            )
            assert edit.status_code == HTTPStatus.UNAUTHORIZED

        reveal_after_reopen = await client.post(
            API_PREFIX + ROUTE_REVEAL,
            data={
                "giver_id": john_giver_id,
                "pin": bundle.pins_by_giver_id[john_giver_id],
            },
        )
        assert reveal_after_reopen.status_code == HTTPStatus.OK

        late = await client.post(
            API_PREFIX + ROUTE_REGISTER,
            data={
                "name": "alexroe",
                "email": "alexroe@example.com",
                "address": "303 Pine Boulevard",
                "phone": "+91 98765 43212",
                "interests": "Tea",
                "please_avoid": "Peanuts",
            },
        )
        assert late.status_code == HTTPStatus.OK
        assert late.json()["draw_ready"] is True
        assert late.json()["registration_open"] is True
        pin_3 = late.json()["registration_pin"]
        late_lookup = await client.post(
            API_PREFIX + ROUTE_REGISTER_LOOKUP,
            data={"email": "alexroe@example.com", "pin": pin_3},
        )
        assert late_lookup.status_code == HTTPStatus.OK
        late_edit = await client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            data={
                "current_email": "alexroe@example.com",
                "pin": pin_3,
                "name": "alexroe",
                "email": "alexroe@example.com",
                "address": "303 Pine Boulevard",
                "phone": "+91 98765 43212",
                "interests": "Tea and books",
                "please_avoid": "Peanuts",
            },
        )
        assert late_edit.status_code == HTTPStatus.OK

        replacement = generate_verified_draw(
            await repo.fetch_registrations(),
            settings,
            pbkdf2_iterations=1_000,
        )
        await repo.initialize_manifest(replacement.manifest, force_reinitialize=True)
        assert await repo.set_registration_open(True, force_reopen=True)

    replacement_app = create_app(
        settings=settings,
        database=_database(repo),
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=replacement_app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        invalid_lookup = await client.post(
            API_PREFIX + ROUTE_REGISTER_LOOKUP,
            data={"email": "alexroe@example.com", "pin": pin_3},
        )
        assert invalid_lookup.status_code == HTTPStatus.UNAUTHORIZED
        invalid_edit = await client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            data={
                "current_email": "alexroe@example.com",
                "pin": pin_3,
                "name": "alexroe",
                "email": "alexroe@example.com",
                "address": "303 Pine Boulevard",
                "phone": "+91 98765 43212",
                "interests": "Tea",
                "please_avoid": "Peanuts",
            },
        )
        assert invalid_edit.status_code == HTTPStatus.UNAUTHORIZED


async def test_gift_dispatch_yes_no_confirmation_and_anti_idor(tmp_path: Path) -> None:
    """Verify participants can answer Yes/No on gift dispatch while blocking IDOR spoofing."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=("p_001", "p_002"),
        arrival_date_label=settings.reveal_date_label,
    )
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    pin_p001 = bundle.pins_by_giver_id["p_001"]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        unauth_resp = await client.post(
            "/api/dispatch-status",
            data={"giver_id": "p_001", "dispatched": "yes", "dispatch_token": "forged.token"},
        )
        assert unauth_resp.status_code == 403

        bad_val_resp = await client.post(
            "/api/dispatch-status",
            data={"giver_id": "p_001", "dispatched": "maybe", "dispatch_token": "forged.token"},
        )
        assert bad_val_resp.status_code == 400

        rev_resp = await client.post(
            "/api/reveal",
            data={"giver_id": "p_001", "pin": pin_p001},
        )
        assert rev_resp.status_code == 200
        assert rev_resp.json()["dispatch_visible"] is True
        assert rev_resp.json()["dispatched"] is None

        p001_token = create_dispatch_token(
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id=bundle.manifest.draw_id,
            giver_id="p_001",
        )

        idor_resp = await client.post(
            "/api/dispatch-status",
            data={"giver_id": "p_002", "dispatched": "yes", "dispatch_token": p001_token},
        )
        assert idor_resp.status_code == 403

        no_resp = await client.post(
            "/api/dispatch-status",
            data={"giver_id": "p_001", "dispatched": "no", "dispatch_token": p001_token},
        )
        assert no_resp.status_code == 200
        assert no_resp.json()["dispatched"] is False

        manifest_after_no = await repo.fetch_manifest()
        assert manifest_after_no is not None
        assert manifest_after_no.entries[0].dispatched is False
        assert manifest_after_no.entries[0].dispatched_at is not None
        assert manifest_after_no.entries[1].dispatched is None

        yes_pin_resp = await client.post(
            "/api/dispatch-status",
            data={"giver_id": "p_001", "dispatched": "yes", "pin": pin_p001},
        )
        assert yes_pin_resp.status_code == 200
        assert yes_pin_resp.json()["dispatched"] is True
        assert "Dispatched (Yes)" in yes_pin_resp.json()["message"]

        manifest_after_yes = await repo.fetch_manifest()
        assert manifest_after_yes is not None
        assert manifest_after_yes.entries[0].dispatched is True
        assert manifest_after_yes.manifest_hash == bundle.manifest.manifest_hash

        p002_token = create_dispatch_token(
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id=bundle.manifest.draw_id,
            giver_id="p_002",
        )
        parsed_claim = parse_dispatch_token(
            p002_token,
            secret_key=settings.admin_session_secret.get_secret_value(),
        )
        assert parsed_claim == (bundle.manifest.draw_id, "p_002")
        assert verify_dispatch_token(
            p002_token,
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id=bundle.manifest.draw_id,
            giver_id="p_002",
        )

        token_only_resp = await client.post(
            "/api/dispatch-status",
            data={"dispatched": "yes", "dispatch_token": p002_token},
        )
        assert token_only_resp.status_code == 200
        assert token_only_resp.json()["giver_id"] == "p_002"
        assert token_only_resp.json()["dispatched"] is True

        stale_draw_token = create_dispatch_token(
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id="ss-stale-draw-000",
            giver_id="p_002",
        )
        stale_resp = await client.post(
            "/api/dispatch-status",
            data={"dispatched": "no", "dispatch_token": stale_draw_token},
        )
        assert stale_resp.status_code == 403

    with pytest.raises(ValueError, match="must not contain ':'"):
        create_dispatch_token(secret_key="s" * 32, draw_id="bad:draw", giver_id="p_001")
