"""Shared organizer PIN/fallback decryption and campaign builder for Web and CLI."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from backend.constants import (
    ARRIVAL_CAMPAIGN_KINDS,
    CHECK_IN_SPECS,
    DRAFT_STEMS,
    MAX_GROUPED_EMAIL_RECIPIENTS,
    PBKDF2_ITERATIONS,
    PERCENTAGE_SCALE,
    RECEIPT_KINDS,
    CheckInPurpose,
    EmailCampaignKind,
    ParticipantStatus,
)
from backend.database import ManifestRepository, RecoveryQueueRepository
from backend.models.domain import (
    CampaignDelivery,
    DrawManifest,
    EncryptedEntry,
    RecipientPayload,
    UnrevealedExportRow,
)
from backend.security.crypto import (
    build_entry_aad,
    decrypt_participant_pin,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)
from backend.services.mailer import (
    PreparedEmail,
    draft_filename,
    ensure_mail_allowed,
    load_pins_from_invite_dir,
    prepare_check_in_email,
    prepare_direct_reveal_email,
    prepare_event_thank_you_email,
    prepare_invite_pin_email,
    prepare_reminder_email,
    prepare_reveal_day_email,
    safe_filename_slug,
)
from backend.services.matcher import ZeroKnowledgeProofError
from backend.services.progress import report, track
from backend.settings import AppSettings


class MissingPinVaultError(ValueError):
    """Raised when an invite campaign is requested on a manifest without encrypted PIN blobs."""


class ReceiptCampaignGateError(RuntimeError):
    """The first receipt campaign is not yet unlocked by dispatch confirmations."""


CAMPAIGN_CHANGED_MESSAGE = "Campaign changed. Refresh before retrying."
NO_FAILED_RECIPIENTS_MESSAGE = "No failed recipients remain."


class CampaignQueueRetryError(RuntimeError):
    """Raised when a campaign retry is stale or has no confirmed failures to requeue."""


@dataclass(frozen=True, slots=True)
class QueuedCampaignResult:
    """Queue counts and campaign metadata returned after enqueueing or retrying."""

    draw_id: str
    kind: EmailCampaignKind
    queued_count: int
    skipped_count: int = 0
    arrival_date_label: str = ""


def required_receipt_dispatched_count(manifest: DrawManifest, percent: int) -> int:
    """Round the configured dispatched percentage up for every group size."""
    return (len(manifest.entries) * percent + PERCENTAGE_SCALE - 1) // PERCENTAGE_SCALE


def enforce_receipt_campaign_gate(
    manifest: DrawManifest, *, percent: int, force: bool = False
) -> int:
    """Require enough dispatches until any receipt campaign has confirmed deliveries."""
    required = required_receipt_dispatched_count(manifest, percent)
    delivered = any(
        kind in manifest.deliveries and manifest.deliveries[kind].sent for kind in RECEIPT_KINDS
    ) or any(entry.receipt_request is not None for entry in manifest.entries)
    if force or delivered:
        return required
    dispatched = sum(entry.dispatched is True for entry in manifest.entries)
    if dispatched < required:
        raise ReceiptCampaignGateError(
            f"Receipt campaign needs {required} dispatched gifts ({percent}%); "
            f"{dispatched} confirmed."
        )
    return required


@dataclass(frozen=True)
class CampaignTargetSelection:
    """Eligible campaign IDs derived without decrypting PINs, addresses, or pairings."""

    giver_ids: tuple[str, ...]
    skipped_count: int = 0


def is_campaign_target_eligible(
    entry: EncryptedEntry,
    *,
    kind: EmailCampaignKind,
    include_revealed: bool = False,
) -> bool:
    """Return fresh campaign eligibility without decrypting participant data.

    Dispatch and receipt campaigns skip only confirmed Yes values, so No and Unanswered
    participants remain eligible. Unsupported campaign kinds raise ``ValueError``.
    """
    if kind == EmailCampaignKind.INVITES:
        if entry.pin_encrypted_blob is None:
            raise MissingPinVaultError("Manifest does not contain encrypted PIN vault blobs.")
        return True
    if kind == EmailCampaignKind.REMINDERS:
        return entry.status == ParticipantStatus.PENDING or (
            include_revealed and entry.status == ParticipantStatus.REVEALED
        )
    if kind in (EmailCampaignKind.DISPATCH_REQUEST, EmailCampaignKind.DISPATCH_REMINDERS):
        return entry.dispatched is not True
    if kind in (EmailCampaignKind.RECEIPT_REQUEST, EmailCampaignKind.RECEIPT_REMINDERS):
        return entry.received is not True
    if kind == EmailCampaignKind.UNREVEALED_FALLBACK:
        return entry.status == ParticipantStatus.PENDING
    if kind in {EmailCampaignKind.REVEAL_DAY, EmailCampaignKind.EVENT_THANK_YOU}:
        return True
    raise ValueError(f"Unsupported email campaign kind: '{kind}'.")


def select_campaign_targets(
    manifest: DrawManifest,
    *,
    kind: EmailCampaignKind,
    include_revealed: bool = False,
    candidate_giver_ids: set[str] | None = None,
    ordered_giver_ids: Sequence[str] | None = None,
) -> CampaignTargetSelection:
    """Select eligible giver IDs from public status/vault presence only."""
    entry_by_id = {entry.giver_id: entry for entry in manifest.entries}
    if candidate_giver_ids is not None and not candidate_giver_ids.issubset(entry_by_id):
        raise ValueError("Campaign candidates must belong to the active draw.")
    if ordered_giver_ids is not None:
        requested = list(dict.fromkeys(ordered_giver_ids))
        if any(giver_id not in entry_by_id for giver_id in requested):
            raise ValueError("Campaign target must belong to the active draw.")
    else:
        requested = list(entry_by_id)

    selected: list[str] = []
    skipped = 0
    for giver_id in requested:
        if candidate_giver_ids is not None and giver_id not in candidate_giver_ids:
            continue
        entry = entry_by_id[giver_id]
        if is_campaign_target_eligible(entry, kind=kind, include_revealed=include_revealed):
            selected.append(giver_id)
        else:
            skipped += 1
    return CampaignTargetSelection(tuple(selected), skipped)


def event_thank_you_chunks(manifest: DrawManifest) -> tuple[tuple[EncryptedEntry, ...], ...]:
    """Split a manifest into stable bounded recipient chunks."""
    return tuple(
        tuple(manifest.entries[offset : offset + MAX_GROUPED_EMAIL_RECIPIENTS])
        for offset in range(0, len(manifest.entries), MAX_GROUPED_EMAIL_RECIPIENTS)
    )


def campaign_queue_targets(
    manifest: DrawManifest,
    kind: EmailCampaignKind,
    selected_giver_ids: Sequence[str],
) -> tuple[str, ...]:
    """Return durable queue identities, chunk-anchored for grouped event thank-you mail."""
    selected = set(selected_giver_ids)
    if kind == EmailCampaignKind.EVENT_THANK_YOU:
        return tuple(
            chunk[0].giver_id
            for chunk in event_thank_you_chunks(manifest)
            if chunk[0].giver_id in selected
        )
    return tuple(selected_giver_ids)


async def enqueue_campaign_for_manifest(
    *,
    manifest: DrawManifest,
    queue: RecoveryQueueRepository,
    kind: EmailCampaignKind,
    settings: AppSettings,
    arrival_date: str | None = None,
    include_revealed: bool = False,
    force_early: bool = False,
    candidate_giver_ids: set[str] | None = None,
    ordered_giver_ids: Sequence[str] | None = None,
) -> QueuedCampaignResult:
    """Validate and enqueue eligible recipients, returning queue and skip counts."""
    ensure_mail_allowed(settings)
    if kind in RECEIPT_KINDS:
        enforce_receipt_campaign_gate(
            manifest,
            percent=settings.receipt_min_dispatched_percent,
            force=force_early,
        )
    selection = select_campaign_targets(
        manifest,
        kind=kind,
        include_revealed=include_revealed,
        candidate_giver_ids=candidate_giver_ids,
        ordered_giver_ids=ordered_giver_ids,
    )
    queue_targets = campaign_queue_targets(manifest, kind, selection.giver_ids)
    arrival_label = (
        settings.for_draw(manifest).target_arrival(arrival_date)
        if kind in ARRIVAL_CAMPAIGN_KINDS
        else ""
    )
    queued_count = await queue.enqueue_campaign(
        manifest,
        giver_ids=queue_targets,
        kind=kind,
        arrival_date_label=arrival_label,
        include_revealed=include_revealed,
    )
    return QueuedCampaignResult(
        draw_id=manifest.draw_id,
        kind=kind,
        queued_count=queued_count,
        skipped_count=selection.skipped_count,
        arrival_date_label=arrival_label,
    )


async def retry_queued_campaign(
    *,
    manifest: DrawManifest,
    queue: RecoveryQueueRepository,
    kind: EmailCampaignKind,
    settings: AppSettings,
    retry_at: str | datetime | None = None,
    expected_draw_id: str | None = None,
    force_early: bool = False,
) -> QueuedCampaignResult:
    """Requeue confirmed failures, raising for stale campaign state or an empty retry."""
    ensure_mail_allowed(settings)
    if kind in RECEIPT_KINDS:
        enforce_receipt_campaign_gate(
            manifest,
            percent=settings.receipt_min_dispatched_percent,
            force=force_early,
        )
    if expected_draw_id is not None and expected_draw_id != manifest.draw_id:
        raise CampaignQueueRetryError(CAMPAIGN_CHANGED_MESSAGE)

    latest = await queue.campaign_retry_at(manifest, kind)
    if retry_at is not None:
        try:
            retry_token = (
                datetime.fromisoformat(retry_at.replace("Z", "+00:00"))
                if isinstance(retry_at, str)
                else retry_at
            )
        except ValueError as exc:
            raise CampaignQueueRetryError(CAMPAIGN_CHANGED_MESSAGE) from exc
        if latest != retry_token:
            raise CampaignQueueRetryError(CAMPAIGN_CHANGED_MESSAGE)
        failed_targets = await queue.failed_campaign_targets(manifest, kind)
        if not failed_targets:
            raise CampaignQueueRetryError(NO_FAILED_RECIPIENTS_MESSAGE)
    else:
        failed_targets = await queue.failed_campaign_targets(manifest, kind)
        if not failed_targets or latest is None:
            raise CampaignQueueRetryError(NO_FAILED_RECIPIENTS_MESSAGE)
        retry_token = latest

    queued_count = await queue.retry_campaign(
        manifest,
        kind=kind,
        giver_ids=failed_targets,
        retry_at=retry_token,
    )
    return QueuedCampaignResult(
        draw_id=manifest.draw_id,
        kind=kind,
        queued_count=queued_count,
    )


@dataclass(frozen=True)
class CampaignBatch:
    """Prepared organizer email campaign ready for .eml files, .zip, Outlook, or Webhook."""

    kind: EmailCampaignKind
    zip_filename: str
    named_emails: list[tuple[str, PreparedEmail]]
    giver_ids: tuple[str, ...]
    skipped_count: int = 0
    arrival_date_label: str = ""
    include_revealed: bool = False
    previous: CampaignDelivery | None = None

    async def record_delivery(
        self,
        repository: ManifestRepository,
        draw_id: str,
        sent_count: int,
        failed: frozenset[int] = frozenset(),
    ) -> None:
        """Map provider positions to participants even with a shared test inbox."""
        if (
            type(sent_count) is not int
            or len(self.giver_ids) != len(self.named_emails)
            or sent_count + len(failed) != len(self.giver_ids)
            or not failed.issubset(range(len(self.giver_ids)))
        ):
            raise RuntimeError(
                f"Incomplete delivery count: sent={sent_count!r}, failed={len(failed)}, "
                f"recipients={len(self.giver_ids)}, emails={len(self.named_emails)}. "
                "Check sent mail before retrying."
            )
        if not self.giver_ids and self.previous is None:
            return
        delivery = CampaignDelivery(
            recorded_at=datetime.now(UTC).isoformat(),
            sent=tuple(giver for index, giver in enumerate(self.giver_ids) if index not in failed),
            failed=tuple(self.giver_ids[index] for index in sorted(failed)),
            arrival_date_label=self.arrival_date_label,
        )
        report("Saving delivery results")
        await repository.record_campaign(draw_id, self.kind, delivery, previous=self.previous)


def validate_unrevealed_rows_for_manifest(
    imported_rows: Sequence[UnrevealedExportRow],
    manifest: DrawManifest,
) -> list[str]:
    """Validate exported unrevealed rows against the active DrawManifest and return giver_ids."""
    known_ids = {entry.giver_id for entry in manifest.entries}
    ordered_ids: list[str] = []
    for row in imported_rows:
        if row.draw_id != manifest.draw_id:
            msg = (
                f"Unrevealed file draw_id '{row.draw_id}' does not match active "
                f"DrawManifest '{manifest.draw_id}'."
            )
            raise RuntimeError(msg)
        if row.giver_id not in known_ids:
            msg = f"Unknown giver_id '{row.giver_id}' in unrevealed Excel."
            raise RuntimeError(msg)
        ordered_ids.append(row.giver_id)
    return list(dict.fromkeys(ordered_ids))


def decrypt_verified_fallback_payload_sync(
    manifest: DrawManifest,
    entry: EncryptedEntry,
    *,
    master_key: str,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> RecipientPayload:
    """Decrypt an entry's fallback lock and verify its SHA-256 commitment hash."""
    aad = build_entry_aad(manifest.draw_id, entry.giver_id)
    payload = decrypt_recipient_payload(
        entry.fallback_encrypted_blob,
        master_key,
        iterations=pbkdf2_iterations,
        associated_data=aad,
    )
    if not verify_match_commitment_hash(
        expected_hash=entry.match_commitment_hash,
        draw_id=manifest.draw_id,
        giver_id=entry.giver_id,
        payload=payload,
        salt_hex=entry.commitment_salt_hex,
    ):
        msg = f"Commitment hash mismatch for giver '{entry.giver_id}'."
        raise ZeroKnowledgeProofError(msg)
    return payload


