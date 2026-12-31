"""Public CLI mail, worker, and live sandbox contracts."""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from collections.abc import Sequence
from dataclasses import fields
from pathlib import Path
from typing import Final

import openpyxl
import pytest
from pydantic import SecretStr
from sqlalchemy.schema import CreateSchema, DropSchema

import cli
from backend.constants import (
    EXPECTED_INPUT_HEADERS,
    RECEIPT_KINDS,
    AppEnv,
    CliInitDrawAction,
    CliMailAction,
    CliMailTransport,
    DatabaseChangeDomain,
    EmailCampaignKind,
    EmailWorkerPlugin,
    ParticipantStatus,
    RecoveryKind,
)
from backend.database import DatabasePlugin, ManifestStorageError, RelationalDatabase
from backend.database.plugins.mongodb.connection import create_mongodb_client
from backend.database.plugins.mongodb.models import (
    DrawDocument,
    EnvironmentDocument,
    ParticipantDocument,
    ParticipantDocumentId,
)
from backend.database.plugins.mongodb.repository import MongoDriver
from backend.database.plugins.postgres.connection import create_postgres_engine
from backend.database.plugins.postgres.repository import PostgresDriver
from backend.database.relational import draw_row, participant_row, settings_rows
from backend.database.repository import RelationalManifestRepository
from backend.email import EmailPlugin, EmailTransportError, OutlookApplicationProtocol
from backend.models.domain import CampaignDelivery, DrawManifest, EnvironmentSettings
from backend.services.email_worker import EmailQueueWorker
from backend.services.excel_io import export_unrevealed_excel_bytes, read_participants_excel
from backend.services.mailer import PreparedEmail
from backend.services.matcher import generate_verified_draw
from backend.settings import AppSettings
from backend.tests.fakes import (
    TEST_COOLDOWN_SECONDS,
    TEST_MASTER_KEY,
    TEST_PBKDF2_ITERATIONS,
    InMemoryDatabasePlugin,
    InMemoryEmailPlugin,
)
from cli import (
    InitDrawResult,
    MailRunResult,
    build_parser,
    main,
    run_init_draw,
    run_mail,
    run_worker,
)

ITERATIONS: Final = 1_000
PARTICIPANT_COUNT: Final = 4
PUBLIC_COMMANDS: Final = {
    "check-env",
    "generate-template",
    "init-draw",
    "mail",
    "pairings",
    "set-check-in",
    "settings",
    "setup-mfa",
    "worker",
}
REMOVED_COMMANDS: Final = sorted(
    (
        "process-email-requests",
        "retry-campaign",
        "send-campaign",
        "send-dispatch-reminders",
        "send-dispatch-request",
        "send-receipt-reminders",
        "send-receipt-request",
        "send-reminders",
        "send-unrevealed",
        "watch-email-requests",
    )
)


class _RecordingMailItem:
    """Outlook item double that records save and send operations."""

    def __init__(self) -> None:
        self.To = ""
        self.Subject = ""
        self.Body = ""
        self.HTMLBody = ""
        self.saved = False
        self.sent = False

    def Save(self) -> None:  # noqa: N802
        self.saved = True

    def Send(self) -> None:  # noqa: N802
        self.sent = True


class _RecordingOutlookApplication:
    """Outlook application double that returns recording mail items."""

    def __init__(self) -> None:
        self.items: list[_RecordingMailItem] = []

    def CreateItem(self, item_type: int) -> _RecordingMailItem:  # noqa: N802
        assert item_type == 0
        item = _RecordingMailItem()
        self.items.append(item)
        return item


def _settings() -> AppSettings:
    return AppSettings(
        _env_file=None,
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr(TEST_MASTER_KEY),
        portal_base_url="https://santa.example.com",
        test_safe_recipient_override="",
    )


