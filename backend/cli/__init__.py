"""Stable public API for organizer CLI commands and shared helpers."""

from backend.cli.admin import (
    print_settings_report,
    run_pairings,
    run_set_check_in,
    run_settings_command,
    run_setup_mfa,
)
from backend.cli.context import (
    DatabaseBuilder,
    NoActiveDrawError,
    managed_database,
    managed_repository,
    require_manifest,
)
from backend.cli.delivery import (
    CliUsageError,
    ConfirmPrompt,
    DirectDeliveryCounts,
    EmailPluginBuilder,
    OutlookDispatcher,
    ResolvedCliDelivery,
    announce_consumer_readiness,
    confirm_repeat_campaign,
    consumer_readiness_hint,
    deliver_campaign_batch,
    resolve_init_draw_delivery,
    resolve_mail_delivery,
)
from backend.cli.draw import (
    InitDrawResult,
    run_generate_template,
    run_init_draw,
    validate_init_draw_options,
)
from backend.cli.mail import MailRunResult, run_mail, validate_mail_options
from backend.cli.parser import build_parser
from backend.cli.worker import run_worker

__all__ = [
    "CliUsageError",
    "ConfirmPrompt",
    "DatabaseBuilder",
    "DirectDeliveryCounts",
    "EmailPluginBuilder",
    "InitDrawResult",
    "MailRunResult",
    "NoActiveDrawError",
    "OutlookDispatcher",
    "ResolvedCliDelivery",
    "announce_consumer_readiness",
    "build_parser",
    "confirm_repeat_campaign",
    "consumer_readiness_hint",
    "deliver_campaign_batch",
    "managed_database",
    "managed_repository",
    "print_settings_report",
    "require_manifest",
    "resolve_init_draw_delivery",
    "resolve_mail_delivery",
    "run_generate_template",
    "run_init_draw",
    "run_mail",
    "run_pairings",
    "run_set_check_in",
    "run_settings_command",
    "run_setup_mfa",
    "run_worker",
    "validate_init_draw_options",
    "validate_mail_options",
]
