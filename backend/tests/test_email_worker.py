"""Focused contracts for the active recovery and campaign email worker."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

import cli
from backend.constants import (
    AppEnv,
    EmailCampaignKind,
    EmailWorkerPlugin,
    OrganizerCommand,
    ParticipantStatus,
    RecoveryKind,
)
from backend.database.repository import RelationalManifestRepository
from backend.models.domain import DrawManifest, EnvironmentSettings
from backend.services.email_worker import EmailQueueWorker
from backend.services.matcher import generate_verified_draw
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin, InMemoryDriver, InMemoryEmailPlugin
from backend.tests.test_matcher_and_proof import _make_participants

ITERATIONS = 1_000


async def _draw(
    tmp_path: Path,
) -> tuple[AppSettings, InMemoryDriver, RelationalManifestRepository, DrawManifest]:
    """Create one real encrypted draw with a small roster and in-memory persistence."""
    del tmp_path
    driver = InMemoryDriver()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr("m" * 48),
        test_safe_recipient_override="",
        portal_base_url="https://santa.example.com",
    )
    bundle = generate_verified_draw(_make_participants(4), settings, pbkdf2_iterations=ITERATIONS)
    repository = driver.fresh_repository()
    await repository.initialize_manifest(bundle.manifest)
    return settings, driver, repository, bundle.manifest


async def test_worker_processes_recovery_before_campaigns(tmp_path: Path) -> None:
    """Recovery intent is sent first, followed by every pending campaign intent."""
    settings, driver, repository, manifest = await _draw(tmp_path)
    await repository.mark_dispatch_requested(
        draw_id=manifest.draw_id,
        giver_ids=(manifest.entries[0].giver_id,),
        arrival_date_label="Dec 20th",
    )
    await driver.queue.enqueue(manifest, manifest.entries[0].giver_id, RecoveryKind.DISPATCH)
    await driver.queue.enqueue_campaign(
        manifest,
        giver_ids=tuple(entry.giver_id for entry in manifest.entries),
        kind=EmailCampaignKind.INVITES,
    )
    email = InMemoryEmailPlugin()
    worker = EmailQueueWorker(
        settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=repository),
        email=email,
        pbkdf2_iterations=ITERATIONS,
    )

    counts = await worker.process()

    assert counts.sent == 5
    assert counts.failed == 0
    assert counts.skipped == 0
    assert len(email.sent_batches) == 5
    assert "Have you dispatched your gift?" in email.sent_batches[0][0].plain_body
    assert "Your Private Reveal PIN" in email.sent_batches[1][0].subject


@pytest.mark.parametrize(
    "kind",
    [EmailCampaignKind.REMINDERS, EmailCampaignKind.UNREVEALED_FALLBACK],
)
async def test_worker_skips_campaigns_when_live_eligibility_changed(
    tmp_path: Path, kind: EmailCampaignKind
) -> None:
    """A participant who became revealed is never sent a queued reminder or fallback."""
    settings, driver, repository, manifest = await _draw(tmp_path)
    giver_id = manifest.entries[0].giver_id
    await driver.queue.enqueue_campaign(
        manifest,
        giver_ids=(giver_id,),
        kind=kind,
        include_revealed=False,
    )
    await repository.record_reveal(giver_id, "2026-12-18T10:00:00+00:00")
    email = InMemoryEmailPlugin()
    worker = EmailQueueWorker(
        settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=repository),
        email=email,
        pbkdf2_iterations=ITERATIONS,
    )

    counts = await worker.process()

    assert counts.skipped == 1
    assert counts.sent == 0
    assert email.sent_batches == []


@pytest.mark.parametrize(
    ("kind", "purpose"),
    [
        (EmailCampaignKind.DISPATCH_REQUEST, "dispatch"),
        (EmailCampaignKind.DISPATCH_REMINDERS, "dispatch"),
        (EmailCampaignKind.RECEIPT_REQUEST, "receipt"),
        (EmailCampaignKind.RECEIPT_REMINDERS, "receipt"),
    ],
)
async def test_worker_skips_check_in_job_after_organizer_confirmation(
    tmp_path: Path, kind: EmailCampaignKind, purpose: str
) -> None:
    """A queued check-in is settled as skipped when the organizer marks it Yes."""
    settings, driver, repository, manifest = await _draw(tmp_path)
    giver_id = manifest.entries[0].giver_id
    await driver.queue.enqueue_campaign(manifest, giver_ids=(giver_id,), kind=kind)
    if purpose == "dispatch":
        await repository.record_dispatch_status(
            giver_id,
            dispatched=True,
            updated_at_iso="2026-12-18T10:00:00+00:00",
        )
    else:
        await repository.record_receipt_status(
            giver_id,
            received=True,
            updated_at_iso="2026-12-18T10:00:00+00:00",
        )
    email = InMemoryEmailPlugin()
    worker = EmailQueueWorker(
        settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=repository),
        email=email,
        pbkdf2_iterations=ITERATIONS,
    )

    counts = await worker.process()

    assert counts.skipped == 1
    assert counts.sent == 0
    assert email.sent_batches == []


@pytest.mark.parametrize(
    ("kind", "request_attr"),
    [
        (EmailCampaignKind.DISPATCH_REQUEST, "dispatch_request"),
        (EmailCampaignKind.DISPATCH_REMINDERS, "dispatch_request"),
        (EmailCampaignKind.RECEIPT_REQUEST, "receipt_request"),
        (EmailCampaignKind.RECEIPT_REMINDERS, "receipt_request"),
    ],
)
async def test_worker_records_check_in_only_after_confirmed_send(
    tmp_path: Path, kind: EmailCampaignKind, request_attr: str
) -> None:
    """A successful request or reminder opens the participant panel after settlement."""
    settings, driver, repository, manifest = await _draw(tmp_path)
    await driver.queue.enqueue_campaign(
        manifest,
        giver_ids=(manifest.entries[0].giver_id,),
        kind=kind,
    )
    failed_email = InMemoryEmailPlugin(failed_indexes=[0])
    worker = EmailQueueWorker(
        settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=repository),
        email=failed_email,
        pbkdf2_iterations=ITERATIONS,
    )
    counts = await worker.process()
    assert counts.failed == 1
    stored = await repository.fetch_manifest()
    assert stored is not None
    assert getattr(stored.entries[0], request_attr) is None

    retry_at = await driver.queue.campaign_retry_at(stored, kind)
    assert retry_at is not None
    await driver.queue.retry_campaign(
        stored,
        kind=kind,
        giver_ids=(stored.entries[0].giver_id,),
        retry_at=retry_at,
    )
    successful_email = InMemoryEmailPlugin()
    worker = EmailQueueWorker(
        settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=repository),
        email=successful_email,
        pbkdf2_iterations=ITERATIONS,
    )
    assert (await worker.process()).sent == 1
    stored = await repository.fetch_manifest()
    assert stored is not None
    assert getattr(stored.entries[0], request_attr) is not None


async def test_worker_marks_direct_reveal_sent_after_delivery(tmp_path: Path) -> None:
    """Successful fallback mail marks only that participant as FALLBACK_SENT."""
    settings, driver, repository, manifest = await _draw(tmp_path)
    giver_id = manifest.entries[0].giver_id
    await driver.queue.enqueue_campaign(
        manifest,
        giver_ids=(giver_id,),
        kind=EmailCampaignKind.UNREVEALED_FALLBACK,
    )
    email = InMemoryEmailPlugin()
    worker = EmailQueueWorker(
        settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=repository),
        email=email,
        pbkdf2_iterations=ITERATIONS,
    )

    assert (await worker.process()).sent == 1
    stored = await repository.fetch_manifest()
    assert stored is not None
    assert stored.entries[0].status == ParticipantStatus.FALLBACK_SENT
    assert all(entry.status == ParticipantStatus.PENDING for entry in stored.entries[1:])


@pytest.mark.parametrize(
    ("command", "flag"),
    [
        (OrganizerCommand.PROCESS_EMAIL_REQUESTS, "--smtp-send"),
        (OrganizerCommand.PROCESS_EMAIL_REQUESTS, "--outlook-send"),
        (OrganizerCommand.WATCH_EMAIL_REQUESTS, "--smtp-send"),
        (OrganizerCommand.WATCH_EMAIL_REQUESTS, "--outlook-send"),
    ],
)
def test_worker_cli_accepts_one_transport(command: OrganizerCommand, flag: str) -> None:
    """Process and watch commands choose exactly one supported local transport."""
    parsed = cli._build_parser().parse_args([command, flag])
    assert (parsed.smtp_send, parsed.outlook_send) in {(True, False), (False, True)}
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args([command, "--smtp-send", "--outlook-send"])


async def test_cli_worker_checks_in_without_draw_and_checks_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Environment heartbeat covers idle startup before a draw and always clears on exit."""
    settings = AppSettings(app_env=AppEnv.TEST, email_worker_poll_seconds=17)
    database = InMemoryDatabasePlugin()
    row = EnvironmentSettings.from_app_settings(settings)
    await database.environment_settings.write_environment_settings(row)
    monkeypatch.setattr(cli, "build_database", lambda _settings: database)
    monkeypatch.setattr(
        cli,
        "build_email_plugin",
        lambda *_args, **_kwargs: InMemoryEmailPlugin(),
    )

    result = await cli._run_email_requests(
        settings,
        watch=False,
        retry_failed=False,
        worker_plugin=EmailWorkerPlugin.SMTP,
    )

    assert result == 0
    stored = await database.environment_settings.read_environment_settings()
    assert stored is not None
    assert stored.email_worker_plugin == EmailWorkerPlugin.SMTP
    assert stored.email_worker_checked_at is None


