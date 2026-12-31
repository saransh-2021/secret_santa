"""Tests for HTML email drafting and unified organizer CLI mail workflows."""

from __future__ import annotations

import asyncio
import inspect
import json
import secrets
import threading
import zipfile
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import httpx
import openpyxl
import pytest
from itsdangerous import TimestampSigner
from pydantic import SecretStr

import cli
from backend.constants import (
    BRAND_CREAM,
    BRAND_CRIMSON,
    BRAND_FOREST,
    CAMPAIGN_DRAFT_DIRS,
    DISPATCH_BUTTON_TEXT,
    EXPECTED_INPUT_HEADERS,
    RECEIPT_KINDS,
    RETRY_DRAFTS_DIR,
    ROUTE_CHECK_IN_EMAIL,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_RECEIPT_EMAIL,
    AppEnv,
    CheckInPurpose,
    CliInitDrawAction,
    CliMailAction,
    CliMailTransport,
    EmailCampaignKind,
    OrganizerCommand,
    OutlookMode,
    ParticipantStatus,
)
from backend.database.repository import RelationalManifestRepository
from backend.email import EmailTransportError, PartialDeliveryError
from backend.models.domain import CampaignDelivery, CheckInRequest, DrawManifest, RecipientPayload
from backend.security.check_in_email import read_check_in_update_link
from backend.services import mailer
from backend.services.campaigns import (
    CampaignBatch,
    MissingPinVaultError,
    ReceiptCampaignGateError,
    build_campaign_batch,
    enforce_receipt_campaign_gate,
    is_campaign_target_eligible,
    required_receipt_dispatched_count,
    select_campaign_targets,
)
from backend.services.excel_io import export_unrevealed_excel_bytes
from backend.services.mailer import (
    build_direct_reveal_email,
    build_eml_zip_bytes,
    build_invite_pin_email,
    build_reminder_email,
    dispatch_messages_via_google_script,
    dispatch_messages_via_outlook,
    prepare_check_in_email,
    prepare_dispatch_email,
)
from backend.services.recovery import RecoveryMailer
from backend.settings import AppSettings
from backend.tests import PROJECT_ROOT
from backend.tests.fakes import (
    InMemoryDatabasePlugin,
    InMemoryDriver,
    InMemoryEmailPlugin,
    sample_manifest,
)
from cli import run_init_draw, run_mail


def test_load_pins_from_invite_dir_removed_from_mailer_and_campaigns() -> None:
    """Legacy invite PIN loading is absent from mail and campaign APIs."""
    assert not hasattr(mailer, "load_pins_from_invite_dir")
    assert "invites_dir" not in inspect.signature(build_campaign_batch).parameters
    assert "invites_dir" not in inspect.signature(run_mail).parameters


@pytest.mark.parametrize(
    ("group_size", "percent", "expected"),
    [(20, 50, 10), (10, 50, 5), (4, 50, 2), (3, 50, 2), (20, 0, 0)],
)
def test_receipt_required_dispatched_count(group_size: int, percent: int, expected: int) -> None:
    """Receipt send gate rounds the percentage up without deadlocking small groups."""
    manifest = sample_manifest().model_copy(
        update={"entries": tuple(sample_manifest().entries[0] for _ in range(group_size))}
    )

    assert required_receipt_dispatched_count(manifest, percent) == expected


def test_receipt_email_has_recipient_safe_copy_and_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Receipt mail says whether the recipient got a gift without exposing Santa or PIN data."""
    manifest = sample_manifest("receipt-mail")
    settings = AppSettings(
        app_env=AppEnv.TEST,
        admin_session_secret=SecretStr("s" * 40),
        portal_base_url="https://example.com/event/",
        event_title="Secret Santa 2026",
        dispatch_date_label="Dec 15th",
        reveal_date_label="Dec 22nd",
    )
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 100)

    message = prepare_check_in_email(
        entry=manifest.entries[0],
        draw_id=manifest.draw_id,
        settings=settings,
        initial=True,
        purpose=CheckInPurpose.RECEIPT,
    )
    content = message.subject + message.plain_body + message.html_body

    assert "Have you received your gift?" in content
    assert "Expected by:" in content
    assert ROUTE_CHECK_IN_EMAIL in content
    assert ROUTE_RECEIPT_EMAIL not in content
    assert "Dispatch by:" not in content
    assert f'bgcolor="{BRAND_FOREST}"' in message.html_body
    assert f"color:{DISPATCH_BUTTON_TEXT}" in message.html_body
    assert DISPATCH_BUTTON_TEXT == "#ffffff"
    assert all(entry.giver_name not in content for entry in manifest.entries[1:])
    assert all(entry.giver_email not in content for entry in manifest.entries[1:])
    assert "p_" not in message.html_body


def test_queue_receipt_marker_unlocks_later_reminders() -> None:
    """A targeted receipt request written by the queue unlocks later campaigns."""
    manifest = sample_manifest()
    opened_entries = list(manifest.entries)
    opened_entries[0] = opened_entries[0].model_copy(
        update={
            "receipt_request": CheckInRequest(
                sent_at="2026-12-18T10:00:00+00:00",
                arrival_date_label="Dec 24th",
            )
        }
    )
    opened = manifest.model_copy(update={"entries": tuple(opened_entries)})

    assert enforce_receipt_campaign_gate(opened, percent=100) == len(opened.entries)


def test_confirmed_receipt_delivery_unlocks_later_reminders() -> None:
    """A prior sent receipt campaign keeps follow-ups unlocked after dispatch changes."""
    manifest = sample_manifest()
    delivery = CampaignDelivery(
        recorded_at="now",
        sent=(manifest.entries[0].giver_id,),
        failed=(),
    )
    opened = manifest.model_copy(
        update={"deliveries": {EmailCampaignKind.RECEIPT_REQUEST: delivery}}
    )

    assert enforce_receipt_campaign_gate(opened, percent=100) == len(opened.entries)


@pytest.mark.parametrize("kind", sorted(RECEIPT_KINDS))
def test_receipt_cli_parser_exposes_force_and_both_campaigns(
    kind: EmailCampaignKind,
) -> None:
    """Both receipt campaigns accept the explicit early-send override."""
    parser = cli.build_parser()
    args = parser.parse_args(
        [
            OrganizerCommand.MAIL,
            "--kind",
            kind.value,
            "--force",
            "--action",
            CliMailAction.DRAFT.value,
        ]
    )

    assert args.command == OrganizerCommand.MAIL
    assert args.kind == kind
    assert args.force is True
    assert args.action == CliMailAction.DRAFT


def test_purpose_mail_renderer_preserves_dispatch_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Purpose scoping must not change dispatch subject, text, or rendered HTML bytes."""
    manifest = sample_manifest("draw-fixture")
    settings = AppSettings(
        app_env=AppEnv.TEST,
        admin_session_secret=SecretStr("s" * 40),
        portal_base_url="https://example.com/event/",
        event_title="Secret Santa 2026",
        dispatch_date_label="Dec 15th",
        reveal_date_label="Dec 22nd",
    )
    monkeypatch.setattr("time.time", lambda: 100)
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 100)

    message = prepare_check_in_email(
        entry=manifest.entries[0],
        draw_id=manifest.draw_id,
        settings=settings,
        initial=True,
        purpose=CheckInPurpose.DISPATCH,
    )

    content = message.subject + message.plain_body + message.html_body
    assert "Have you dispatched your gift?" in content
    assert ROUTE_CHECK_IN_EMAIL in content
    assert ROUTE_DISPATCH_EMAIL not in content


async def test_incomplete_delivery_count_is_reported_and_not_recorded() -> None:
    """A provider count that does not cover every recipient is refused with the numbers."""
    repository = AsyncMock()
    batch = CampaignBatch(
        kind=EmailCampaignKind.INVITES, zip_filename="invites.zip", named_emails=[], giver_ids=()
    )
    with pytest.raises(RuntimeError, match=r"sent=1, failed=0, recipients=0, emails=0\."):
        await batch.record_delivery(repository, "draw", 1)
    repository.record_campaign.assert_not_awaited()