def _decrypt_pairings_sync(
    manifest: DrawManifest,
    *,
    master_key: str,
    pbkdf2_iterations: int,
) -> dict[str, str]:
    """Blocking version of the pairings decrypt, meant to run on a worker thread."""
    resolved: dict[str, str] = {}
    for entry in manifest.entries:
        payload = decrypt_verified_fallback_payload_sync(
            manifest,
            entry,
            master_key=master_key,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        resolved[entry.giver_id] = payload.name
    return resolved


async def decrypt_pairings_map(
    manifest: DrawManifest,
    *,
    master_key: str,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> dict[str, str]:
    """Decrypt and commitment-verify Santa -> Recipient display names off the event loop."""
    return await asyncio.to_thread(
        _decrypt_pairings_sync,
        manifest,
        master_key=master_key,
        pbkdf2_iterations=pbkdf2_iterations,
    )


def _resolve_pins_sync(
    manifest: DrawManifest,
    *,
    master_key: str,
    invites_dir: Path | None,
    pbkdf2_iterations: int,
    entries: Sequence[EncryptedEntry],
) -> dict[str, str]:
    """Blocking version of the PIN lookup, meant to run on a worker thread."""
    pins_by_giver_id = (
        load_pins_from_invite_dir(invites_dir)
        if any(entry.pin_encrypted_blob is None for entry in entries)
        else {}
    )
    for entry in track("Preparing PINs", entries):
        if entry.pin_encrypted_blob is not None:
            pins_by_giver_id[entry.giver_id] = decrypt_participant_pin(
                entry.pin_encrypted_blob,
                master_key,
                draw_id=manifest.draw_id,
                giver_id=entry.giver_id,
                iterations=pbkdf2_iterations,
            )
    return pins_by_giver_id


async def resolve_manifest_pins(
    manifest: DrawManifest,
    *,
    master_key: str,
    invites_dir: Path | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    entries: Sequence[EncryptedEntry] | None = None,
) -> dict[str, str]:
    """Resolve participant PINs from optional local invite .emls and encrypted PIN vault blobs."""
    target_entries = entries if entries is not None else manifest.entries
    return await asyncio.to_thread(
        _resolve_pins_sync,
        manifest,
        master_key=master_key,
        invites_dir=invites_dir,
        pbkdf2_iterations=pbkdf2_iterations,
        entries=target_entries,
    )


def _decrypt_fallback_entries_sync(
    manifest: DrawManifest,
    entries: Sequence[EncryptedEntry],
    *,
    master_key: str,
    pbkdf2_iterations: int,
) -> list[tuple[EncryptedEntry, RecipientPayload]]:
    """Decrypt and verify each entry's fallback payload on a worker thread."""
    return [
        (
            entry,
            decrypt_verified_fallback_payload_sync(
                manifest,
                entry,
                master_key=master_key,
                pbkdf2_iterations=pbkdf2_iterations,
            ),
        )
        for entry in track("Preparing direct reveals", entries)
    ]


def check_in_purpose_for_campaign(kind: EmailCampaignKind) -> CheckInPurpose | None:
    """Return the check-in owner for an organizer campaign kind."""
    for purpose, spec in CHECK_IN_SPECS.items():
        if kind in {spec.request_campaign_kind, spec.reminder_campaign_kind}:
            return purpose
    return None


def _prepare_check_in_batch(
    manifest: DrawManifest,
    kind: EmailCampaignKind,
    settings: AppSettings,
    arrival: str,
    purpose: CheckInPurpose,
) -> CampaignBatch:
    """Render a bounded draw's signed check-in messages on a worker thread."""
    spec = CHECK_IN_SPECS[purpose]
    initial = kind == spec.request_campaign_kind
    named_emails: list[tuple[str, PreparedEmail]] = []
    targets: list[str] = []
    total = sum(
        initial or cast(bool | None, getattr(entry, spec.status_attr)) is not True
        for entry in manifest.entries
    )
    for entry in manifest.entries:
        current_answer = cast(bool | None, getattr(entry, spec.status_attr))
        if not initial and current_answer is True:
            continue
        filename = draft_filename(len(named_emails) + 1, entry.giver_id, kind)
        email = prepare_check_in_email(
            entry=entry,
            draw_id=manifest.draw_id,
            initial=initial,
            settings=settings,
            arrival_date_label=arrival,
            purpose=purpose,
        )
        named_emails.append((filename, email))
        targets.append(entry.giver_id)
        report(f"Preparing {purpose.value} emails", len(targets), total)
    return CampaignBatch(
        kind=kind,
        zip_filename=f"{DRAFT_STEMS[kind]}s_{safe_filename_slug(manifest.draw_id)}.zip",
        named_emails=named_emails,
        skipped_count=len(manifest.entries) - len(named_emails),
        giver_ids=tuple(targets),
        arrival_date_label=arrival,
    )


async def build_campaign_batch(
    *,
    manifest: DrawManifest,
    kind: EmailCampaignKind,
    settings: AppSettings,
    arrival_date_label: str | None = None,
    include_revealed: bool = False,
    pins_override: Mapping[str, str] | None = None,
    invites_dir: Path | None = None,
    candidate_giver_ids: set[str] | None = None,
    ordered_giver_ids: Sequence[str] | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> CampaignBatch:
    """Build a complete, commitment-verified campaign batch for Web (.zip/Webhook) or CLI."""
    report("Preparing emails")
    settings = settings.for_draw(manifest)
    selection = select_campaign_targets(
        manifest,
        kind=kind,
        include_revealed=include_revealed,
        candidate_giver_ids=candidate_giver_ids,
        ordered_giver_ids=ordered_giver_ids,
    )
    entry_by_id = {entry.giver_id: entry for entry in manifest.entries}
    selected_manifest = manifest.model_copy(
        update={"entries": [entry_by_id[giver_id] for giver_id in selection.giver_ids]}
    )
    check_in_purpose = check_in_purpose_for_campaign(kind)
    if check_in_purpose is not None:
        batch = await asyncio.to_thread(
            _prepare_check_in_batch,
            selected_manifest,
            kind,
            settings,
            settings.target_arrival(arrival_date_label),
            check_in_purpose,
        )
        return replace(batch, skipped_count=selection.skipped_count)

    master_key = settings.master_encryption_key.get_secret_value()
    draw_slug = safe_filename_slug(manifest.draw_id)

    if kind == EmailCampaignKind.REVEAL_DAY:
        named_announcements = [
            (
                draft_filename(index, entry.giver_id, kind),
                prepare_reveal_day_email(giver_email=entry.giver_email, settings=settings),
            )
            for index, entry in enumerate(selected_manifest.entries, start=1)
        ]
        return CampaignBatch(
            kind=kind,
            zip_filename=f"{kind.value}_{draw_slug}.zip",
            named_emails=named_announcements,
            giver_ids=selection.giver_ids,
            skipped_count=selection.skipped_count,
        )

    if kind == EmailCampaignKind.EVENT_THANK_YOU:
        requested = set(selection.giver_ids)
        chunks = [
            chunk for chunk in event_thank_you_chunks(manifest) if chunk[0].giver_id in requested
        ]
        named_thanks = [
            (
                draft_filename(index, chunk[0].giver_id, kind),
                prepare_event_thank_you_email(
                    participant_emails=tuple(entry.giver_email for entry in chunk),
                    settings=settings,
                ),
            )
            for index, chunk in enumerate(chunks, start=1)
        ]
        return CampaignBatch(
            kind=kind,
            zip_filename=f"{kind.value}_{draw_slug}.zip",
            named_emails=named_thanks,
            giver_ids=tuple(chunk[0].giver_id for chunk in chunks),
            skipped_count=selection.skipped_count,
        )

    if kind == EmailCampaignKind.INVITES:
        pins_by_giver_id = (
            dict(pins_override)
            if pins_override is not None
            else await resolve_manifest_pins(
                selected_manifest,
                master_key=master_key,
                invites_dir=invites_dir,
                pbkdf2_iterations=pbkdf2_iterations,
            )
        )
        named_invites: list[tuple[str, PreparedEmail]] = []
        for idx, entry in enumerate(track("Preparing invites", selected_manifest.entries), start=1):
            pin = pins_by_giver_id.get(entry.giver_id)
            if not pin:
                msg = "Manifest does not contain encrypted PIN vault blobs."
                raise MissingPinVaultError(msg)
            named_invites.append(
                (
                    draft_filename(idx, entry.giver_id, kind),
                    prepare_invite_pin_email(
                        giver_name=entry.giver_name,
                        giver_email=entry.giver_email,
                        pin=pin,
                        settings=settings,
                    ),
                )
            )
        return CampaignBatch(
            kind=kind,
            zip_filename=f"{kind.value}_{draw_slug}.zip",
            named_emails=named_invites,
            giver_ids=selection.giver_ids,
        )

    if kind == EmailCampaignKind.REMINDERS:
        to_remind = list(selected_manifest.entries)
        pins_by_giver_id = (
            dict(pins_override)
            if pins_override is not None
            else await resolve_manifest_pins(
                manifest,
                master_key=master_key,
                invites_dir=invites_dir,
                pbkdf2_iterations=pbkdf2_iterations,
                entries=to_remind,
            )
        )
        named_reminders = [
            (
                draft_filename(idx, entry.giver_id, kind),
                prepare_reminder_email(
                    giver_name=entry.giver_name,
                    giver_email=entry.giver_email,
                    pin=pins_by_giver_id.get(entry.giver_id),
                    has_revealed=entry.status == ParticipantStatus.REVEALED,
                    settings=settings,
                    arrival_date_label=arrival_date_label,
                ),
            )
            for idx, entry in enumerate(track("Preparing reminders", to_remind), start=1)
        ]
        return CampaignBatch(
            kind=kind,
            zip_filename=f"{kind.value}_{draw_slug}.zip",
            named_emails=named_reminders,
            giver_ids=tuple(entry.giver_id for entry in to_remind),
            include_revealed=include_revealed,
            arrival_date_label=settings.target_arrival(arrival_date_label),
            skipped_count=selection.skipped_count,
        )

    if kind == EmailCampaignKind.UNREVEALED_FALLBACK:
        pending_entries = list(selected_manifest.entries)
        decrypted_pairs = await asyncio.to_thread(
            _decrypt_fallback_entries_sync,
            manifest,
            pending_entries,
            master_key=master_key,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        named_fallbacks = [
            (
                draft_filename(idx, entry.giver_id, kind),
                prepare_direct_reveal_email(
                    giver_name=entry.giver_name,
                    giver_email=entry.giver_email,
                    recipient=recipient,
                    settings=settings,
                ),
            )
            for idx, (entry, recipient) in enumerate(decrypted_pairs, start=1)
        ]
        return CampaignBatch(
            kind=kind,
            zip_filename=f"{kind.value}_{draw_slug}.zip",
            named_emails=named_fallbacks,
            giver_ids=tuple(entry.giver_id for entry, _ in decrypted_pairs),
            skipped_count=selection.skipped_count,
        )

    msg = f"Unsupported email campaign kind: '{kind}'."
    raise ValueError(msg)


async def build_retry_batch(
    manifest: DrawManifest,
    kind: EmailCampaignKind,
    settings: AppSettings,
    *,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> CampaignBatch | None:
    """Regenerate fresh messages for failed recipients who are still eligible."""
    previous = manifest.deliveries.get(kind)
    if previous is None or not previous.failed:
        return None
    targets = set(previous.failed)
    purpose = check_in_purpose_for_campaign(kind)
    entries = (
        list(manifest.entries)
        if kind == EmailCampaignKind.EVENT_THANK_YOU
        else [
            entry
            for entry in manifest.entries
            if entry.giver_id in targets
            and not (
                purpose is not None
                and cast(bool | None, getattr(entry, CHECK_IN_SPECS[purpose].status_attr)) is True
            )
        ]
    )
    include_revealed = any(entry.status == ParticipantStatus.REVEALED for entry in entries)
    batch = await build_campaign_batch(
        manifest=manifest.model_copy(update={"entries": entries}),
        kind=kind,
        settings=settings,
        arrival_date_label=previous.arrival_date_label or None,
        include_revealed=include_revealed,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    return replace(batch, previous=previous)