def _write_participants_workbook(path: Path) -> Path:
    workbook = openpyxl.Workbook()
    try:
        worksheet = workbook.active
        assert worksheet is not None
        worksheet.title = "Participants"
        worksheet.append(list(EXPECTED_INPUT_HEADERS))
        for index in range(PARTICIPANT_COUNT):
            identity = "johndoe" if index == 0 else f"johndoe{index + 1:03d}"
            worksheet.append(
                [
                    identity,
                    "Books, desk plants",
                    f"{index + 101} Sample Street",
                    f"987654321{index}",
                    f"{identity}@example.com",
                    "Strong fragrances",
                ]
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(path)
    finally:
        workbook.close()
    return path


def _eml_files(directory: Path) -> list[Path]:
    return sorted(directory.rglob("*.eml")) if directory.exists() else []


async def _initialize(
    tmp_path: Path,
    database: InMemoryDatabasePlugin,
    *,
    action: CliInitDrawAction = CliInitDrawAction.NONE,
    settings: AppSettings | None = None,
) -> InitDrawResult:
    return await run_init_draw(
        excel_path=_write_participants_workbook(tmp_path / "participants.xlsx"),
        output_dir=tmp_path / "init-mails",
        settings=settings or _settings(),
        action=action,
        pbkdf2_iterations=ITERATIONS,
        database=database,
    )


async def _require_manifest(database: DatabasePlugin) -> DrawManifest:
    manifest = await database.manifests.fetch_manifest()
    assert manifest is not None
    return manifest


async def _fail_one_campaign_job(
    database: InMemoryDatabasePlugin,
    manifest: DrawManifest,
    *,
    kind: EmailCampaignKind,
) -> str:
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    job = next(item for item in jobs if item.kind == kind)
    claim = await database.recovery_queue.claim(job, retry_failed=False)
    assert claim is not None
    await database.recovery_queue.finish(claim, sent=False)
    return job.giver_id


def _patch_cli_runtime(
    monkeypatch: pytest.MonkeyPatch,
    settings: AppSettings,
    database: DatabasePlugin,
    email: EmailPlugin | None = None,
) -> None:
    def load_test_settings() -> AppSettings:
        return settings

    def build_test_database(received: AppSettings) -> DatabasePlugin:
        assert received is settings
        return database

    monkeypatch.setattr(cli, "PBKDF2_ITERATIONS", ITERATIONS)
    monkeypatch.setattr(cli, "get_settings", load_test_settings)
    monkeypatch.setattr(cli, "build_database", build_test_database, raising=False)
    monkeypatch.setattr("backend.cli.context.build_database", build_test_database)
    if email is not None:

        def build_test_email(*_args: object, **_kwargs: object) -> EmailPlugin:
            return email

        monkeypatch.setattr(cli, "build_email_plugin", build_test_email, raising=False)
        monkeypatch.setattr("backend.cli.delivery.build_email_plugin", build_test_email)


def _patch_cli_to_reject_database(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()

    def load_test_settings() -> AppSettings:
        return settings

    def reject_database(_received: AppSettings) -> DatabasePlugin:
        raise AssertionError("Invalid CLI options reached database construction.")

    monkeypatch.setattr(cli, "get_settings", load_test_settings)
    monkeypatch.setattr(cli, "build_database", reject_database, raising=False)
    monkeypatch.setattr("backend.cli.context.build_database", reject_database)


async def _call_main(arguments: list[str]) -> int:
    return await asyncio.to_thread(main, arguments)


def test_result_types_publish_exact_public_fields_and_defaults() -> None:
    init_fields = fields(InitDrawResult)
    mail_fields = fields(MailRunResult)

    assert [item.name for item in init_fields] == [
        "draw_id",
        "manifest_hash",
        "participant_count",
        "drafted_count",
        "outlook_count",
        "smtp_count",
        "queued_count",
    ]
    init = InitDrawResult(draw_id="draw-001", manifest_hash="hash", participant_count=4)
    assert (init.drafted_count, init.outlook_count, init.smtp_count, init.queued_count) == (
        0,
        0,
        0,
        0,
    )

    assert [item.name for item in mail_fields] == [
        "draw_id",
        "kind",
        "action",
        "via",
        "drafted_count",
        "outlook_count",
        "smtp_count",
        "queued_count",
        "skipped_count",
    ]
    mail = MailRunResult(
        draw_id="draw-001",
        kind=EmailCampaignKind.INVITES,
        action=CliMailAction.QUEUE,
        via=None,
    )
    assert (
        mail.drafted_count,
        mail.outlook_count,
        mail.smtp_count,
        mail.queued_count,
        mail.skipped_count,
    ) == (0, 0, 0, 0, 0)


def test_build_parser_exposes_exact_nine_command_surface() -> None:
    parser = build_parser()
    commands: set[str] | None = None
    for action in parser._actions:
        if action.dest == "command" and action.choices is not None:
            commands = {str(command) for command in action.choices}
            break

    assert commands == PUBLIC_COMMANDS


@pytest.mark.parametrize("command", REMOVED_COMMANDS)
def test_removed_legacy_commands_are_rejected(command: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args([command])


def test_mail_parser_rejects_removed_invites_dir_option() -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["mail", "--kind", "invites", "--invites-dir", "drafts/invites"])


def test_init_draw_parser_uses_force_and_rejects_legacy_force_reinitialize() -> None:
    args = build_parser().parse_args(["init-draw", "--excel", "team.xlsx", "--force"])

    assert args.force is True
    with pytest.raises(SystemExit):
        build_parser().parse_args(["init-draw", "--excel", "team.xlsx", "--force-reinitialize"])


@pytest.mark.asyncio
async def test_init_draw_queue_creates_verified_draw_and_all_invites(
    tmp_path: Path,
) -> None:
    database = InMemoryDatabasePlugin()
    notifications: list[DatabaseChangeDomain] = []

    async with database.subscribe_changes(notifications.append):
        result = await _initialize(tmp_path, database, action=CliInitDrawAction.QUEUE)

    manifest = await _require_manifest(database)
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert manifest.verify_integrity()
    assert manifest.proof_report.participant_count == PARTICIPANT_COUNT
    assert result.draw_id == manifest.draw_id
    assert result.participant_count == PARTICIPANT_COUNT
    assert result.drafted_count == 0
    assert result.queued_count == PARTICIPANT_COUNT
    assert len(jobs) == PARTICIPANT_COUNT
    assert all(job.kind == EmailCampaignKind.INVITES for job in jobs)
    assert DatabaseChangeDomain.QUEUE in notifications


@pytest.mark.asyncio
async def test_init_draw_none_creates_no_files_and_no_queue_rows(tmp_path: Path) -> None:
    database = InMemoryDatabasePlugin()

    result = await _initialize(tmp_path, database, action=CliInitDrawAction.NONE)

    manifest = await _require_manifest(database)
    assert manifest.verify_integrity()
    assert result.queued_count == 0
    assert _eml_files(tmp_path) == []
    assert await database.recovery_queue.ready_jobs(manifest, retry_failed=False) == []


@pytest.mark.asyncio
async def test_init_draw_main_requires_force_to_replace_active_draw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    excel_path = _write_participants_workbook(tmp_path / "participants-force.xlsx")
    _patch_cli_runtime(monkeypatch, settings, database)
    arguments = [
        "init-draw",
        "--excel",
        str(excel_path),
        "--action",
        CliInitDrawAction.NONE.value,
    ]

    assert await _call_main(arguments) == 0
    original = await _require_manifest(database)
    assert await _call_main(arguments) == 1
    unchanged = await _require_manifest(database)
    assert unchanged.draw_id == original.draw_id
    assert "--force" in capsys.readouterr().out

    assert await _call_main([*arguments, "--force"]) == 0
    replacement = await _require_manifest(database)
    assert replacement.draw_id != original.draw_id


@pytest.mark.parametrize(
    "arguments",
    sorted(
        (
            [
                "init-draw",
                "--excel",
                "participants.xlsx",
                "--action",
                "queue",
                "--via",
                "smtp",
            ],
            [
                "init-draw",
                "--excel",
                "participants.xlsx",
                "--action",
                "queue",
                "--output-dir",
                "drafts",
            ],
        )
    ),
)
@pytest.mark.asyncio
async def test_init_draw_main_rejects_invalid_queue_options_before_draw_creation(
    arguments: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = InMemoryDatabasePlugin()
    excel_path = _write_participants_workbook(tmp_path / "participants.xlsx")
    resolved = [str(excel_path) if value == "participants.xlsx" else value for value in arguments]
    _patch_cli_runtime(monkeypatch, _settings(), database)

    assert await _call_main(resolved) == 1
    assert await database.manifests.fetch_manifest() is None


@pytest.mark.parametrize(
    "kind",
    sorted(EmailCampaignKind),
)
@pytest.mark.asyncio
async def test_mail_queue_supports_every_campaign_kind_and_notifies_changes(
    kind: EmailCampaignKind,
    tmp_path: Path,
) -> None:
    database = InMemoryDatabasePlugin()
    await _initialize(tmp_path, database)
    notifications: list[DatabaseChangeDomain] = []

    async with database.subscribe_changes(notifications.append):
        result = await run_mail(
            kind=kind,
            settings=_settings(),
            action=CliMailAction.QUEUE,
            force=kind in RECEIPT_KINDS,
            pbkdf2_iterations=ITERATIONS,
            database=database,
        )

    manifest = await _require_manifest(database)
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    expected = 1 if kind == EmailCampaignKind.EVENT_THANK_YOU else PARTICIPANT_COUNT
    assert result.kind == kind
    assert result.action == CliMailAction.QUEUE
    assert result.via is None
    assert result.queued_count == expected
    assert len(jobs) == expected
    assert DatabaseChangeDomain.QUEUE in notifications


@pytest.mark.asyncio
async def test_mail_invites_draft_writes_files_directly_and_through_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    direct_output = tmp_path / "direct-invites"

    result = await run_mail(
        kind=EmailCampaignKind.INVITES,
        settings=settings,
        action=CliMailAction.DRAFT,
        via=CliMailTransport.LOCAL,
        output_dir=direct_output,
        pbkdf2_iterations=ITERATIONS,
        database=database,
    )

    assert result.drafted_count == PARTICIPANT_COUNT
    assert len(_eml_files(direct_output)) == PARTICIPANT_COUNT

    main_output = tmp_path / "main-invites"
    _patch_cli_runtime(monkeypatch, settings, database)
    exit_code = await _call_main(
        [
            "mail",
            "--kind",
            EmailCampaignKind.INVITES.value,
            "--action",
            CliMailAction.DRAFT.value,
            "--output-dir",
            str(main_output),
        ]
    )
    assert exit_code == 0
    assert len(_eml_files(main_output)) == PARTICIPANT_COUNT


@pytest.mark.asyncio
async def test_mail_draft_via_outlook_uses_drafts_mode(tmp_path: Path) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    outlook = _RecordingOutlookApplication()
    factory_calls = 0

    def outlook_factory() -> OutlookApplicationProtocol:
        nonlocal factory_calls
        factory_calls += 1
        return outlook

    result = await run_mail(
        kind=EmailCampaignKind.INVITES,
        settings=settings,
        action=CliMailAction.DRAFT,
        via=CliMailTransport.OUTLOOK,
        output_dir=tmp_path / "outlook-invites",
        pbkdf2_iterations=ITERATIONS,
        database=database,
        outlook_app_factory=outlook_factory,
    )

    assert result.drafted_count == PARTICIPANT_COUNT
    assert result.outlook_count == PARTICIPANT_COUNT
    assert result.smtp_count == 0
    assert factory_calls == 1
    assert len(outlook.items) == PARTICIPANT_COUNT
    assert all(item.saved and not item.sent for item in outlook.items)


@pytest.mark.asyncio
async def test_mail_send_via_smtp_uses_plugin_and_records_delivery(tmp_path: Path) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    email = InMemoryEmailPlugin()

    result = await run_mail(
        kind=EmailCampaignKind.INVITES,
        settings=settings,
        action=CliMailAction.SEND,
        via=CliMailTransport.SMTP,
        output_dir=tmp_path / "smtp-invites",
        pbkdf2_iterations=ITERATIONS,
        database=database,
        email_plugin=email,
    )

    manifest = await _require_manifest(database)
    delivery = manifest.deliveries[EmailCampaignKind.INVITES]
    assert result.smtp_count == PARTICIPANT_COUNT
    assert result.drafted_count == PARTICIPANT_COUNT
    assert len(email.sent_batches) == 1
    assert len(email.sent_batches[0]) == PARTICIPANT_COUNT
    assert delivery.sent == tuple(entry.giver_id for entry in manifest.entries)
    assert delivery.failed == ()


@pytest.mark.asyncio
async def test_unrevealed_fallback_selects_pending_entries_without_file(tmp_path: Path) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    email = InMemoryEmailPlugin()

    result = await run_mail(
        kind=EmailCampaignKind.UNREVEALED_FALLBACK,
        settings=settings,
        action=CliMailAction.SEND,
        via=CliMailTransport.SMTP,
        output_dir=tmp_path / "fallback",
        pbkdf2_iterations=ITERATIONS,
        database=database,
        email_plugin=email,
    )

    manifest = await _require_manifest(database)
    assert result.smtp_count == PARTICIPANT_COUNT
    assert len(email.sent_batches) == 1
    assert len(email.sent_batches[0]) == PARTICIPANT_COUNT
    assert all(entry.status == ParticipantStatus.FALLBACK_SENT for entry in manifest.entries)


@pytest.mark.parametrize(
    "action",
    sorted((CliMailAction.QUEUE, CliMailAction.SEND)),
)
@pytest.mark.asyncio
async def test_unrevealed_fallback_accepts_file_for_send_and_queue(
    action: CliMailAction,
    tmp_path: Path,
) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    manifest = await _require_manifest(database)
    unrevealed = tmp_path / "unrevealed.xlsx"
    unrevealed.write_bytes(export_unrevealed_excel_bytes(manifest))
    email = InMemoryEmailPlugin()
    via = CliMailTransport.SMTP if action == CliMailAction.SEND else None

    result = await run_mail(
        kind=EmailCampaignKind.UNREVEALED_FALLBACK,
        settings=settings,
        action=action,
        via=via,
        unrevealed_excel_path=unrevealed,
        output_dir=tmp_path / "fallback-file" if action == CliMailAction.SEND else None,
        pbkdf2_iterations=ITERATIONS,
        database=database,
        email_plugin=email,
    )

    if action == CliMailAction.SEND:
        assert result.smtp_count == PARTICIPANT_COUNT
        assert len(email.sent_batches) == 1
    else:
        assert result.queued_count == PARTICIPANT_COUNT
        assert await database.recovery_queue.ready_jobs(manifest, retry_failed=False)


@pytest.mark.asyncio
async def test_mail_retry_queue_requeues_only_failed_rows(tmp_path: Path) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    manifest = await _require_manifest(database)
    await database.recovery_queue.enqueue_campaign(
        manifest,
        giver_ids=tuple(entry.giver_id for entry in manifest.entries),
        kind=EmailCampaignKind.INVITES,
    )
    failed_id = await _fail_one_campaign_job(
        database,
        manifest,
        kind=EmailCampaignKind.INVITES,
    )
    for remaining in await database.recovery_queue.ready_jobs(manifest, retry_failed=False):
        claim = await database.recovery_queue.claim(remaining, retry_failed=False)
        assert claim is not None
        await database.recovery_queue.finish(claim, sent=True)

    result = await run_mail(
        kind=EmailCampaignKind.INVITES,
        settings=settings,
        action=CliMailAction.QUEUE,
        retry=True,
        database=database,
    )

    pending = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert result.queued_count == 1
    assert [job.giver_id for job in pending if job.kind == EmailCampaignKind.INVITES] == [failed_id]
    assert (
        await database.recovery_queue.failed_campaign_targets(manifest, EmailCampaignKind.INVITES)
        == ()
    )


@pytest.mark.asyncio
async def test_mail_retry_queue_main_returns_one_without_failed_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    _patch_cli_runtime(monkeypatch, settings, database)

    assert (
        await _call_main(
            [
                "mail",
                "--kind",
                EmailCampaignKind.INVITES.value,
                "--retry",
                "--action",
                CliMailAction.QUEUE.value,
            ]
        )
        == 1
    )


@pytest.mark.parametrize(
    "action",
    sorted((CliMailAction.DRAFT, CliMailAction.SEND)),
)
@pytest.mark.asyncio
async def test_mail_retry_direct_targets_only_failed_campaign_delivery(
    action: CliMailAction,
    tmp_path: Path,
) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    manifest = await _require_manifest(database)
    sent = tuple(entry.giver_id for entry in manifest.entries if entry.giver_id != "p_002")
    failed_delivery = CampaignDelivery(
        recorded_at="2026-12-31T12:00:00+00:00",
        sent=sent,
        failed=("p_002",),
    )
    await database.manifests.record_campaign(
        manifest.draw_id,
        EmailCampaignKind.INVITES,
        failed_delivery,
    )
    email = InMemoryEmailPlugin()
    via = CliMailTransport.SMTP if action == CliMailAction.SEND else CliMailTransport.LOCAL

    result = await run_mail(
        kind=EmailCampaignKind.INVITES,
        settings=settings,
        action=action,
        via=via,
        retry=True,
        output_dir=tmp_path / "retry-direct",
        pbkdf2_iterations=ITERATIONS,
        database=database,
        email_plugin=email,
    )

    assert result.drafted_count == 1
    assert len(_eml_files(tmp_path / "retry-direct")) == 1
    if action == CliMailAction.SEND:
        assert result.smtp_count == 1
        assert len(email.sent_batches) == 1
        assert len(email.sent_batches[0]) == 1
        stored = await _require_manifest(database)
        assert stored.deliveries[EmailCampaignKind.INVITES].failed == ()
    else:
        assert result.smtp_count == 0
        assert email.sent_batches == []


@pytest.mark.parametrize(
    "arguments",
    sorted(
        (
            [
                "mail",
                "--kind",
                "invites",
                "--action",
                "draft",
                "--arrival-date",
                "2026-12-22",
            ],
            [
                "mail",
                "--kind",
                "reminders",
                "--action",
                "queue",
                "--retry",
                "--arrival-date",
                "2026-12-22",
            ],
            [
                "mail",
                "--kind",
                "invites",
                "--action",
                "draft",
                "--include-revealed",
            ],
            [
                "mail",
                "--kind",
                "reminders",
                "--action",
                "queue",
                "--retry",
                "--include-revealed",
            ],
            [
                "mail",
                "--kind",
                "invites",
                "--action",
                "draft",
                "--force",
            ],
            [
                "mail",
                "--kind",
                "invites",
                "--action",
                "draft",
                "--unrevealed-file",
                "pending.xlsx",
            ],
            [
                "mail",
                "--kind",
                "reminders",
                "--action",
                "queue",
                "--retry",
                "--unrevealed-file",
                "pending.xlsx",
            ],
            [
                "mail",
                "--kind",
                "invites",
                "--action",
                "queue",
                "--output-dir",
                "drafts/invites",
            ],
        )
    ),
)
def test_mail_main_rejects_out_of_scope_options_before_storage(
    arguments: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_cli_to_reject_database(monkeypatch)

    assert cli.main(arguments) == 1


@pytest.mark.asyncio
async def test_worker_main_processes_campaign_and_recovery_jobs_once_and_checks_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    manifest = await _require_manifest(database)
    await database.recovery_queue.enqueue_campaign(
        manifest,
        giver_ids=tuple(entry.giver_id for entry in manifest.entries),
        kind=EmailCampaignKind.INVITES,
    )
    await database.recovery_queue.enqueue(
        manifest,
        manifest.entries[0].giver_id,
        RecoveryKind.PIN,
    )
    email = InMemoryEmailPlugin()
    _patch_cli_runtime(monkeypatch, settings, database, email)

    assert await _call_main(["worker", "--via", "smtp"]) == 0

    assert len(email.sent_batches) == PARTICIPANT_COUNT + 1
    assert await database.recovery_queue.ready_jobs(manifest, retry_failed=False) == []
    stored = await database.environment_settings.read_environment_settings()
    assert stored is not None
    assert stored.email_worker_checked_at is None


@pytest.mark.asyncio
async def test_worker_main_retries_failed_job_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = InMemoryDatabasePlugin()
    database.driver.queue.cooldown_seconds = 0
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    manifest = await _require_manifest(database)
    await database.recovery_queue.enqueue_campaign(
        manifest,
        giver_ids=(manifest.entries[0].giver_id,),
        kind=EmailCampaignKind.INVITES,
    )
    await _fail_one_campaign_job(database, manifest, kind=EmailCampaignKind.INVITES)
    email = InMemoryEmailPlugin()
    _patch_cli_runtime(monkeypatch, settings, database, email)

    assert await _call_main(["worker", "--via", "smtp", "--retry-failed"]) == 0

    assert len(email.sent_batches) == 1
    assert await database.recovery_queue.ready_jobs(manifest, retry_failed=True) == []


@pytest.mark.asyncio
async def test_worker_main_rejects_watch_with_retry_before_processing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    manifest = await _require_manifest(database)
    await database.recovery_queue.enqueue_campaign(
        manifest,
        giver_ids=(manifest.entries[0].giver_id,),
        kind=EmailCampaignKind.INVITES,
    )
    email = InMemoryEmailPlugin()
    _patch_cli_runtime(monkeypatch, settings, database, email)

    assert await _call_main(["worker", "--via", "smtp", "--watch", "--retry-failed"]) == 1
    assert email.sent_batches == []
    assert len(await database.recovery_queue.ready_jobs(manifest, retry_failed=False)) == 1


class _FailSecondSendPlugin(InMemoryEmailPlugin):
    """Fail the second single-message worker send to test durable queue retry."""

    async def send_messages(self, messages: Sequence[PreparedEmail]) -> int:
        batch = tuple(messages)
        self.sent_batches.append(batch)
        if len(self.sent_batches) == 2:
            raise EmailTransportError("Simulated transient provider error.")
        return len(batch)


async def _settle_first_invite_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[InMemoryDatabasePlugin, DrawManifest]:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    _patch_cli_runtime(monkeypatch, settings, database)

    def reject_prompt(_prompt: str) -> str:
        raise AssertionError("The first campaign must not prompt for confirmation.")

    with monkeypatch.context() as scoped:
        scoped.setattr("builtins.input", reject_prompt)
        assert (
            await _call_main(
                [
                    "mail",
                    "--kind",
                    EmailCampaignKind.INVITES.value,
                    "--action",
                    CliMailAction.QUEUE.value,
                ]
            )
            == 0
        )
    manifest = await _require_manifest(database)
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert len(jobs) == PARTICIPANT_COUNT
    assert "Queued 4 'invites' emails." in capsys.readouterr().out

    email = _FailSecondSendPlugin()
    assert (
        await run_worker(
            settings,
            via=EmailWorkerPlugin.SMTP,
            email_plugin=email,
            pbkdf2_iterations=ITERATIONS,
            database=database,
        )
        == 1
    )
    worker_output = capsys.readouterr().out
    assert "sent=3, failed=1" in worker_output
    assert len(email.sent_batches) == PARTICIPANT_COUNT
    assert await database.recovery_queue.ready_jobs(manifest, retry_failed=False) == []
    capsys.readouterr()
    return database, manifest


@pytest.mark.parametrize("answer", sorted(("", "n")))
@pytest.mark.asyncio
async def test_mail_queue_repeat_defaults_to_no_without_requeue(
    answer: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database, manifest = await _settle_first_invite_queue(tmp_path, monkeypatch, capsys)
    prompts: list[str] = []

    def respond(prompt: str) -> str:
        prompts.append(prompt)
        return answer

    monkeypatch.setattr("builtins.input", respond)

    assert (
        await _call_main(
            [
                "mail",
                "--kind",
                EmailCampaignKind.INVITES.value,
                "--action",
                CliMailAction.QUEUE.value,
            ]
        )
        == 0
    )
    assert len(prompts) == 1
    assert "'invites'" in prompts[0]
    assert "[y/N]" in prompts[0]
    assert await database.recovery_queue.ready_jobs(manifest, retry_failed=False) == []
    assert "--retry" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_mail_queue_repeat_defaults_to_no_when_stdin_is_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database, manifest = await _settle_first_invite_queue(tmp_path, monkeypatch, capsys)

    assert (
        await _call_main(
            [
                "mail",
                "--kind",
                EmailCampaignKind.INVITES.value,
                "--action",
                CliMailAction.QUEUE.value,
            ]
        )
        == 0
    )
    assert await database.recovery_queue.ready_jobs(manifest, retry_failed=False) == []
    assert "--retry" in capsys.readouterr().out


@pytest.mark.parametrize("answer", sorted(("y", "yes")))
@pytest.mark.asyncio
async def test_mail_queue_repeat_yes_requeues_all_eligible_recipients(
    answer: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database, manifest = await _settle_first_invite_queue(tmp_path, monkeypatch, capsys)
    prompts: list[str] = []

    def respond(prompt: str) -> str:
        prompts.append(prompt)
        return answer

    monkeypatch.setattr("builtins.input", respond)

    assert (
        await _call_main(
            [
                "mail",
                "--kind",
                EmailCampaignKind.INVITES.value,
                "--action",
                CliMailAction.QUEUE.value,
            ]
        )
        == 0
    )
    assert len(prompts) == 1
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert len(jobs) == PARTICIPANT_COUNT
    assert "'invites'" in prompts[0]
    assert "[y/N]" in prompts[0]
    capsys.readouterr()


@pytest.mark.parametrize("answer", sorted(("n", "y")))
@pytest.mark.asyncio
async def test_mail_send_repeat_requires_confirmation_for_new_direct_delivery(
    answer: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    email = InMemoryEmailPlugin()
    output_dir = tmp_path / "repeat-send"
    _patch_cli_runtime(monkeypatch, settings, database, email)
    arguments = [
        "mail",
        "--kind",
        EmailCampaignKind.INVITES.value,
        "--action",
        CliMailAction.SEND.value,
        "--via",
        CliMailTransport.SMTP.value,
        "--output-dir",
        str(output_dir),
    ]

    def reject_prompt(_prompt: str) -> str:
        raise AssertionError("The first direct send must not prompt for confirmation.")

    with monkeypatch.context() as scoped:
        scoped.setattr("builtins.input", reject_prompt)
        assert await _call_main(arguments) == 0
    original_files = _eml_files(output_dir)
    assert len(original_files) == PARTICIPANT_COUNT
    assert len(email.sent_batches) == 1
    assert len(email.sent_batches[0]) == PARTICIPANT_COUNT
    capsys.readouterr()
    prompts: list[str] = []

    def respond(prompt: str) -> str:
        prompts.append(prompt)
        return answer

    monkeypatch.setattr("builtins.input", respond)

    assert await _call_main(arguments) == 0
    assert len(prompts) == 1
    assert "'invites'" in prompts[0]
    assert "[y/N]" in prompts[0]
    if answer == "n":
        assert len(email.sent_batches) == 1
        assert _eml_files(output_dir) == original_files
        assert "--retry" in capsys.readouterr().out
    else:
        assert len(email.sent_batches) == 2
        assert all(len(batch) == PARTICIPANT_COUNT for batch in email.sent_batches)


@pytest.mark.asyncio
async def test_mail_draft_repeat_never_prompts_and_drafts_each_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = InMemoryDatabasePlugin()
    settings = _settings()
    await _initialize(tmp_path, database, settings=settings)
    _patch_cli_runtime(monkeypatch, settings, database)

    def reject_prompt(_prompt: str) -> str:
        raise AssertionError("Draft delivery must not prompt for confirmation.")

    monkeypatch.setattr("builtins.input", reject_prompt)
    output_dirs = (tmp_path / "repeat-draft-first", tmp_path / "repeat-draft-second")
    for output_dir in output_dirs:
        assert (
            await _call_main(
                [
                    "mail",
                    "--kind",
                    EmailCampaignKind.INVITES.value,
                    "--action",
                    CliMailAction.DRAFT.value,
                    "--output-dir",
                    str(output_dir),
                ]
            )
            == 0
        )
        assert len(_eml_files(output_dir)) == PARTICIPANT_COUNT


async def _live_round_trip(
    tmp_path: Path,
    settings: AppSettings,
    database: DatabasePlugin,
) -> None:
    await run_init_draw(
        excel_path=_write_participants_workbook(tmp_path / "participants-live.xlsx"),
        settings=settings,
        action=CliInitDrawAction.QUEUE,
        pbkdf2_iterations=ITERATIONS,
        database=database,
    )

    assert (
        await run_worker(
            settings,
            via=EmailWorkerPlugin.SMTP,
            email_plugin=_FailSecondSendPlugin(),
            pbkdf2_iterations=ITERATIONS,
            database=database,
        )
        == 1
    )
    retry = await run_mail(
        kind=EmailCampaignKind.INVITES,
        settings=settings,
        action=CliMailAction.QUEUE,
        retry=True,
        pbkdf2_iterations=ITERATIONS,
        database=database,
    )
    assert retry.queued_count == 1
    assert (
        await run_worker(
            settings,
            via=EmailWorkerPlugin.SMTP,
            email_plugin=InMemoryEmailPlugin(),
            pbkdf2_iterations=ITERATIONS,
            database=database,
        )
        == 0
    )


@pytest.mark.asyncio
async def test_live_postgres_queue_round_trip_in_custom_schema(tmp_path: Path) -> None:
    url = os.environ.get("CLI_MAIL_TEST_POSTGRES_URL")
    if url is None:
        pytest.skip("CLI_MAIL_TEST_POSTGRES_URL is not configured.")

    schema = f"ss_cli_mail_{int(time.time())}_{secrets.token_hex(6)}"
    assert schema.startswith("ss_cli_mail_")
    assert schema != "public"
    admin_engine = create_postgres_engine(url)
    sandbox_engine = create_postgres_engine(url).execution_options(
        schema_translate_map={None: schema}
    )
    driver = PostgresDriver(
        sandbox_engine,
        environment=AppEnv.TEST,
        master_encryption_key=TEST_MASTER_KEY,
        cooldown_seconds=TEST_COOLDOWN_SECONDS,
        pbkdf2_iterations=TEST_PBKDF2_ITERATIONS,
    )
    database = RelationalDatabase(
        driver,
        RelationalManifestRepository(driver.committed_store),
    )
    settings = _settings()
    try:
        async with admin_engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
        await database.connect()
        await _live_round_trip(tmp_path, settings, database)
    finally:
        try:
            await driver.close()
        finally:
            try:
                async with admin_engine.begin() as connection:
                    await connection.execute(DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await admin_engine.dispose()


async def _seed_standalone_mongodb_draw(tmp_path: Path, settings: AppSettings) -> None:
    participants = read_participants_excel(
        _write_participants_workbook(tmp_path / "participants-mongo.xlsx")
    )
    bundle = generate_verified_draw(participants, settings, pbkdf2_iterations=ITERATIONS)
    manifest = bundle.manifest
    environment = EnvironmentSettings.defaults(AppEnv.TEST).model_copy(
        update={"active_draw_id": manifest.draw_id, "registration_open": False}
    )
    env_collection = EnvironmentDocument.get_pymongo_collection()
    for row in settings_rows(environment, 1):
        doc = EnvironmentDocument(id=row["key"], value=row["value"], updated_at=row["updated_at"])
        await env_collection.insert_one(doc.model_dump(by_alias=True))
    draw_values = draw_row(manifest)
    draw_doc = DrawDocument(id=draw_values.pop("draw_id"), **draw_values)
    await DrawDocument.get_pymongo_collection().insert_one(draw_doc.model_dump(by_alias=True))
    participant_collection = ParticipantDocument.get_pymongo_collection()
    for entry in manifest.entries:
        values = participant_row(manifest.draw_id, entry)
        part_doc = ParticipantDocument(
            id=ParticipantDocumentId(draw_id=values["draw_id"], giver_id=values["giver_id"]),
            **values,
        )
        await participant_collection.insert_one(part_doc.model_dump(by_alias=True))


@pytest.mark.asyncio
async def test_live_mongodb_queue_round_trip_in_throwaway_database(tmp_path: Path) -> None:
    url = os.environ.get("CLI_MAIL_TEST_MONGODB_URL")
    if url is None:
        pytest.skip("CLI_MAIL_TEST_MONGODB_URL is not configured.")

    db_name = f"ss_cli_mail_{int(time.time())}_{secrets.token_hex(6)}"
    assert db_name.startswith("ss_cli_mail_")
    client = create_mongodb_client(url)
    driver = MongoDriver(
        client[db_name],
        client=None,
        environment=AppEnv.TEST,
        master_encryption_key=TEST_MASTER_KEY,
        cooldown_seconds=TEST_COOLDOWN_SECONDS,
        pbkdf2_iterations=TEST_PBKDF2_ITERATIONS,
    )
    database = RelationalDatabase(
        driver,
        RelationalManifestRepository(driver.committed_store),
    )
    settings = _settings()
    try:
        hello = await client["admin"].command({"hello": 1})
        await database.connect()
        if hello.get("setName") or hello.get("msg") == "isdbgrid":
            await _live_round_trip(tmp_path, settings, database)
        else:
            with pytest.raises(ManifestStorageError, match="replica-set transaction support"):
                await run_init_draw(
                    excel_path=_write_participants_workbook(
                        tmp_path / "participants-standalone.xlsx"
                    ),
                    settings=settings,
                    action=CliInitDrawAction.QUEUE,
                    pbkdf2_iterations=ITERATIONS,
                    database=database,
                )
            await _seed_standalone_mongodb_draw(tmp_path, settings)
            queued = await run_mail(
                kind=EmailCampaignKind.INVITES,
                settings=settings,
                action=CliMailAction.QUEUE,
                pbkdf2_iterations=ITERATIONS,
                database=database,
            )
            assert queued.queued_count == PARTICIPANT_COUNT
            with pytest.raises(ManifestStorageError, match="replica-set transaction support"):
                await run_worker(
                    settings,
                    via=EmailWorkerPlugin.SMTP,
                    email_plugin=InMemoryEmailPlugin(),
                    pbkdf2_iterations=ITERATIONS,
                    database=database,
                )
            first_pass = await EmailQueueWorker(
                settings,
                database=database,
                email=_FailSecondSendPlugin(),
                pbkdf2_iterations=ITERATIONS,
            ).process()
            assert first_pass.sent == PARTICIPANT_COUNT - 1
            assert first_pass.failed == 1
            retry = await run_mail(
                kind=EmailCampaignKind.INVITES,
                settings=settings,
                action=CliMailAction.QUEUE,
                retry=True,
                pbkdf2_iterations=ITERATIONS,
                database=database,
            )
            assert retry.queued_count == 1
            second_pass = await EmailQueueWorker(
                settings,
                database=database,
                email=InMemoryEmailPlugin(),
                pbkdf2_iterations=ITERATIONS,
            ).process()
            assert second_pass.sent == 1
            assert second_pass.failed == 0
    finally:
        try:
            await driver.close()
        finally:
            try:
                await client.drop_database(db_name)
            finally:
                await client.close()