async def test_campaign_delivery_maps_failed_provider_indexes_to_givers() -> None:
    """Provider positions become exact sent and failed giver IDs in campaign storage."""
    repository = AsyncMock()
    previous = CampaignDelivery(recorded_at="previous", sent=("p_001",), failed=())
    messages = [
        (f"{giver_id}.eml", mailer.PreparedEmail(f"{giver_id}@example.com", "Subject", "", ""))
        for giver_id in ("p_001", "p_002", "p_003")
    ]
    batch = CampaignBatch(
        kind=EmailCampaignKind.INVITES,
        zip_filename="invites.zip",
        named_emails=messages,
        giver_ids=("p_001", "p_002", "p_003"),
        previous=previous,
        arrival_date_label="Dec 20th",
    )

    await batch.record_delivery(repository, "draw-1", 2, failed=frozenset({1}))

    repository.record_campaign.assert_awaited_once()
    call = repository.record_campaign.await_args
    assert call is not None
    assert call.args[:2] == ("draw-1", EmailCampaignKind.INVITES)
    delivery = call.args[2]
    assert isinstance(delivery, CampaignDelivery)
    assert delivery.sent == ("p_001", "p_003")
    assert delivery.failed == ("p_002",)
    assert delivery.arrival_date_label == "Dec 20th"
    assert call.kwargs == {"previous": previous}


def _extract_html_body(eml_bytes: bytes) -> str:
    """Return the HTML part of a raw email message."""
    msg = BytesParser(policy=policy.default).parsebytes(eml_bytes)
    html_part = msg.get_body(preferencelist=("html",))
    assert html_part is not None
    content = html_part.get_content()
    assert isinstance(content, str)
    return content


def test_prepared_email_validates_multiple_recipients_and_formats_transports() -> None:
    """Grouped mail validates every address and exposes canonical transport separators."""
    prepared = mailer.PreparedEmail(
        to="ignored@example.com",
        recipients=("alpha@example.com", "beta@example.com"),
        subject="Team update",
        plain_body="Hello",
        html_body="<p>Hello</p>",
    )

    assert prepared.recipients == ("alpha@example.com", "beta@example.com")
    assert prepared.to == "alpha@example.com, beta@example.com"
    assert prepared.outlook_to == "alpha@example.com; beta@example.com"
    assert str(prepared.to_email_message()["To"]) == prepared.to

    with pytest.raises(ValueError, match="forbidden control"):
        mailer.PreparedEmail(
            to="ignored@example.com",
            recipients=("safe@example.com\r\nBcc: victim@example.com",),
            subject="Unsafe",
            plain_body="No",
            html_body="<p>No</p>",
        )


async def test_reveal_day_and_grouped_event_thank_you_campaigns_are_safe() -> None:
    """Announcement mail is individual, while closing mail chunks all participants in To."""
    manifest = sample_manifest("event-campaigns", count=51)
    settings = AppSettings(
        app_env=AppEnv.TEST,
        portal_base_url="https://santa.example.com",
        event_title="Secret Santa 2026",
        dispatch_date_label="Dec 15th",
        arrival_date_label="Dec 19th",
        reveal_date_label="Dec 22nd",
    )

    announcement = await build_campaign_batch(
        manifest=manifest,
        kind=EmailCampaignKind.REVEAL_DAY,
        settings=settings,
    )
    assert len(announcement.named_emails) == 51
    announcement_content = announcement.named_emails[0][1].plain_body
    assert "Secret Santas will be revealed on Dec 22nd" in announcement_content
    assert "Dec 15th" not in announcement_content
    assert "Dec 19th" not in announcement_content
    assert all(entry.giver_email not in announcement_content for entry in manifest.entries)

    grouped = await build_campaign_batch(
        manifest=manifest,
        kind=EmailCampaignKind.EVENT_THANK_YOU,
        settings=settings,
    )
    assert grouped.giver_ids == ("p_001", "p_051")
    assert [len(message.recipients) for _, message in grouped.named_emails] == [50, 1]
    assert grouped.named_emails[0][1].to == ", ".join(
        entry.giver_email for entry in manifest.entries[:50]
    )
    closing_content = grouped.named_emails[0][1].plain_body
    assert all(label not in closing_content for label in ("Dec 15th", "Dec 19th", "Dec 22nd"))
    assert all(entry.giver_name not in closing_content for entry in manifest.entries)

    safe_settings = settings.model_copy(update={"test_safe_recipient_override": "safe@example.com"})
    safe_grouped = await build_campaign_batch(
        manifest=manifest,
        kind=EmailCampaignKind.EVENT_THANK_YOU,
        settings=safe_settings,
    )
    assert all(
        message.recipients == ("safe@example.com",) for _, message in safe_grouped.named_emails
    )


def _write_team_excel(path: Path) -> Path:
    """Write a four person sample participant sheet and return its path."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Participants"
    ws.append(list(EXPECTED_INPUT_HEADERS))
    ws.append(
        [
            "johndoe",
            "Board games, coffee",
            "101 Oak Street",
            9876543210,
            "johndoe@example.com",
            "Perfumes",
        ]
    )
    ws.append(["janedoe", "", "202 Pine Street", 9876543211, "janedoe@example.com", ""])
    ws.append(["alexroe", "Sci-fi books", "303 Cedar Lane", 9876543212, "alexroe@example.com", ""])
    ws.append(["samroe", "", "404 Birch Road", 9876543213, "samroe@example.com", "Nuts"])
    wb.save(path)
    wb.close()
    return path


async def _dispatch_draw(
    tmp_path: Path,
) -> tuple[AppSettings, RelationalManifestRepository, DrawManifest]:
    """Run a draft draw and mark one giver as dispatched and one as not."""
    repo = InMemoryDriver().fresh_repository()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr("m" * 40),
        test_safe_recipient_override="preview@example.com",
        portal_base_url="https://example.com",
        google_script_webhook_url="https://script.google.com/macros/s/test/exec",
        google_script_secret=SecretStr("test-webhook-secret"),
    )
    await run_init_draw(
        excel_path=_write_team_excel(tmp_path / "team.xlsx"),
        output_dir=tmp_path / "invites",
        settings=settings,
        action=CliInitDrawAction.DRAFT,
        pbkdf2_iterations=1_000,
        repository=repo,
    )
    manifest = await repo.fetch_manifest()
    assert manifest is not None
    await repo.record_dispatch_status("p_001", dispatched=True, updated_at_iso="now")
    await repo.record_dispatch_status("p_002", dispatched=False, updated_at_iso="now")
    return settings, repo, manifest


@pytest.mark.parametrize(
    ("kind", "folder"),
    [
        (EmailCampaignKind.DISPATCH_REQUEST, "dispatch_requests"),
        (EmailCampaignKind.DISPATCH_REMINDERS, "dispatch_reminders"),
    ],
)
async def test_dispatch_cli_and_zip_keep_the_same_names(
    tmp_path: Path, kind: EmailCampaignKind, folder: str
) -> None:
    """The CLI folder and the zip file name both use the same campaign name."""
    settings, _, manifest = await _dispatch_draw(tmp_path)
    args = cli.build_parser().parse_args([OrganizerCommand.MAIL, "--kind", kind.value])
    batch = await build_campaign_batch(manifest=manifest, kind=kind, settings=settings)
    assert args.output_dir is None
    assert Path("drafts") / folder == CAMPAIGN_DRAFT_DIRS[kind]
    assert batch.zip_filename == f"{folder}_{manifest.draw_id}.zip"


async def test_failed_pin_delivery_logs_context_without_message_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed PIN send logs the giver id but never the email or error text."""
    settings, _, manifest = await _dispatch_draw(tmp_path)
    email = InMemoryEmailPlugin()
    entry = manifest.entries[0]
    relay = AsyncMock(side_effect=EmailTransportError(f"relay detail: {entry.giver_email}"))
    monkeypatch.setattr(email, "send_messages", relay)
    recovery = RecoveryMailer(settings, None, email=email)
    await recovery.request_pin(manifest, entry)
    assert relay.await_args is not None
    (message,) = relay.await_args.args[0]
    assert any(record.exc_info and entry.giver_id in record.message for record in caplog.records)
    assert entry.giver_email not in caplog.text
    assert "relay detail" not in caplog.text
    link = next(word for word in message.plain_body.split() if word.startswith("https://"))
    assert urlsplit(link).fragment not in caplog.text