async def test_watch_worker_uses_live_poll_and_checks_out_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted idle watch clears its heartbeat after sleeping on the DB value."""
    settings = AppSettings(app_env=AppEnv.TEST, email_worker_poll_seconds=17)
    database = InMemoryDatabasePlugin()
    await database.environment_settings.write_environment_settings(
        EnvironmentSettings.from_app_settings(settings)
    )
    monkeypatch.setattr(cli, "build_database", lambda _settings: database)
    monkeypatch.setattr(
        cli,
        "build_email_plugin",
        lambda *_args, **_kwargs: InMemoryEmailPlugin(),
    )
    sleep = AsyncMock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(KeyboardInterrupt):
        await cli._run_email_requests(
            settings,
            watch=True,
            retry_failed=False,
            worker_plugin=EmailWorkerPlugin.SMTP,
        )

    sleep.assert_awaited_once_with(17)
    stored = await database.environment_settings.read_environment_settings()
    assert stored is not None
    assert stored.email_worker_checked_at is None


async def test_worker_without_active_draw_is_a_clean_empty_pass(tmp_path: Path) -> None:
    """A worker may check in and poll before an organizer creates a draw."""
    settings = AppSettings(app_env=AppEnv.TEST)
    database = InMemoryDatabasePlugin()
    worker = EmailQueueWorker(settings, database=database, email=InMemoryEmailPlugin())
    counts = await worker.process()
    assert counts.sent == counts.failed == counts.skipped == counts.pending == 0
