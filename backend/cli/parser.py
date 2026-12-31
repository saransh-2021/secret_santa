"""Argument parser and organizer-facing command help."""

from __future__ import annotations

import argparse
from pathlib import Path

from backend.constants import (
    PARTICIPANT_TEMPLATE_PATH,
    AdminCheckInState,
    AppEnv,
    CheckInPurpose,
    CliInitDrawAction,
    CliMailAction,
    CliMailTransport,
    EmailCampaignKind,
    EmailWorkerPlugin,
    EnvironmentSettingName,
    OrganizerCommand,
)


def build_parser() -> argparse.ArgumentParser:
    """Build the organizer command parser without reading configuration or data."""
    parser = argparse.ArgumentParser(
        description="Run Secret Santa draw, campaign, queue, and organizer administration commands."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    _add_init_draw_parser(commands)
    _add_mail_parser(commands)
    _add_worker_parser(commands)
    _add_pairings_parser(commands)
    _add_set_check_in_parser(commands)
    _add_settings_parser(commands)
    commands.add_parser(
        OrganizerCommand.CHECK_ENV,
        help="Validate the configured environment and storage access.",
        description="Validate bootstrap settings and database-backed environment settings.",
    )
    setup_mfa = commands.add_parser(
        OrganizerCommand.SETUP_MFA,
        help="Generate a new organizer TOTP setup secret.",
        description="Generate a fresh organizer TOTP secret and provisioning URI.",
    )
    setup_mfa.add_argument(
        "--account",
        default="organizer",
        help="Account label shown by the authenticator (default: %(default)s).",
    )
    generate_template = commands.add_parser(
        OrganizerCommand.GENERATE_TEMPLATE,
        help="Create a participant workbook template.",
        description="Write a sample participant workbook that can be used with init-draw.",
    )
    generate_template.add_argument(
        "--out",
        type=Path,
        default=PARTICIPANT_TEMPLATE_PATH,
        help="Output workbook path (default: %(default)s).",
    )
    return parser


def _add_init_draw_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        OrganizerCommand.INIT_DRAW,
        help="Create and verify a draw from a participant workbook.",
        description="Validate a participant workbook, create pairings, and initialize invitations.",
    )
    parser.add_argument(
        "--excel",
        type=Path,
        required=True,
        help="Participant workbook to validate and use for the draw.",
    )
    parser.add_argument(
        "--sheet",
        type=str,
        default=None,
        help="Worksheet to read; omit to use the workbook default.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Destination for generated .eml drafts; not valid with queue or none.",
    )
    parser.add_argument(
        "--force-reinitialize",
        action="store_true",
        help="Replace an existing draw after its overwrite guard allows it.",
    )
    parser.add_argument(
        "--action",
        choices=list(CliInitDrawAction),
        default=None,
        help="Invitation action: draft, send, queue for a worker, or none.",
    )
    parser.add_argument(
        "--via",
        choices=list(CliMailTransport),
        default=None,
        help="Transport for draft/send; use local/outlook for draft or outlook/smtp for send.",
    )


def _add_mail_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        OrganizerCommand.MAIL,
        help="Run an email campaign against the active draw.",
        description="Prepare, send, queue, or retry one campaign for the active draw.",
    )
    parser.add_argument(
        "--kind",
        choices=list(EmailCampaignKind),
        required=True,
        help="Campaign type, such as invites, reminders, or a dispatch/receipt request.",
    )
    parser.add_argument(
        "--action",
        choices=list(CliMailAction),
        default=None,
        help="Delivery action: draft .eml files, send now, or queue jobs for a worker.",
    )
    parser.add_argument(
        "--via",
        choices=list(CliMailTransport),
        default=None,
        help="Transport for draft/send; use local/outlook for draft or outlook/smtp for send.",
    )
    parser.add_argument(
        "--retry",
        action="store_true",
        help="Retry only confirmed failures from the last run of this campaign kind.",
    )
    parser.add_argument(
        "--arrival-date",
        type=str,
        default=None,
        help="Arrival-date text for eligible reminder, dispatch, or receipt campaigns.",
    )
    parser.add_argument(
        "--include-revealed",
        action="store_true",
        help="Include already-revealed participants in a new reminders campaign.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass the dispatched-gift gate for a new or retried receipt campaign.",
    )
    parser.add_argument(
        "--unrevealed-file",
        type=Path,
        default=None,
        help="Export workbook restricting a new reminders or unrevealed_fallback campaign.",
    )
    parser.add_argument(
        "--invites-dir",
        type=Path,
        default=None,
        help="Directory of saved invite drafts used as the PIN source for invites/reminders.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Destination for generated .eml drafts; not valid with queue delivery.",
    )