async def test_cancelled_pin_delivery_discards_recovery_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled PIN send leaves no usable recovery link behind."""
    settings, _, manifest = await _dispatch_draw(tmp_path)
    email = InMemoryEmailPlugin()
    relay = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(email, "send_messages", relay)
    recovery = RecoveryMailer(settings, None, email=email)
    with pytest.raises(asyncio.CancelledError):
        await recovery.request_pin(manifest, manifest.entries[0])
    assert relay.await_args is not None
    (message,) = relay.await_args.args[0]
    link = next(word for word in message.plain_body.split() if word.startswith("https://"))
    assert recovery.redeem_pin(urlsplit(link).fragment, manifest) is None


async def test_receipt_cli_gate_force_override_and_draft_visibility(tmp_path: Path) -> None:
    """CLI uses the same gate, while a forced draft cannot open receipt panels."""
    settings, repo, manifest = await _dispatch_draw(tmp_path)
    output = tmp_path / "receipt-drafts"

    with pytest.raises(ReceiptCampaignGateError, match="2 dispatched gifts"):
        await run_mail(
            kind=EmailCampaignKind.RECEIPT_REQUEST,
            output_dir=output,
            settings=settings,
            repository=repo,
            action=CliMailAction.DRAFT,
        )

    result = await run_mail(
        kind=EmailCampaignKind.RECEIPT_REQUEST,
        output_dir=output,
        settings=settings,
        force=True,
        repository=repo,
        action=CliMailAction.DRAFT,
    )
    assert result.drafted_count == len(manifest.entries)
    assert list(output.rglob("*_receipt_request.eml"))
    saved = await repo.fetch_manifest()
    assert saved is not None
    assert all(entry.receipt_request is None for entry in saved.entries)


async def test_dispatch_and_recovery_render_outside_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Email rendering runs on worker threads and never on the event loop thread."""
    settings, repo, manifest = await _dispatch_draw(tmp_path)
    loop_thread = threading.get_ident()
    render_threads: list[int] = []
    render_message = Mock(wraps=mailer._render_prepared_email)

    def render(**kwargs: object) -> mailer.PreparedEmail:
        """Record the calling thread, then render the email."""
        render_threads.append(threading.get_ident())
        message = render_message(**kwargs)
        assert isinstance(message, mailer.PreparedEmail)
        return message

    monkeypatch.setattr(mailer, "_render_prepared_email", render)
    result = await run_mail(
        kind=EmailCampaignKind.DISPATCH_REMINDERS,
        output_dir=tmp_path / "dispatch",
        settings=settings,
        action=CliMailAction.DRAFT,
        repository=repo,
    )
    recovery = RecoveryMailer(settings, None, email=InMemoryEmailPlugin())
    entry = manifest.entries[0]
    assert await recovery.resend_dispatch(manifest, entry)
    await recovery.request_pin(manifest, entry)
    assert len(render_threads) == result.drafted_count + 2
    assert loop_thread not in render_threads


@pytest.mark.parametrize(
    "argv",
    [
        [
            OrganizerCommand.INIT_DRAW,
            "--excel",
            "team.xlsx",
            "--action",
            CliInitDrawAction.SEND.value,
            "--via",
            CliMailTransport.SMTP.value,
        ],
        *[
            [
                OrganizerCommand.MAIL,
                "--kind",
                kind.value,
                "--action",
                CliMailAction.SEND.value,
                "--via",
                CliMailTransport.SMTP.value,
            ]
            for kind in EmailCampaignKind
        ],
    ],
)
def test_organizer_commands_expose_explicit_smtp_send(argv: list[str]) -> None:
    """Draw initialization and every campaign select SMTP through one action syntax."""
    parsed = cli.build_parser().parse_args(argv)

    assert parsed.action == CliMailAction.SEND
    assert parsed.via == CliMailTransport.SMTP


def test_retry_campaign_preserves_unified_default_delivery() -> None:
    """Retry leaves action and transport omitted so settings select them consistently."""
    args = cli.build_parser().parse_args(
        [OrganizerCommand.MAIL, "--kind", EmailCampaignKind.INVITES.value, "--retry"]
    )

    assert args.retry is True
    assert args.action is None
    assert args.via is None


@pytest.mark.parametrize("kind", list(EmailCampaignKind))
async def test_campaign_target_selection_never_decrypts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: EmailCampaignKind
) -> None:
    """Queue target selection uses status and sealed-vault presence without decryption."""
    _, _, manifest = await _dispatch_draw(tmp_path)
    pin_decrypt = AsyncMock(side_effect=AssertionError("PIN decryption must wait for a sender"))
    fallback_decrypt = Mock(side_effect=AssertionError("Pairing decryption must wait for a sender"))
    monkeypatch.setattr("backend.services.campaigns.resolve_manifest_pins", pin_decrypt)
    monkeypatch.setattr(
        "backend.services.campaigns._decrypt_fallback_entries_sync", fallback_decrypt
    )

    selected = select_campaign_targets(manifest, kind=kind, include_revealed=False)

    assert selected.giver_ids
    assert all(
        entry_id in {entry.giver_id for entry in manifest.entries}
        for entry_id in selected.giver_ids
    )
    pin_decrypt.assert_not_awaited()
    fallback_decrypt.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    [
        EmailCampaignKind.DISPATCH_REQUEST,
        EmailCampaignKind.DISPATCH_REMINDERS,
        EmailCampaignKind.RECEIPT_REQUEST,
        EmailCampaignKind.RECEIPT_REMINDERS,
    ],
)
def test_check_in_campaigns_skip_organizer_confirmed_participants(kind: EmailCampaignKind) -> None:
    """Initial requests and reminders use the same confirmed-status skip rule."""
    manifest = sample_manifest()
    is_receipt = kind in (EmailCampaignKind.RECEIPT_REQUEST, EmailCampaignKind.RECEIPT_REMINDERS)
    status_attr = "received" if is_receipt else "dispatched"
    setattr(manifest.entries[0], status_attr, True)
    setattr(manifest.entries[1], status_attr, False)
    setattr(manifest.entries[2], status_attr, None)

    selected = select_campaign_targets(manifest, kind=kind)

    assert selected.giver_ids == ("p_002", "p_003", "p_004", "p_005")
    assert selected.skipped_count == 1


@pytest.mark.parametrize(
    ("kind", "status", "include_revealed", "expected"),
    [
        (EmailCampaignKind.INVITES, ParticipantStatus.REVEALED, False, True),
        (EmailCampaignKind.REMINDERS, ParticipantStatus.PENDING, False, True),
        (EmailCampaignKind.REMINDERS, ParticipantStatus.REVEALED, False, False),
        (EmailCampaignKind.REMINDERS, ParticipantStatus.REVEALED, True, True),
        (EmailCampaignKind.REMINDERS, ParticipantStatus.FALLBACK_SENT, True, False),
        (EmailCampaignKind.UNREVEALED_FALLBACK, ParticipantStatus.PENDING, False, True),
        (EmailCampaignKind.UNREVEALED_FALLBACK, ParticipantStatus.REVEALED, False, False),
        (
            EmailCampaignKind.UNREVEALED_FALLBACK,
            ParticipantStatus.FALLBACK_SENT,
            False,
            False,
        ),
        (EmailCampaignKind.REVEAL_DAY, ParticipantStatus.FALLBACK_SENT, False, True),
        (EmailCampaignKind.EVENT_THANK_YOU, ParticipantStatus.REVEALED, False, True),
    ],
)
def test_campaign_eligibility_truth_table_for_non_check_in_kinds(
    kind: EmailCampaignKind,
    status: ParticipantStatus,
    include_revealed: bool,
    expected: bool,
) -> None:
    """Reminder, fallback, and announcement kinds use their exact participant rules."""
    entry = sample_manifest().entries[0].model_copy(update={"status": status})

    assert (
        is_campaign_target_eligible(
            entry,
            kind=kind,
            include_revealed=include_revealed,
        )
        is expected
    )


def test_invite_campaign_requires_an_encrypted_pin_vault_blob() -> None:
    """Legacy manifests without a PIN blob cannot enter the invite campaign."""
    entry = sample_manifest().entries[0].model_copy(update={"pin_encrypted_blob": None})

    with pytest.raises(MissingPinVaultError, match="encrypted PIN vault blobs"):
        is_campaign_target_eligible(entry, kind=EmailCampaignKind.INVITES)


