"""Argument parser for the organizer CLI."""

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
    """Build the parser for the supported organizer commands."""
    parser = argparse.ArgumentParser(description="Secret Santa organizer CLI")
    commands = parser.add_subparsers(dest="command", required=True)
    _add_init_draw_parser(commands)
    _add_mail_parser(commands)
    _add_worker_parser(commands)
    _add_pairings_parser(commands)
    _add_set_check_in_parser(commands)
    _add_settings_parser(commands)
    commands.add_parser(OrganizerCommand.CHECK_ENV)
    setup_mfa = commands.add_parser(OrganizerCommand.SETUP_MFA)
    setup_mfa.add_argument("--account", default="organizer")
    generate_template = commands.add_parser(OrganizerCommand.GENERATE_TEMPLATE)
    generate_template.add_argument("--out", type=Path, default=PARTICIPANT_TEMPLATE_PATH)
    return parser


def _add_init_draw_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(OrganizerCommand.INIT_DRAW)
    parser.add_argument("--excel", type=Path, required=True)
    parser.add_argument("--sheet", type=str, default=None)
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--force-reinitialize", action="store_true")
    parser.add_argument("--action", choices=list(CliInitDrawAction), default=None)
    parser.add_argument("--via", choices=list(CliMailTransport), default=None)


def _add_mail_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(OrganizerCommand.MAIL)
    parser.add_argument("--kind", choices=list(EmailCampaignKind), required=True)
    parser.add_argument("--action", choices=list(CliMailAction), default=None)
    parser.add_argument("--via", choices=list(CliMailTransport), default=None)
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--arrival-date", type=str, default=None)
    parser.add_argument("--include-revealed", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--unrevealed-file", type=Path, default=None)
    parser.add_argument("--invites-dir", type=Path, default=None)
    parser.add_argument("--output-dir", type=Path, default=None)


def _add_worker_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(OrganizerCommand.WORKER)
    parser.add_argument("--via", choices=list(EmailWorkerPlugin), required=True)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")


def _add_pairings_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(OrganizerCommand.PAIRINGS)
    parser.add_argument("--reroll")
    parser.add_argument("--recipients", nargs="+")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--again")
    action.add_argument("--confirm")
    parser.add_argument("--exclusive", action="store_true")


def _add_set_check_in_parser(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    parser = commands.add_parser(OrganizerCommand.SET_CHECK_IN)
    parser.add_argument("--giver-id", required=True)
    parser.add_argument("--purpose", choices=list(CheckInPurpose), required=True)
    parser.add_argument("--status", choices=list(AdminCheckInState), required=True)


def _add_settings_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(OrganizerCommand.SETTINGS)
    parser.add_argument("--env", choices=list(AppEnv), default=None)
    actions = parser.add_subparsers(dest="settings_action", required=True)
    show = actions.add_parser("show")
    show.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    set_setting = actions.add_parser("set")
    set_setting.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    set_setting.add_argument("name", choices=list(EnvironmentSettingName))
    set_setting.add_argument("value")
    delete = actions.add_parser("del")
    delete.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    delete.add_argument("name", choices=list(EnvironmentSettingName))