def _add_worker_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        OrganizerCommand.WORKER,
        help="Process durable queued email deliveries.",
        description="Run the email queue once, or keep polling it with --watch.",
    )
    parser.add_argument(
        "--via",
        choices=list(EmailWorkerPlugin),
        required=True,
        help="Email transport used by this queue worker: smtp or outlook.",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Keep polling for new queue work until interrupted; cannot retry failures.",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Include previously failed queue items in a one-shot run; incompatible with --watch.",
    )


def _add_pairings_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        OrganizerCommand.PAIRINGS,
        help="List pairings or preview and apply a three-way swap.",
        description="List active pairings, or preview and confirm a controlled reroll.",
    )
    parser.add_argument(
        "--reroll",
        help="Giver ID whose three-cycle assignments should be previewed for rerolling.",
    )
    parser.add_argument(
        "--recipients",
        nargs="+",
        help="Optional shortlist of recipient IDs for the reroll preview.",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--again",
        help="Previous preview code to request a different preview for the same selection.",
    )
    action.add_argument(
        "--confirm",
        help="Preview code authorizing the displayed three-way swap.",
    )
    parser.add_argument(
        "--exclusive",
        action="store_true",
        help="Confirm that other writers are stopped; required when using --confirm.",
    )


def _add_set_check_in_parser(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    parser = commands.add_parser(
        OrganizerCommand.SET_CHECK_IN,
        help="Set a participant's dispatch or receipt check-in status.",
        description="Persist one organizer-confirmed participant check-in status.",
    )
    parser.add_argument(
        "--giver-id",
        required=True,
        help="Stable giver ID from the active draw.",
    )
    parser.add_argument(
        "--purpose",
        choices=list(CheckInPurpose),
        required=True,
        help="Check-in workflow to update: dispatch or receipt.",
    )
    parser.add_argument(
        "--status",
        choices=list(AdminCheckInState),
        required=True,
        help="Organizer-confirmed answer: yes, no, or unanswered.",
    )


def _add_settings_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        OrganizerCommand.SETTINGS,
        help="Show, set, or reset stored environment settings.",
        description="Read or change typed environment settings stored with the active deployment.",
    )
    parser.add_argument(
        "--env",
        choices=list(AppEnv),
        default=None,
        help="Target environment; it must match APP_ENV, and live changes require live.",
    )
    actions = parser.add_subparsers(dest="settings_action", required=True)
    show = actions.add_parser(
        "show",
        help="Show effective settings and whether each value is stored or defaulted.",
        description="Print each effective environment setting and its source.",
    )
    show.add_argument(
        "--env",
        choices=list(AppEnv),
        default=argparse.SUPPRESS,
        help="Override the target environment for this operation.",
    )
    set_setting = actions.add_parser(
        "set",
        help="Store a typed value for one environment setting.",
        description="Validate and store one environment setting using the database revision guard.",
    )
    set_setting.add_argument(
        "--env",
        choices=list(AppEnv),
        default=argparse.SUPPRESS,
        help="Override the target environment for this operation.",
    )
    set_setting.add_argument(
        "name",
        choices=list(EnvironmentSettingName),
        help="Setting name to store.",
    )
    set_setting.add_argument("value", help="New typed value for the selected setting.")
    delete = actions.add_parser(
        "del",
        help="Reset one stored setting to its configured default.",
        description="Delete one stored override so future reads use the configured default.",
    )
    delete.add_argument(
        "--env",
        choices=list(AppEnv),
        default=argparse.SUPPRESS,
        help="Override the target environment for this operation.",
    )
    delete.add_argument(
        "name",
        choices=list(EnvironmentSettingName),
        help="Setting name whose stored override should be removed.",
    )