async def test_campaign_builder_uses_shared_target_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rendering and queue preparation use the same eligibility selector."""
    settings, _, manifest = await _dispatch_draw(tmp_path)
    selector = Mock(wraps=select_campaign_targets)
    monkeypatch.setattr("backend.services.campaigns.select_campaign_targets", selector)
    await build_campaign_batch(
        manifest=manifest,
        kind=EmailCampaignKind.DISPATCH_REQUEST,
        settings=settings,
    )
    selector.assert_called_once()


async def test_dispatch_campaign_writes_drafts_then_sends_via_smtp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI SMTP delivery audits .eml files and records only acknowledged recipients."""
    settings, repo, manifest = await _dispatch_draw(tmp_path)
    email = InMemoryEmailPlugin()
    monkeypatch.setattr(cli, "build_email_plugin", lambda *_args, **_kwargs: email)

    result = await run_mail(
        kind=EmailCampaignKind.DISPATCH_REQUEST,
        output_dir=tmp_path / "smtp-dispatch",
        settings=settings,
        repository=repo,
        action=CliMailAction.SEND,
        via=CliMailTransport.SMTP,
    )

    assert result.smtp_count == len(manifest.entries) - 1
    assert result.outlook_count == 0
    assert len(list((tmp_path / "smtp-dispatch").rglob("*.eml"))) == len(manifest.entries) - 1
    assert len(email.sent_batches) == 1
    saved = await repo.refresh_if_clean()
    assert saved is not None
    assert saved.entries[0].dispatch_request is None
    assert all(entry.dispatch_request is not None for entry in saved.entries[1:])


@pytest.mark.parametrize(
    ("kind", "expected_count"),
    [
        (EmailCampaignKind.REVEAL_DAY, 4),
        (EmailCampaignKind.EVENT_THANK_YOU, 1),
    ],
)
async def test_cli_send_campaign_supports_new_manual_campaigns(
    tmp_path: Path, kind: EmailCampaignKind, expected_count: int
) -> None:
    """Reveal Day and grouped thank-you mails retain draft-only CLI sending."""
    settings, repo, _ = await _dispatch_draw(tmp_path)
    args = cli.build_parser().parse_args(
        [
            OrganizerCommand.MAIL,
            "--kind",
            kind.value,
            "--action",
            CliMailAction.DRAFT.value,
            "--output-dir",
            str(tmp_path / kind.value),
        ]
    )
    assert args.kind == kind

    result = await run_mail(
        output_dir=args.output_dir,
        kind=kind,
        settings=settings,
        action=CliMailAction.DRAFT,
        repository=repo,
    )

    assert result.drafted_count == expected_count
    assert len(list(args.output_dir.rglob("*.eml"))) == expected_count


def test_organizer_commands_preserve_existing_defaults() -> None:
    """Unified commands keep campaign folders and account defaults."""
    parser = cli.build_parser()
    draw = parser.parse_args([OrganizerCommand.INIT_DRAW, "--excel", "sample.xlsx"])
    reminder = parser.parse_args(
        [OrganizerCommand.MAIL, "--kind", EmailCampaignKind.REMINDERS.value]
    )
    fallback = parser.parse_args(
        [
            OrganizerCommand.MAIL,
            "--kind",
            EmailCampaignKind.UNREVEALED_FALLBACK.value,
            "--unrevealed-file",
            "pending.xlsx",
        ]
    )
    retry = parser.parse_args(
        [OrganizerCommand.MAIL, "--kind", EmailCampaignKind.INVITES.value, "--retry"]
    )

    assert draw.output_dir is None
    assert reminder.output_dir is None
    assert fallback.output_dir is None
    assert retry.output_dir is None
    assert Path("drafts/invites") == CAMPAIGN_DRAFT_DIRS[EmailCampaignKind.INVITES]
    assert Path("drafts/reminders") == CAMPAIGN_DRAFT_DIRS[EmailCampaignKind.REMINDERS]
    assert Path("drafts/unrevealed") == CAMPAIGN_DRAFT_DIRS[EmailCampaignKind.UNREVEALED_FALLBACK]
    assert Path("drafts/retries") == RETRY_DRAFTS_DIR
    assert parser.parse_args(["generate-template"]).out == Path("drafts/sample_participants.xlsx")
    assert parser.parse_args(["setup-mfa"]).account == "organizer"


async def test_initial_dispatch_cli_skips_confirmed_participants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The first dispatch request skips organizer-confirmed givers and records nothing."""
    settings, repo, manifest = await _dispatch_draw(tmp_path)
    settings.outlook_mode = OutlookMode.SEND
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(
        cli, "build_database", lambda config: InMemoryDatabasePlugin(manifests=repo)
    )
    outlook = AsyncMock(return_value=0)
    monkeypatch.setattr(cli, "dispatch_messages_via_outlook", outlook)
    target = tmp_path / "requests"
    arguments = [
        OrganizerCommand.MAIL,
        "--kind",
        EmailCampaignKind.DISPATCH_REQUEST.value,
        "--output-dir",
        str(target),
        "--action",
        CliMailAction.DRAFT.value,
    ]
    assert await asyncio.to_thread(cli.main, arguments) == 0
    outlook.assert_not_awaited()
    files = list(target.rglob("*_dispatch_request.eml"))
    assert len(files) == len(manifest.entries) - 1
    first_run = files[0].parent
    assert first_run != target
    assert manifest.draw_id in first_run.parts
    progress = capsys.readouterr().err
    assert "Writing drafts" in progress
    assert "3/3" in progress
    assert "@" not in progress
    for entry in manifest.entries[1:]:
        path = next(path for path in files if entry.giver_id in path.name)
        html = _extract_html_body(path.read_bytes())
        assert html.count(f"Hi <strong>{entry.giver_name}</strong>,") == 1
        assert "Have you dispatched your gift?" in html
        assert "Reminder" not in html
        assert "Your Private PIN" not in html
        assert "Open Secret Santa Portal" in html
    assert (
        await asyncio.to_thread(cli.main, [*arguments, "--via", CliMailTransport.OUTLOOK.value])
        == 0
    )
    assert len({path.parent for path in target.rglob("*.eml")}) == 2
    assert set(first_run.glob("*.eml")) == set(files)
    outlook.assert_awaited_once()
    assert outlook.await_args is not None
    assert outlook.await_args.kwargs["mode"] == OutlookMode.DRAFTS
    unchanged = await repo.fetch_manifest()
    assert unchanged is not None
    assert all(entry.dispatch_request is None for entry in unchanged.entries)


async def test_partial_smtp_campaign_retries_only_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial SMTP campaign records failures and retries only those recipients."""
    settings, repo, _ = await _dispatch_draw(tmp_path)
    partial_email = InMemoryEmailPlugin(failed_indexes=[1])
    monkeypatch.setattr(cli, "build_email_plugin", lambda *_args, **_kwargs: partial_email)
    with pytest.raises(PartialDeliveryError):
        await run_mail(
            kind=EmailCampaignKind.DISPATCH_REQUEST,
            output_dir=tmp_path / "smtp-partial",
            settings=settings,
            repository=repo,
            action=CliMailAction.SEND,
            via=CliMailTransport.SMTP,
        )
    saved = await repo.refresh_if_clean()
    assert saved is not None
    assert saved.deliveries[EmailCampaignKind.DISPATCH_REQUEST].failed == ("p_003",)

    retry_email = InMemoryEmailPlugin()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(
        cli, "build_database", lambda _settings: InMemoryDatabasePlugin(manifests=repo)
    )
    monkeypatch.setattr(cli, "build_email_plugin", lambda *_args, **_kwargs: retry_email)
    result = await asyncio.to_thread(
        cli.main,
        [
            OrganizerCommand.MAIL,
            "--kind",
            EmailCampaignKind.DISPATCH_REQUEST.value,
            "--retry",
            "--action",
            CliMailAction.SEND.value,
            "--via",
            CliMailTransport.SMTP.value,
            "--output-dir",
            str(tmp_path / "smtp-retry"),
        ],
    )
    assert result == 0
    assert len(retry_email.sent_batches) == 1
    assert len(retry_email.sent_batches[0]) == 1
    assert len(list((tmp_path / "smtp-retry").rglob("*.eml"))) == 1


