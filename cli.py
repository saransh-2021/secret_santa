"""Organizer CLI for draw initialization, targeted unrevealed fallback drafts, and MFA setup."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pyotp

from app.constants import PBKDF2_ITERATIONS, TOTP_ISSUER_NAME, OutlookMode, ParticipantStatus
from app.models.domain import EncryptedEntry, RecipientPayload
from app.repositories.base import BaseManifestRepository
from app.repositories.factory import build_manifest_repository
from app.security.crypto import (
    build_entry_aad,
    decrypt_participant_pin,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)
from app.services.excel_io import (
    generate_sample_template_bytes,
    read_participants_excel,
    read_unrevealed_excel,
)
from app.services.mailer import (
    OutlookAppFactory,
    dispatch_messages_via_outlook,
    draft_direct_reveal_eml_files,
    draft_dispatch_reminder_eml_files,
    draft_invite_eml_files,
    draft_reminder_eml_files,
    load_pins_from_invite_dir,
)
from app.services.matcher import ZeroKnowledgeProofError, generate_verified_draw
from app.settings import AppSettings, get_settings


@dataclass(frozen=True)
class InitDrawResult:
    """Non-sensitive summary of an init-draw execution."""

    draw_id: str
    manifest_hash: str
    participant_count: int
    drafted_count: int
    outlook_count: int = 0


@dataclass(frozen=True)
class SendRemindersResult:
    """Non-sensitive summary of an individualistic send-reminders execution."""

    draw_id: str
    drafted_count: int
    skipped_revealed_count: int
    outlook_count: int = 0


@dataclass(frozen=True)
class SendDispatchRemindersResult:
    """Non-sensitive summary of an urgent send-dispatch-reminders execution."""

    draw_id: str
    drafted_count: int
    skipped_dispatched_count: int
    outlook_count: int = 0


@dataclass(frozen=True)
class SendUnrevealedResult:
    """Non-sensitive summary of a targeted send-unrevealed execution."""

    draw_id: str
    drafted_count: int
    skipped_already_revealed: int
    outlook_count: int = 0


def _resolve_outlook_mode(
    explicit_mode: OutlookMode | None,
    settings: AppSettings,
    *,
    draft_only: bool,
) -> OutlookMode:
    if draft_only:
        return OutlookMode.NONE
    return explicit_mode if explicit_mode is not None else settings.outlook_mode


async def run_init_draw(
    *,
    excel_path: Path,
    output_dir: Path,
    settings: AppSettings,
    sheet_name: str | None = None,
    force_reinitialize: bool = False,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    repository: BaseManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
) -> InitDrawResult:
    """Read Excel, run single-loop matcher + ZK self-test, save manifest, and draft/send mails."""
    participants = read_participants_excel(excel_path, sheet_name=sheet_name)
    bundle = generate_verified_draw(
        participants,
        settings,
        pbkdf2_iterations=pbkdf2_iterations,
    )

    repo = repository or build_manifest_repository(settings)
    await repo.initialize_manifest(bundle.manifest, force_reinitialize=force_reinitialize)

    drafted = await draft_invite_eml_files(
        entries=bundle.manifest.entries,
        pins_by_giver_id=bundle.pins_by_giver_id,
        output_dir=output_dir,
        settings=settings,
    )
    email_objects = [msg for _, msg in drafted]

    effective_outlook = _resolve_outlook_mode(outlook_mode, settings, draft_only=draft_only)
    outlook_count = 0
    if effective_outlook != OutlookMode.NONE and email_objects:
        outlook_count = await dispatch_messages_via_outlook(
            email_objects,
            mode=effective_outlook,
            app_factory=outlook_app_factory,
        )

    print(
        f"Initialized draw '{bundle.manifest.draw_id}' ({settings.app_env.value}) "
        f"for {len(participants)} participants | ZK Proof: PASSED | "
        f"Drafted {len(drafted)} .eml files in '{output_dir}' | "
        f"Outlook ({effective_outlook.value}): {outlook_count}."
    )
    return InitDrawResult(
        draw_id=bundle.manifest.draw_id,
        manifest_hash=bundle.manifest.manifest_hash,
        participant_count=len(participants),
        drafted_count=len(drafted),
        outlook_count=outlook_count,
    )


async def run_send_unrevealed(
    *,
    unrevealed_excel_path: Path,
    output_dir: Path,
    settings: AppSettings,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    repository: BaseManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
) -> SendUnrevealedResult:
    """Decrypt still-PENDING rows from unrevealed .xlsx and draft/send direct-reveal mails."""
    imported_rows = read_unrevealed_excel(unrevealed_excel_path)
    repo = repository or build_manifest_repository(settings)
    manifest = await repo.fetch_manifest()
    if manifest is None:
        msg = "No active DrawManifest found in repository."
        raise RuntimeError(msg)

    for row in imported_rows:
        if row.draw_id != manifest.draw_id:
            msg = (
                f"Unrevealed file draw_id '{row.draw_id}' does not match active "
                f"DrawManifest '{manifest.draw_id}'."
            )
            raise RuntimeError(msg)

    entry_by_id = {entry.giver_id: entry for entry in manifest.entries}
    master_key = settings.master_encryption_key.get_secret_value()

    to_draft: list[tuple[EncryptedEntry, RecipientPayload]] = []
    skipped_revealed = 0

    for row in imported_rows:
        entry = entry_by_id.get(row.giver_id)
        if entry is None:
            msg = f"Unknown giver_id '{row.giver_id}' in unrevealed Excel."
            raise RuntimeError(msg)
        if entry.status != ParticipantStatus.PENDING:
            skipped_revealed += 1
            continue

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

        to_draft.append((entry, payload))

    drafted = await draft_direct_reveal_eml_files(
        items=to_draft,
        output_dir=output_dir,
        settings=settings,
    )
    email_objects = [msg for _, msg in drafted]

    effective_outlook = _resolve_outlook_mode(outlook_mode, settings, draft_only=draft_only)
    outlook_count = 0
    if effective_outlook != OutlookMode.NONE and email_objects:
        outlook_count = await dispatch_messages_via_outlook(
            email_objects,
            mode=effective_outlook,
            app_factory=outlook_app_factory,
        )

    if to_draft:
        await repo.mark_fallback_sent(
            giver_ids=[entry.giver_id for entry, _ in to_draft],
            sent_at_iso=datetime.now(UTC).isoformat(),
        )

    print(
        f"Processed unrevealed fallback for draw '{manifest.draw_id}': "
        f"drafted={len(drafted)}, outlook_{effective_outlook.value}={outlook_count}, "
        f"skipped_already_revealed={skipped_revealed}."
    )
    return SendUnrevealedResult(
        draw_id=manifest.draw_id,
        drafted_count=len(drafted),
        skipped_already_revealed=skipped_revealed,
        outlook_count=outlook_count,
    )


async def run_send_reminders(
    *,
    output_dir: Path,
    settings: AppSettings,
    unrevealed_excel_path: Path | None = None,
    invites_dir: Path | None = Path("drafts/invites"),
    include_revealed: bool = False,
    arrival_date_label: str | None = None,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    repository: BaseManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
) -> SendRemindersResult:
    """Draft/send individualistic reminder emails without decrypting matches or altering status."""
    repo = repository or build_manifest_repository(settings)
    manifest = await repo.fetch_manifest()
    if manifest is None:
        msg = "No active DrawManifest found in repository."
        raise RuntimeError(msg)

    active_settings = (
        settings.model_copy(update={"dispatch_date_label": arrival_date_label.strip()})
        if arrival_date_label and arrival_date_label.strip()
        else settings
    )

    candidate_ids: set[str] | None = None
    if unrevealed_excel_path is not None:
        imported_rows = read_unrevealed_excel(unrevealed_excel_path)
        for row in imported_rows:
            if row.draw_id != manifest.draw_id:
                msg = (
                    f"Unrevealed file draw_id '{row.draw_id}' does not match active "
                    f"DrawManifest '{manifest.draw_id}'."
                )
                raise RuntimeError(msg)
        candidate_ids = {row.giver_id for row in imported_rows}

    to_remind: list[EncryptedEntry] = []
    skipped_revealed = 0
    for entry in manifest.entries:
        if candidate_ids is not None and entry.giver_id not in candidate_ids:
            continue
        if not include_revealed and entry.status == ParticipantStatus.REVEALED:
            skipped_revealed += 1
            continue
        to_remind.append(entry)

    pins_by_giver_id = load_pins_from_invite_dir(invites_dir)
    drafted = await draft_reminder_eml_files(
        entries=to_remind,
        pins_by_giver_id=pins_by_giver_id,
        output_dir=output_dir,
        settings=active_settings,
    )
    email_objects = [msg for _, msg in drafted]

    effective_outlook = _resolve_outlook_mode(outlook_mode, active_settings, draft_only=draft_only)
    outlook_count = 0
    if effective_outlook != OutlookMode.NONE and email_objects:
        outlook_count = await dispatch_messages_via_outlook(
            email_objects,
            mode=effective_outlook,
            app_factory=outlook_app_factory,
        )

    print(
        f"Processed individualistic reminders for draw '{manifest.draw_id}': "
        f"drafted={len(drafted)}, outlook_{effective_outlook.value}={outlook_count}, "
        f"skipped_already_revealed={skipped_revealed}."
    )
    return SendRemindersResult(
        draw_id=manifest.draw_id,
        drafted_count=len(drafted),
        skipped_revealed_count=skipped_revealed,
        outlook_count=outlook_count,
    )


async def run_send_dispatch_reminders(
    *,
    output_dir: Path,
    settings: AppSettings,
    invites_dir: Path | None = Path("drafts/invites"),
    arrival_date_label: str | None = None,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    repository: BaseManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> SendDispatchRemindersResult:
    """Draft/send urgent gift-dispatch reminders to participants who have not dispatched yet."""
    repo = repository or build_manifest_repository(settings)
    manifest = await repo.fetch_manifest()
    if manifest is None:
        msg = "No active DrawManifest found in repository."
        raise RuntimeError(msg)

    active_settings = (
        settings.model_copy(update={"dispatch_date_label": arrival_date_label.strip()})
        if arrival_date_label and arrival_date_label.strip()
        else settings
    )

    to_remind: list[EncryptedEntry] = []
    skipped_dispatched = 0
    for entry in manifest.entries:
        if entry.dispatched is True:
            skipped_dispatched += 1
            continue
        to_remind.append(entry)

    pins_by_giver_id = load_pins_from_invite_dir(invites_dir)
    master_key = settings.master_encryption_key.get_secret_value()
    for entry in to_remind:
        if entry.giver_id not in pins_by_giver_id and entry.pin_encrypted_blob is not None:
            pins_by_giver_id[entry.giver_id] = await asyncio.to_thread(
                decrypt_participant_pin,
                entry.pin_encrypted_blob,
                master_key,
                draw_id=manifest.draw_id,
                giver_id=entry.giver_id,
                iterations=pbkdf2_iterations,
            )

    drafted = await draft_dispatch_reminder_eml_files(
        entries=to_remind,
        pins_by_giver_id=pins_by_giver_id,
        output_dir=output_dir,
        settings=active_settings,
    )
    email_objects = [msg for _, msg in drafted]

    effective_outlook = _resolve_outlook_mode(outlook_mode, active_settings, draft_only=draft_only)
    outlook_count = 0
    if effective_outlook != OutlookMode.NONE and email_objects:
        outlook_count = await dispatch_messages_via_outlook(
            email_objects,
            mode=effective_outlook,
            app_factory=outlook_app_factory,
        )

    print(
        f"Processed urgent dispatch reminders for draw '{manifest.draw_id}': "
        f"drafted={len(drafted)}, outlook_{effective_outlook.value}={outlook_count}, "
        f"skipped_already_dispatched={skipped_dispatched}."
    )
    return SendDispatchRemindersResult(
        draw_id=manifest.draw_id,
        drafted_count=len(drafted),
        skipped_dispatched_count=skipped_dispatched,
        outlook_count=outlook_count,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Zero-Knowledge Secret Santa Organizer CLI (local .eml drafting by default)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_cmd = sub.add_parser("init-draw", help="Generate single-loop draw and draft invite .emls")
    init_cmd.add_argument("--excel", type=Path, required=True, help="Path to team .xlsx file")
    init_cmd.add_argument("--sheet", type=str, default=None, help="Optional worksheet name")
    init_cmd.add_argument(
        "--output-dir",
        type=Path,
        default=Path("drafts/invites"),
        help="Directory for generated .eml drafts",
    )
    init_cmd.add_argument(
        "--force-reinitialize",
        action="store_true",
        help="Explicitly replace an existing active DrawManifest",
    )
    init_outlook = init_cmd.add_mutually_exclusive_group()
    init_outlook.add_argument(
        "--outlook-drafts",
        action="store_true",
        help="Also populate ready-to-send items inside Desktop Outlook Drafts folder",
    )
    init_outlook.add_argument(
        "--outlook-send",
        action="store_true",
        help="Automatically send all invite emails via signed-in Desktop Outlook (MFA friendly)",
    )
    init_cmd.add_argument(
        "--draft-only",
        action="store_true",
        help="Write .eml files only without invoking Desktop Outlook",
    )

    reminder_cmd = sub.add_parser(
        "send-reminders",
        help="Draft/send individualistic reminder emails (re-includes PIN & keeps PENDING status)",
    )
    reminder_cmd.add_argument(
        "--unrevealed-file",
        type=Path,
        default=None,
        help="Optional downloaded unrevealed .xlsx file (if omitted, queries Gist directly)",
    )
    reminder_cmd.add_argument(
        "--invites-dir",
        type=Path,
        default=Path("drafts/invites"),
        help="Directory containing initial invite .emls to re-attach each user's Private PIN",
    )
    reminder_cmd.add_argument(
        "--output-dir",
        type=Path,
        default=Path("drafts/reminders"),
        help="Directory for generated reminder .eml drafts",
    )
    reminder_cmd.add_argument(
        "--arrival-date",
        type=str,
        default=None,
        help="Optional arrival deadline label override (e.g. '20th Dec')",
    )
    reminder_cmd.add_argument(
        "--include-revealed",
        action="store_true",
        help="Also send a personalized ordering reminder to participants who already revealed",
    )
    rem_outlook = reminder_cmd.add_mutually_exclusive_group()
    rem_outlook.add_argument(
        "--outlook-drafts",
        action="store_true",
        help="Also populate reminder items inside Desktop Outlook Drafts folder",
    )
    rem_outlook.add_argument(
        "--outlook-send",
        action="store_true",
        help="Automatically send reminder emails via signed-in Desktop Outlook",
    )
    reminder_cmd.add_argument(
        "--draft-only",
        action="store_true",
        help="Write .eml files only without invoking Desktop Outlook",
    )

    disp_rem_cmd = sub.add_parser(
        "send-dispatch-reminders",
        help="Draft/send urgent reminders ONLY to participants who have not dispatched their gift",
    )
    disp_rem_cmd.add_argument(
        "--invites-dir",
        type=Path,
        default=Path("drafts/invites"),
        help="Optional local invite .eml directory (falls back to encrypted PIN vault)",
    )
    disp_rem_cmd.add_argument(
        "--output-dir",
        type=Path,
        default=Path("drafts/dispatch_reminders"),
        help="Directory for generated dispatch reminder .eml drafts",
    )
    disp_rem_cmd.add_argument(
        "--arrival-date",
        type=str,
        default=None,
        help="Optional arrival deadline label override (e.g. '20th Dec')",
    )
    disp_rem_outlook = disp_rem_cmd.add_mutually_exclusive_group()
    disp_rem_outlook.add_argument(
        "--outlook-drafts",
        action="store_true",
        help="Also populate dispatch reminder items inside Desktop Outlook Drafts folder",
    )
    disp_rem_outlook.add_argument(
        "--outlook-send",
        action="store_true",
        help="Automatically send dispatch reminder emails via signed-in Desktop Outlook",
    )
    disp_rem_cmd.add_argument(
        "--draft-only",
        action="store_true",
        help="Write .eml files only without invoking Desktop Outlook",
    )

    fallback_cmd = sub.add_parser(
        "send-unrevealed",
        help="Draft/send direct reveal emails ONLY for unrevealed participants from exported .xlsx",
    )
    fallback_cmd.add_argument(
        "--unrevealed-file",
        type=Path,
        required=True,
        help="Path to downloaded unrevealed .xlsx file",
    )
    fallback_cmd.add_argument(
        "--output-dir",
        type=Path,
        default=Path("drafts/unrevealed"),
        help="Directory for generated direct-reveal .eml drafts",
    )
    fb_outlook = fallback_cmd.add_mutually_exclusive_group()
    fb_outlook.add_argument(
        "--outlook-drafts",
        action="store_true",
        help="Also populate direct-reveal items inside Desktop Outlook Drafts folder",
    )
    fb_outlook.add_argument(
        "--outlook-send",
        action="store_true",
        help="Automatically send direct-reveal emails via signed-in Desktop Outlook",
    )
    fallback_cmd.add_argument(
        "--draft-only",
        action="store_true",
        help="Write .eml files only without invoking Desktop Outlook",
    )

    mfa_cmd = sub.add_parser("setup-mfa", help="Generate a fresh TOTP MFA secret and URI")
    mfa_cmd.add_argument("--account", type=str, default="organizer", help="TOTP account label")

    tpl_cmd = sub.add_parser("generate-template", help="Generate a blank sample .xlsx workbook")
    tpl_cmd.add_argument(
        "--out",
        type=Path,
        default=Path("drafts/sample_participants.xlsx"),
        help="Output path for sample template",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for organizer CLI operations."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "setup-mfa":
        secret = pyotp.random_base32()
        uri = pyotp.totp.TOTP(secret).provisioning_uri(
            name=args.account,
            issuer_name=TOTP_ISSUER_NAME,
        )
        print(f"Generated Base32 Secret: {secret}")
        print(f"Provisioning URI: {uri}")
        return 0

    if args.command == "generate-template":
        out_path: Path = args.out
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(generate_sample_template_bytes())
        print(f"Wrote sample Excel template to '{out_path}'.")
        return 0

    settings = get_settings()
    cli_outlook_mode: OutlookMode | None = None
    if getattr(args, "outlook_drafts", False):
        cli_outlook_mode = OutlookMode.DRAFTS
    elif getattr(args, "outlook_send", False):
        cli_outlook_mode = OutlookMode.SEND

    if args.command == "init-draw":
        asyncio.run(
            run_init_draw(
                excel_path=args.excel,
                output_dir=args.output_dir,
                settings=settings,
                sheet_name=args.sheet,
                force_reinitialize=bool(args.force_reinitialize),
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
            )
        )
        return 0

    if args.command == "send-reminders":
        asyncio.run(
            run_send_reminders(
                output_dir=args.output_dir,
                settings=settings,
                unrevealed_excel_path=args.unrevealed_file,
                invites_dir=args.invites_dir,
                include_revealed=bool(args.include_revealed),
                arrival_date_label=args.arrival_date,
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
            )
        )
        return 0

    if args.command == "send-dispatch-reminders":
        asyncio.run(
            run_send_dispatch_reminders(
                output_dir=args.output_dir,
                settings=settings,
                invites_dir=args.invites_dir,
                arrival_date_label=args.arrival_date,
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
            )
        )
        return 0

    if args.command == "send-unrevealed":
        asyncio.run(
            run_send_unrevealed(
                unrevealed_excel_path=args.unrevealed_file,
                output_dir=args.output_dir,
                settings=settings,
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
            )
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