async def test_partial_outlook_campaign_retries_only_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a partial Outlook send, a retry mails only the givers that failed."""
    settings, repo, manifest = await _dispatch_draw(tmp_path)
    settings.test_safe_recipient_override = ""
    outlook = Mock()
    items = [Mock() for _ in manifest.entries[1:]]
    items[1].Send.side_effect = OSError("mail unavailable")
    outlook.CreateItem.side_effect = items
    with pytest.raises(RuntimeError, match="failed=1"):
        await run_mail(
            kind=EmailCampaignKind.DISPATCH_REQUEST,
            output_dir=tmp_path / "drafts",
            settings=settings,
            repository=repo,
            arrival_date="Dec 21st",
            action=CliMailAction.SEND,
            via=CliMailTransport.OUTLOOK,
            outlook_app_factory=lambda: outlook,
        )
    saved = await repo.refresh_if_clean()
    assert saved is not None
    assert [entry.dispatch_request is not None for entry in saved.entries] == [
        False,
        True,
        False,
        True,
    ]
    send = AsyncMock(return_value=1)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(
        cli, "build_database", lambda config: InMemoryDatabasePlugin(manifests=repo)
    )
    monkeypatch.setattr(cli, "dispatch_messages_via_outlook", send)
    args = [
        OrganizerCommand.MAIL,
        "--kind",
        EmailCampaignKind.DISPATCH_REQUEST.value,
        "--retry",
        "--action",
        CliMailAction.SEND.value,
        "--via",
        CliMailTransport.OUTLOOK.value,
        "--output-dir",
        str(tmp_path / "retry"),
    ]
    assert await asyncio.to_thread(cli.main, args) == 0
    assert await asyncio.to_thread(cli.main, args) == 0
    send.assert_awaited_once()
    assert send.await_args is not None
    (message,) = send.await_args.args[0]
    assert message.to == manifest.entries[2].giver_email
    assert "Dec 21st" in message.plain_body
    saved = await repo.refresh_if_clean()
    assert saved is not None
    assert [entry.dispatch_request is not None for entry in saved.entries] == [
        False,
        True,
        True,
        True,
    ]


async def test_dispatch_outlook_send_records_only_confirmed_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only sends that Outlook confirms are saved, and a wrong count saves nothing."""
    settings, repo, manifest = await _dispatch_draw(tmp_path)
    outlook = AsyncMock(return_value=0)
    monkeypatch.setattr(cli, "dispatch_messages_via_outlook", outlook)

    async def deliver() -> None:
        """Send the dispatch campaign through the faked Outlook sender."""
        await run_mail(
            kind=EmailCampaignKind.DISPATCH_REMINDERS,
            output_dir=tmp_path / "dispatch",
            settings=settings,
            repository=repo,
            action=CliMailAction.SEND,
            via=CliMailTransport.OUTLOOK,
            arrival_date="Dec 21st",
        )

    with pytest.raises(RuntimeError, match="delivery count"):
        await deliver()
    unchanged = await repo.fetch_manifest()
    assert unchanged is not None
    assert all(entry.dispatch_request is None for entry in unchanged.entries)
    outlook.return_value = len(manifest.entries) - 1
    await deliver()
    saved = await repo.refresh_if_clean()
    assert saved is not None
    assert saved.verify_integrity()
    assert saved.manifest_hash == manifest.manifest_hash
    for entry in saved.entries:
        if entry.giver_id == "p_001":
            assert entry.dispatch_request is None
        else:
            assert entry.dispatch_request is not None
            assert entry.dispatch_request.arrival_date_label == "Dec 21st"

    email = InMemoryEmailPlugin()
    target = next(entry for entry in saved.entries if entry.dispatch_request is not None)
    assert await RecoveryMailer(settings, None, email=email).resend_dispatch(saved, target)
    assert len(email.sent_batches) == 1
    (replacement,) = email.sent_batches[0]
    assert "Target arrival: Dec 21st" in replacement.plain_body
    assert f"Dispatch by: {settings.dispatch_date_label}" in replacement.plain_body


async def test_dispatch_reminders_only_include_no_and_unanswered(tmp_path: Path) -> None:
    """Reminders skip givers who already dispatched and cover the rest."""
    settings, repo, manifest = await _dispatch_draw(tmp_path)
    result = await run_mail(
        kind=EmailCampaignKind.DISPATCH_REMINDERS,
        output_dir=tmp_path / "dispatch",
        settings=settings,
        action=CliMailAction.DRAFT,
        repository=repo,
    )
    assert result.drafted_count == 3
    assert result.skipped_count == 1
    files = sorted((tmp_path / "dispatch").rglob("*.eml"))
    assert len(files) == 3
    assert not any("p_001" in path.name for path in files)
    assert any("p_002" in path.name for path in files)
    assert all("Gift Dispatch Reminder" in _extract_html_body(path.read_bytes()) for path in files)
    for path in files:
        message = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        assert message["To"] == settings.test_safe_recipient_override
        plain_part = message.get_body(preferencelist=("plain",))
        assert plain_part is not None
        text = str(plain_part.get_content())
        html = _extract_html_body(path.read_bytes())
        assert html.count("Hi <strong>") == 1
        assert "Your Private PIN" not in html + text
        assert "TEST ENVIRONMENT" in html
        for body in (html, text):
            assert "Open Secret Santa Portal" in body
            assert "7 days" in body
            assert settings.dispatch_date_label in body
            assert settings.reveal_date_label in body
        assert f"Dispatch by: {settings.dispatch_date_label}" in text
        assert f"Target arrival: {settings.reveal_date_label}" in text
        links = [
            word
            for word in text.split()
            if word.startswith(settings.portal_base_url) and "#" in word
        ]
        assert len(links) == 1
        assert ROUTE_CHECK_IN_EMAIL in links[0]
        assert f'href="{links[0]}"' in html
        assert "Review and confirm" in text
        assert "Review and confirm" in html
        claim = read_check_in_update_link(
            urlsplit(links[0]).fragment, settings=settings, draw_id=manifest.draw_id
        )
        assert claim is not None
        assert claim.purposes == (CheckInPurpose.DISPATCH,)
        assert f"_{claim.giver_id}_" in path.name


def test_giver_and_shipping_emails_show_all_three_dates() -> None:
    """Ordering and shipping mail includes Dispatch by, Arrive by, and Reveal day."""
    manifest = sample_manifest()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        portal_base_url="https://santa.example.com",
        dispatch_date_label="Dec 15th",
        arrival_date_label="Dec 19th",
        reveal_date_label="Dec 22nd",
    )
    messages = [
        mailer.prepare_invite_pin_email(
            giver_name="johndoe",
            giver_email="johndoe@example.com",
            pin="Ab3Def9Z",
            settings=settings,
        ),
        mailer.prepare_reminder_email(
            giver_name="johndoe",
            giver_email="johndoe@example.com",
            pin="Ab3Def9Z",
            has_revealed=False,
            settings=settings,
        ),
        prepare_check_in_email(
            entry=manifest.entries[0],
            draw_id=manifest.draw_id,
            settings=settings,
            initial=True,
            purpose=CheckInPurpose.DISPATCH,
        ),
    ]

    for message in messages:
        content = message.plain_body + message.html_body
        assert "Dec 15th" in content
        assert "Dec 19th" in content
        assert "Dec 22nd" in content


def test_invite_email_theme_content_and_xss_autoescaping() -> None:
    """Invite email uses crimson/cream branding, event guidelines, and escapes HTML injection."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        portal_base_url="https://santa.example.com",
    )
    msg = build_invite_pin_email(
        giver_name="johndoe <script>alert('xss')</script>",
        giver_email="johndoe@example.com",
        pin="Ab3Def9Z",
        settings=settings,
    )
    raw_bytes = msg.as_bytes()
    html = _extract_html_body(raw_bytes)

    assert BRAND_CRIMSON in html
    assert BRAND_CREAM in html
    assert settings.budget_label in html
    assert settings.dispatch_date_label in html
    assert settings.reveal_date_label in html
    assert "Ab3Def9Z" in html
    assert "https://santa.example.com" in html
    assert "TEST ENVIRONMENT" in html
    assert "Base62" not in html
    assert "Base62" not in raw_bytes.decode("utf-8", errors="ignore")
    assert 'id="invitePinCode"' in html
    assert "user-select:all" in html
    assert ">Ab3Def9Z<" in html
    assert "Double-click the PIN above to copy" in html
    assert "<script>alert(" not in html
    assert "&lt;script&gt;" in html
    assert msg["X-Unsent"] == "1"


def test_direct_reveal_email_renders_optional_hints_and_escapes_xss() -> None:
    """Direct reveal email shows Name, Email, Address, Phone always + optional hints iff present."""
    settings = AppSettings(app_env=AppEnv.TEST)
    payload_with_hints = RecipientPayload(
        name="janedoe",
        email="janedoe@example.com",
        address="202 Pine Street <img src=x onerror=alert(1)>",
        phone="9876543211",
        interests="Watercolor painting",
        please_avoid="Candles",
    )
    msg = build_direct_reveal_email(
        giver_name="johndoe",
        giver_email="johndoe@example.com",
        recipient=payload_with_hints,
        settings=settings,
    )
    html = _extract_html_body(msg.as_bytes())
    assert BRAND_CRIMSON in html
    assert BRAND_CREAM in html
    assert "janedoe" in html
    assert "janedoe@example.com" in html
    assert "Watercolor painting" in html
    assert "Candles" in html
    assert "9876543211" in html
    assert "<img src=x" not in html
    assert "&lt;img src=x" in html

    # When optional fields are empty, Name + Email + Address + Phone render; optional boxes omitted
    payload_minimal = RecipientPayload(
        name="alexroe",
        email="alexroe@example.com",
        address="303 Cedar Lane",
        phone="9876543212",
    )
    msg_min = build_direct_reveal_email(
        giver_name="samroe",
        giver_email="samroe@example.com",
        recipient=payload_minimal,
        settings=settings,
    )
    html_min = _extract_html_body(msg_min.as_bytes())
    assert "alexroe" in html_min
    assert "alexroe@example.com" in html_min
    assert "303 Cedar Lane" in html_min
    assert "9876543212" in html_min
    assert "Interests (Helpful hint" not in html_min
    assert "Please Avoid (Optional note)" not in html_min


async def test_seed_blocks_sending_before_the_draw_is_saved(tmp_path: Path) -> None:
    """With a seed, Outlook send is refused up front while drafts still work."""
    settings = AppSettings(
        app_env=AppEnv.TEST, master_encryption_key=SecretStr("m" * 40), deterministic_seed=5
    )
    repo = InMemoryDriver().fresh_repository()
    excel_path = _write_team_excel(tmp_path / "team_seeded.xlsx")

    with pytest.raises(mailer.SeedBlocksMailError, match="no email was sent"):
        await run_init_draw(
            excel_path=excel_path,
            output_dir=tmp_path / "sent",
            settings=settings,
            action=CliInitDrawAction.SEND,
            via=CliMailTransport.OUTLOOK,
            pbkdf2_iterations=1_000,
            repository=repo,
        )
    assert await repo.fetch_manifest() is None

    drafts = await run_init_draw(
        excel_path=excel_path,
        output_dir=tmp_path / "drafts",
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=repo,
    )
    assert drafts.drafted_count == 4
    assert drafts.outlook_count == 0


async def test_cli_init_draw_and_targeted_fallback_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify init-draw, overwrite protection, and targeted local fallback drafts."""
    excel_path = _write_team_excel(tmp_path / "team.xlsx")
    invite_dir = tmp_path / "drafts_invites"
    fallback_dir = tmp_path / "drafts_unrevealed"

    master_key = "m" * 40
    driver = InMemoryDriver()
    cli_repo = driver.fresh_repository()

    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=2026,
    )

    summary = await run_init_draw(
        excel_path=excel_path,
        output_dir=invite_dir,
        settings=settings,
        force_reinitialize=False,
        pbkdf2_iterations=1_000,
        repository=cli_repo,
    )
    captured = capsys.readouterr()

    eml_files = sorted(invite_dir.rglob("*.eml"))
    assert len(eml_files) == 4
    assert summary.drafted_count == 4
    assert summary.outlook_count == 0

    # Extract each participant's PIN from their .eml plain text and ensure zero stdout leakage
    import re

    for eml_path in eml_files:
        parsed = BytesParser(policy=policy.default).parsebytes(eml_path.read_bytes())
        assert parsed["From"] is None
        assert parsed["X-Unsent"] == "1"
        plain_part = parsed.get_body(preferencelist=("plain",))
        assert plain_part is not None
        pin_match = re.search(r"Your Private PIN:\s*([A-Za-z0-9]+)", plain_part.get_content())
        assert pin_match is not None
        extracted_pin = pin_match.group(1)
        assert extracted_pin not in captured.out
        assert extracted_pin not in repr(summary)

    # Attempting second init-draw without force_reinitialize fails closed
    with pytest.raises(RuntimeError, match="already exists"):
        await run_init_draw(
            excel_path=excel_path,
            output_dir=invite_dir,
            settings=settings,
            force_reinitialize=False,
            pbkdf2_iterations=1_000,
            repository=driver.fresh_repository(),
        )

    # Simulate p_001 revealing on the web portal and flushing
    web_repo = driver.fresh_repository()
    await web_repo.record_reveal("p_001", "2026-12-12T10:00:00+00:00")
    await web_repo.flush()

    manifest_mid = await web_repo.fetch_manifest()
    assert manifest_mid is not None

    # Admin downloads unrevealed .xlsx (contains p_002, p_003, p_004)
    unrevealed_xlsx = tmp_path / "unrevealed_export.xlsx"
    unrevealed_xlsx.write_bytes(export_unrevealed_excel_bytes(manifest_mid))

    # Race condition simulation: p_002 reveals and flushes before fallback mail runs
    await web_repo.record_reveal("p_002", "2026-12-12T10:05:00+00:00")
    await web_repo.flush()

    fallback_result = await run_mail(
        kind=EmailCampaignKind.UNREVEALED_FALLBACK,
        unrevealed_excel_path=unrevealed_xlsx,
        output_dir=fallback_dir,
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=driver.fresh_repository(),
    )

    # Only p_003 and p_004 remain unrevealed, so exactly 2 direct reveal .eml drafts are written
    assert fallback_result.kind == EmailCampaignKind.UNREVEALED_FALLBACK
    assert fallback_result.action == CliMailAction.DRAFT
    assert fallback_result.via == CliMailTransport.LOCAL
    assert fallback_result.drafted_count == 2
    fallback_emls = sorted(fallback_dir.rglob("*.eml"))
    assert len(fallback_emls) == 2

    fresh_repo = driver.fresh_repository()
    final_manifest = await fresh_repo.fetch_manifest()
    assert final_manifest is not None
    status_by_id = {e.giver_id: e.status for e in final_manifest.entries}
    assert status_by_id["p_001"] == ParticipantStatus.REVEALED
    assert status_by_id["p_002"] == ParticipantStatus.REVEALED
    assert status_by_id["p_003"] == ParticipantStatus.PENDING
    assert status_by_id["p_004"] == ParticipantStatus.PENDING
    await fresh_repo.mark_fallback_sent(["p_003"], "2026-12-12T11:00:00+00:00")
    reminders = await run_mail(
        kind=EmailCampaignKind.REMINDERS,
        output_dir=tmp_path / "pending",
        settings=settings,
        repository=fresh_repo,
        pbkdf2_iterations=1_000,
        action=CliMailAction.DRAFT,
    )
    assert reminders.drafted_count == 1


async def test_eml_double_click_plus_desktop_outlook_drafts_and_send_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify .eml double-click files + Desktop Outlook COM both in 'drafts' and 'send' modes."""
    excel_path = _write_team_excel(tmp_path / "team_outlook.xlsx")
    invite_dir = tmp_path / "outlook_invites"
    driver = InMemoryDriver()

    class FakeOutlookMailItem:
        """Stand-in for an Outlook mail item that records save and send calls."""

        def __init__(self) -> None:
            """Start with empty fields and no save or send."""
            self.To = ""
            self.Subject = ""
            self.Body = ""
            self.HTMLBody = ""
            self.saved = False
            self.sent = False

        def Save(self) -> None:  # noqa: N802
            """Mark the item as saved."""
            self.saved = True

        def Send(self) -> None:  # noqa: N802
            """Mark the item as sent."""
            self.sent = True

    created_items: list[FakeOutlookMailItem] = []

    class FakeOutlookApp:
        """Stand-in for the Outlook application that hands out fake mail items."""

        def CreateItem(self, item_type: int) -> FakeOutlookMailItem:  # noqa: N802
            """Create and track a fake mail item."""
            assert item_type == 0
            item = FakeOutlookMailItem()
            created_items.append(item)
            return item

    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr("m" * 40),
        test_safe_recipient_override="my-outlook-test@example.com",
    )

    # Draft locally and through Outlook, without sending.
    res_drafts = await run_init_draw(
        excel_path=excel_path,
        output_dir=invite_dir,
        settings=settings,
        action=CliInitDrawAction.DRAFT,
        via=CliMailTransport.OUTLOOK,
        pbkdf2_iterations=1_000,
        repository=driver.fresh_repository(),
        outlook_app_factory=FakeOutlookApp,
    )
    assert res_drafts.drafted_count == 4
    assert res_drafts.outlook_count == 4
    assert len(list(invite_dir.rglob("*.eml"))) == 4
    assert len(created_items) == 4
    assert all(item.saved is True and item.sent is False for item in created_items)
    assert all(item.To == "my-outlook-test@example.com" for item in created_items)
    assert all(
        BRAND_CRIMSON in item.HTMLBody and BRAND_CREAM in item.HTMLBody for item in created_items
    )

    # Send all four items through Outlook after reinitializing the draw.
    created_items.clear()
    res_send = await run_init_draw(
        excel_path=excel_path,
        output_dir=tmp_path / "outlook_send_invites",
        settings=settings,
        force_reinitialize=True,
        action=CliInitDrawAction.SEND,
        via=CliMailTransport.OUTLOOK,
        pbkdf2_iterations=1_000,
        repository=driver.fresh_repository(),
        outlook_app_factory=FakeOutlookApp,
    )
    assert res_send.drafted_count == 4
    assert res_send.outlook_count == 4
    assert len(created_items) == 4
    assert all(item.sent is True and item.saved is False for item in created_items)

    # 3) Render platform strictly blocks Desktop Outlook automation
    monkeypatch.setenv("RENDER", "true")
    msg = build_invite_pin_email(
        giver_name="johndoe",
        giver_email="johndoe@example.com",
        pin="AbCdEf99",
        settings=settings,
    )
    with pytest.raises(RuntimeError, match="Render"):
        await dispatch_messages_via_outlook(
            [msg],
            settings=settings,
            mode=OutlookMode.SEND,
            app_factory=FakeOutlookApp,
        )


def test_reminder_email_individualistic_content_and_xss_autoescaping() -> None:
    """Reminder email personalizes greeting, includes PIN, and matches reminder design."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        portal_base_url="https://santa.example.com",
        dispatch_date_label="20th Dec",
    )
    msg_with_pin = build_reminder_email(
        giver_name="johndoe <script>alert(1)</script>",
        giver_email="johndoe@example.com",
        pin="Xy9Za2Bc",
        has_revealed=False,
        settings=settings,
    )
    html = _extract_html_body(msg_with_pin.as_bytes())

    assert BRAND_CRIMSON in html
    assert BRAND_CREAM in html
    assert "Secret Santa Reminder" in html
    assert "Time to get gifting!" in html
    assert "Dispatch by: <strong>20th Dec</strong>" in html
    assert f"Make sure the gift arrives by {settings.reveal_date_label}." in html
    assert "Key detail while ordering" in html
    assert "name, address and phone number" in html
    assert "your identity is not revealed" in html
    assert "Happy gifting!" in html
    assert "Xy9Za2Bc" in html
    assert "https://santa.example.com/" in html
    assert "<script>alert(1)" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert msg_with_pin["X-Unsent"] == "1"


async def test_cli_send_reminders_targets_pending_and_keeps_status_pending(
    tmp_path: Path,
) -> None:
    """Verify reminder mail drafts for pending users without changing status."""
    excel_path = _write_team_excel(tmp_path / "team_rem.xlsx")
    invite_dir = tmp_path / "invites"
    reminder_dir = tmp_path / "reminders"

    master_key = "m" * 40
    driver = InMemoryDriver()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=2026,
    )

    await run_init_draw(
        excel_path=excel_path,
        output_dir=invite_dir,
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=driver.fresh_repository(),
    )

    # Simulate p_001 revealing on the web portal
    web_repo = driver.fresh_repository()
    await web_repo.record_reveal("p_001", "2026-12-13T09:00:00+00:00")
    await web_repo.flush()

    # Run reminders without a separate Excel file.
    rem_result = await run_mail(
        kind=EmailCampaignKind.REMINDERS,
        output_dir=reminder_dir,
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=driver.fresh_repository(),
    )

    # 3 participants are still PENDING, 1 is REVEALED (skipped)
    assert rem_result.drafted_count == 3
    assert rem_result.skipped_count == 1
    assert rem_result.action == CliMailAction.DRAFT
    assert rem_result.via == CliMailTransport.LOCAL
    rem_files = sorted(reminder_dir.rglob("*_reminder.eml"))
    assert len(rem_files) == 3

    # Each reminder EML contains that participant's name and re-includes their Private PIN
    for eml_path in rem_files:
        html = _extract_html_body(eml_path.read_bytes())
        assert "Secret Santa Reminder" in html
        assert "Your Private PIN" in html

    # Crucially, stored status remains PENDING (not FALLBACK_SENT)
    check_manifest = await driver.fresh_repository().fetch_manifest()
    assert check_manifest is not None
    status_by_id = {e.giver_id: e.status for e in check_manifest.entries}
    assert status_by_id["p_001"] == ParticipantStatus.REVEALED
    assert status_by_id["p_002"] == ParticipantStatus.PENDING
    assert status_by_id["p_003"] == ParticipantStatus.PENDING
    assert status_by_id["p_004"] == ParticipantStatus.PENDING


@pytest.mark.parametrize(
    "acknowledgement",
    [
        {"ok": True},
        {"ok": True, "sent_count": True},
        {"ok": True, "sent_count": "1"},
        {"ok": True, "sent_count": 0},
        {"ok": True, "sent_count": 2},
    ],
)
async def test_dispatch_relay_requires_an_exact_delivery_count(
    tmp_path: Path, acknowledgement: dict[str, object]
) -> None:
    """The relay fails unless it confirms exactly one delivery for one message."""
    settings, _, manifest = await _dispatch_draw(tmp_path)
    message = prepare_dispatch_email(
        entry=manifest.entries[0], draw_id=manifest.draw_id, initial=True, settings=settings
    )
    transport = httpx.MockTransport(
        lambda request: httpx.Response(HTTPStatus.OK, json=acknowledgement)
    )
    with pytest.raises(RuntimeError, match="delivery count"):
        await dispatch_messages_via_google_script(
            [message],
            webhook_url="https://script.google.com/macros/s/deployment_id/exec",
            webhook_secret=secrets.token_urlsafe(),
            transport=transport,
        )


async def test_direct_apps_script_dispatch_raises_runtime_error_on_http_failure(
    tmp_path: Path,
) -> None:
    """The legacy Apps Script helper reports provider failure as RuntimeError directly."""
    settings, _, manifest = await _dispatch_draw(tmp_path)
    message = prepare_dispatch_email(
        entry=manifest.entries[0], draw_id=manifest.draw_id, initial=True, settings=settings
    )
    transport = httpx.MockTransport(
        lambda request: httpx.Response(HTTPStatus.BAD_GATEWAY, text="relay unavailable")
    )

    with pytest.raises(RuntimeError, match=r"HTTP 502"):
        await dispatch_messages_via_google_script(
            [message],
            webhook_url="https://script.google.com/macros/s/deployment_id/exec",
            webhook_secret=secrets.token_urlsafe(),
            transport=transport,
        )


async def test_eml_zip_builder_and_google_apps_script_https_relay() -> None:
    """Verify .zip archive builder, Google Apps Script HTTPS relay, and Code.gs file."""
    settings = AppSettings(app_env=AppEnv.TEST)
    msg1 = build_invite_pin_email(
        giver_name="johndoe",
        giver_email="johndoe@example.com",
        pin="AbCd1234",
        settings=settings,
    )
    msg2 = build_reminder_email(
        giver_name="janedoe",
        giver_email="janedoe@example.com",
        pin="EfGh5678",
        has_revealed=False,
        settings=settings,
    )

    zip_bytes = build_eml_zip_bytes(
        [
            ("001_p_001_invite.eml", msg1),
            ("002_p_002_reminder.eml", msg2),
        ]
    )
    with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
        names = zf.namelist()
        assert names == ["001_p_001_invite.eml", "002_p_002_reminder.eml"]
        html1 = _extract_html_body(zf.read("001_p_001_invite.eml"))
        assert "AbCd1234" in html1

    captured_requests: list[dict[str, object]] = []

    def webhook_handler(request: httpx.Request) -> httpx.Response:
        """Fake relay that rejects a wrong secret and counts the messages sent."""
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        if body.get("secret") != "valid-webhook-secret-123456":
            return httpx.Response(403, json={"ok": False, "error": "Unauthorized"})
        msgs = body.get("messages", [])
        return httpx.Response(200, json={"ok": True, "sent_count": len(msgs)})

    sent_count = await dispatch_messages_via_google_script(
        [msg1, msg2],
        webhook_url="https://script.google.com/macros/s/deployment_id/exec",
        webhook_secret="valid-webhook-secret-123456",
        transport=httpx.MockTransport(webhook_handler),
    )
    assert sent_count == 2
    assert len(captured_requests) == 1
    sent_msgs = captured_requests[0]["messages"]
    assert isinstance(sent_msgs, list)
    assert len(sent_msgs) == 2

    # Invalid secret or non-200 response fails closed
    with pytest.raises(RuntimeError, match="Google Apps Script"):
        await dispatch_messages_via_google_script(
            [msg1],
            webhook_url="https://script.google.com/macros/s/deployment_id/exec",
            webhook_secret="wrong-secret-00000000",
            transport=httpx.MockTransport(webhook_handler),
        )

    def _read_code_gs() -> str:
        """Read the Apps Script source file from the project root."""
        code_gs = PROJECT_ROOT / "Code.gs"
        assert code_gs.is_file()
        return code_gs.read_text(encoding="utf-8")

    gs_text = await asyncio.to_thread(_read_code_gs)
    assert "function processEmailQueue()" in gs_text
    assert "/api/email-consumer/claim" in gs_text
    assert "/api/email-consumer/finish" in gs_text
    assert "installEmailQueueTrigger" in gs_text
    assert "MailApp.sendEmail" in gs_text
    assert "function doPost(e)" not in gs_text


async def test_cli_send_dispatch_reminders_skips_yes_and_reminds_no_or_unanswered(
    tmp_path: Path,
) -> None:
    """Verify dispatch reminders only email participants where dispatched is not true."""
    excel_path = _write_team_excel(tmp_path / "team_disp.xlsx")
    invite_dir = tmp_path / "invites_disp"
    disp_rem_dir = tmp_path / "dispatch_reminders"

    master_key = "m" * 40
    driver = InMemoryDriver()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=2026,
    )

    await run_init_draw(
        excel_path=excel_path,
        output_dir=invite_dir,
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=driver.fresh_repository(),
    )

    web_repo = driver.fresh_repository()
    await web_repo.record_reveal("p_001", "2026-12-14T09:00:00+00:00")
    await web_repo.record_dispatch_status(
        "p_001",
        dispatched=True,
        updated_at_iso="2026-12-14T09:10:00+00:00",
    )
    await web_repo.record_reveal("p_002", "2026-12-14T10:00:00+00:00")
    await web_repo.record_dispatch_status(
        "p_002",
        dispatched=False,
        updated_at_iso="2026-12-14T10:10:00+00:00",
    )
    await web_repo.flush()

    res = await run_mail(
        kind=EmailCampaignKind.DISPATCH_REMINDERS,
        output_dir=disp_rem_dir,
        arrival_date="19th Dec",
        settings=settings,
        repository=driver.fresh_repository(),
        pbkdf2_iterations=1_000,
    )
    assert res.skipped_count == 1
    assert res.drafted_count == 3
    assert res.action == CliMailAction.DRAFT
    assert res.via == CliMailTransport.LOCAL

    eml_files = sorted(disp_rem_dir.rglob("*_dispatch_reminder.eml"))
    assert len(eml_files) == 3
    # p_002 explicitly answered No -> email acknowledges "Not Dispatched Yet (No)"
    html_p002 = _extract_html_body(eml_files[0].read_bytes())
    assert "Not Dispatched Yet (No)" in html_p002
    assert "as soon as possible" in html_p002
    assert "19th Dec" in html_p002

    active = await web_repo.fetch_manifest()
    assert active is not None
    xss_msg = prepare_dispatch_email(
        entry=active.entries[0].model_copy(
            update={"giver_name": "johndoe <img src=x onerror=alert(1)>"}
        ),
        draw_id=active.draw_id,
        initial=False,
        settings=settings,
    )
    xss_html = _extract_html_body(xss_msg.as_bytes())
    assert "<img src=x" not in xss_html
    assert "&lt;img src=x" in xss_html


async def test_prepared_email_shared_campaign_commitment_guard_and_cli_repo_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify PreparedEmail, shared fallback commitment verification, and CLI repo close()."""
    import cli as cli_module
    from backend.constants import EmailCampaignKind
    from backend.models.domain import compute_manifest_hash
    from backend.services.campaigns import build_campaign_batch
    from backend.services.excel_io import read_participants_excel
    from backend.services.mailer import PreparedEmail, prepare_invite_pin_email
    from backend.services.matcher import ZeroKnowledgeProofError, generate_verified_draw

    excel_path = _write_team_excel(tmp_path / "team_shared.xlsx")
    master_key = "m" * 40
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=2026,
    )

    prepared = prepare_invite_pin_email(
        giver_name="johndoe",
        giver_email="johndoe@example.com",
        pin="AbCdEf12",
        settings=settings,
    )
    assert isinstance(prepared, PreparedEmail)
    assert "AbCdEf12" in prepared.plain_body
    assert "AbCdEf12" in prepared.html_body

    participants = read_participants_excel(excel_path)
    bundle = generate_verified_draw(participants, settings, pbkdf2_iterations=1_000)

    # Tamper match_commitment_hash while recomputing outer manifest_hash:
    # build_campaign_batch(UNREVEALED_FALLBACK) must fail closed on commitment verification!
    tampered_entry = bundle.manifest.entries[0].model_copy(
        update={"match_commitment_hash": "f" * 64}
    )
    tampered_entries = [tampered_entry, *bundle.manifest.entries[1:]]
    tampered_manifest = bundle.manifest.model_copy(
        update={
            "entries": tampered_entries,
            "manifest_hash": compute_manifest_hash(
                draw_id=bundle.manifest.draw_id,
                environment=bundle.manifest.environment,
                created_at=bundle.manifest.created_at,
                entries=tampered_entries,
            ),
        }
    )
    with pytest.raises(ZeroKnowledgeProofError, match="Commitment hash mismatch"):
        await build_campaign_batch(
            manifest=tampered_manifest,
            kind=EmailCampaignKind.UNREVEALED_FALLBACK,
            settings=settings,
            pbkdf2_iterations=1_000,
        )

    # Verify CLI closes its owned database in finally even when fetch_manifest finds None
    driver = InMemoryDriver()
    monkeypatch.setattr(
        cli_module, "build_database", lambda app_settings: InMemoryDatabasePlugin(driver=driver)
    )

    with pytest.raises(RuntimeError, match="No active DrawManifest"):
        await run_mail(
            kind=EmailCampaignKind.REMINDERS,
            output_dir=tmp_path / "rem_empty",
            settings=settings,
            repository=None,
            pbkdf2_iterations=1_000,
        )
    assert driver.close_calls == 1
