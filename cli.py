"""Organizer CLI entry point and compatibility wrappers for public commands."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import ValidationError

from backend.cli.admin import (
    print_settings_report,
    run_pairings,
    run_settings_command,
    run_setup_mfa,
)
from backend.cli.admin import run_set_check_in as _run_set_check_in
from backend.cli.context import DatabaseBuilder, NoActiveDrawError
from backend.cli.delivery import (
    CliUsageError,
    ConfirmPrompt,
    EmailPluginBuilder,
    OutlookDispatcher,
    confirm_repeat_campaign,
    resolve_init_draw_delivery,
)
from backend.cli.draw import InitDrawResult, run_generate_template, validate_init_draw_options
from backend.cli.draw import run_init_draw as _run_init_draw
from backend.cli.mail import MailRunResult
from backend.cli.mail import run_mail as _run_mail
from backend.cli.parser import build_parser
from backend.cli.worker import run_worker as _run_worker
from backend.constants import (
    PBKDF2_ITERATIONS,
    AdminCheckInState,
    CheckInPurpose,
    CliInitDrawAction,
    CliMailAction,
    CliMailTransport,
    EmailCampaignKind,
    EmailWorkerPlugin,
    OrganizerCommand,
)
from backend.database import (
    CampaignConflictError,
    DatabaseConfigurationError,
    DatabasePlugin,
    ManifestOverwriteError,
    ManifestRepository,
    ManifestStorageError,
    QueueUnavailableError,
    build_database,
)
from backend.email import (
    EmailConfigurationError,
    EmailPlugin,
    EmailTransportError,
    OutlookAppFactory,
    PartialDeliveryError,
    SeedBlocksMailError,
    build_email_plugin,
)
from backend.models.domain import EncryptedEntry
from backend.services.campaigns import (
    CampaignQueueRetryError,
    MissingPinVaultError,
    ReceiptCampaignGateError,
)
from backend.services.mailer import dispatch_messages_via_outlook
from backend.services.matcher import UnsafeTestSeedError
from backend.services.progress import announce, cli_progress, report
from backend.settings import AppSettings, get_settings

Sleep = Callable[[float], Awaitable[None]]


async def run_init_draw(
    *,
    excel_path: Path,
    settings: AppSettings,
    output_dir: Path | None = None,
    sheet_name: str | None = None,
    force: bool = False,
    force_reinitialize: bool = False,
    action: CliInitDrawAction | None = None,
    via: CliMailTransport | None = None,
    pbkdf2_iterations: int | None = None,
    database: DatabasePlugin | None = None,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
    email_plugin: EmailPlugin | None = None,
    database_builder: DatabaseBuilder | None = None,
    email_plugin_builder: EmailPluginBuilder | None = None,
    outlook_dispatcher: OutlookDispatcher | None = None,
) -> InitDrawResult:
    """Initialize a draw through root dependency hooks and return delivery counts."""
    effective_force = force or force_reinitialize
    iterations = PBKDF2_ITERATIONS if pbkdf2_iterations is None else pbkdf2_iterations
    return await _run_init_draw(
        excel_path=excel_path,
        settings=settings,
        output_dir=output_dir,
        sheet_name=sheet_name,
        force=effective_force,
        action=action,
        via=via,
        pbkdf2_iterations=iterations,
        database=database,
        repository=repository,
        outlook_app_factory=outlook_app_factory,
        email_plugin=email_plugin,
        database_builder=database_builder or build_database,
        email_plugin_builder=email_plugin_builder or build_email_plugin,
        outlook_dispatcher=outlook_dispatcher or dispatch_messages_via_outlook,
    )


async def run_mail(
    *,
    kind: EmailCampaignKind,
    settings: AppSettings,
    action: CliMailAction | None = None,
    via: CliMailTransport | None = None,
    retry: bool = False,
    arrival_date: str | None = None,
    include_revealed: bool = False,
    force: bool = False,
    unrevealed_excel_path: Path | None = None,
    output_dir: Path | None = None,
    confirm_repeat: ConfirmPrompt | None = None,
    pbkdf2_iterations: int | None = None,
    database: DatabasePlugin | None = None,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
    email_plugin: EmailPlugin | None = None,
    database_builder: DatabaseBuilder | None = None,
    email_plugin_builder: EmailPluginBuilder | None = None,
    outlook_dispatcher: OutlookDispatcher | None = None,
) -> MailRunResult:
    """Run one campaign through root dependency hooks and return delivery counts."""
    iterations = PBKDF2_ITERATIONS if pbkdf2_iterations is None else pbkdf2_iterations
    return await _run_mail(
        kind=kind,
        settings=settings,
        action=action,
        via=via,
        retry=retry,
        arrival_date=arrival_date,
        include_revealed=include_revealed,
        force=force,
        unrevealed_excel_path=unrevealed_excel_path,
        output_dir=output_dir,
        confirm_repeat=confirm_repeat,
        pbkdf2_iterations=iterations,
        database=database,
        repository=repository,
        outlook_app_factory=outlook_app_factory,
        email_plugin=email_plugin,
        database_builder=database_builder or build_database,
        email_plugin_builder=email_plugin_builder or build_email_plugin,
        outlook_dispatcher=outlook_dispatcher or dispatch_messages_via_outlook,
    )


async def run_worker(
    settings: AppSettings,
    *,
    via: EmailWorkerPlugin,
    watch: bool = False,
    retry_failed: bool = False,
    database: DatabasePlugin | None = None,
    email_plugin: EmailPlugin | None = None,
    pbkdf2_iterations: int | None = None,
    database_builder: DatabaseBuilder | None = None,
    email_plugin_builder: EmailPluginBuilder | None = None,
    sleep: Sleep | None = None,
) -> int:
    """Run the queue worker through root dependency hooks and return an exit status."""
    iterations = PBKDF2_ITERATIONS if pbkdf2_iterations is None else pbkdf2_iterations
    return await _run_worker(
        settings,
        via=via,
        watch=watch,
        retry_failed=retry_failed,
        database=database,
        email_plugin=email_plugin,
        pbkdf2_iterations=iterations,
        database_builder=database_builder or build_database,
        email_plugin_builder=email_plugin_builder or build_email_plugin,
        sleep=sleep or asyncio.sleep,
    )


async def run_set_check_in(
    *,
    settings: AppSettings,
    repository: ManifestRepository | None = None,
    giver_id: str,
    purpose: CheckInPurpose,
    status: AdminCheckInState,
    database_builder: DatabaseBuilder | None = None,
) -> EncryptedEntry:
    """Update one participant check-in through the root database hook."""
    return await _run_set_check_in(
        settings=settings,
        repository=repository,
        giver_id=giver_id,
        purpose=purpose,
        status=status,
        database_builder=database_builder or build_database,
    )


def main(argv: list[str] | None = None) -> int:
    """Parse one organizer command, report expected failures, and return its exit status."""
    args = build_parser().parse_args(argv)
    if args.command == OrganizerCommand.SETUP_MFA:
        return run_setup_mfa(args.account)
    if args.command == OrganizerCommand.GENERATE_TEMPLATE:
        run_generate_template(args.out)
        return 0
    if args.command == OrganizerCommand.CHECK_ENV:
        return print_settings_report(settings_loader=get_settings, database_builder=build_database)
    if args.command == OrganizerCommand.SETTINGS:
        try:
            return asyncio.run(
                run_settings_command(args, get_settings(), database_builder=build_database)
            )
        except (DatabaseConfigurationError, ManifestStorageError, ValidationError) as error:
            announce(str(error))
            return 1

    with cli_progress():
        report("Loading settings and draw")
        try:
            return _dispatch(args, get_settings())
        except KeyboardInterrupt:
            return 130
        except PartialDeliveryError as partial:
            announce(
                f"{partial} Check sent mail before using "
                f"'{OrganizerCommand.MAIL} --kind <kind> --retry'."
            )
            return 1
        except KeyError:
            announce("The requested participant was not found.")
            return 1
        except (
            CliUsageError,
            CampaignQueueRetryError,
            CampaignConflictError,
            MissingPinVaultError,
            NoActiveDrawError,
            ManifestOverwriteError,
            DatabaseConfigurationError,
            EmailConfigurationError,
            EmailTransportError,
            UnsafeTestSeedError,
            SeedBlocksMailError,
            ReceiptCampaignGateError,
        ) as error:
            announce(str(error))
            return 1
        except (
            ManifestStorageError,
            QueueUnavailableError,
            ValueError,
            RuntimeError,
        ):
            announce("Check the input, active draw, and storage, then retry.")
            return 1


def _dispatch(args: argparse.Namespace, settings: AppSettings) -> int:
    """Run the parsed command and return its process exit status."""
    if args.command == OrganizerCommand.PAIRINGS:
        return asyncio.run(
            run_pairings(
                args,
                settings,
                pbkdf2_iterations=PBKDF2_ITERATIONS,
                database_builder=build_database,
            )
        )
    if args.command == OrganizerCommand.SET_CHECK_IN:
        asyncio.run(
            run_set_check_in(
                settings=settings,
                giver_id=args.giver_id,
                purpose=CheckInPurpose(args.purpose),
                status=AdminCheckInState(args.status),
            )
        )
        announce(f"Updated {args.purpose} status for '{args.giver_id}' to {args.status}.")
        return 0
    if args.command == OrganizerCommand.INIT_DRAW:
        action = CliInitDrawAction(args.action) if args.action else None
        via = CliMailTransport(args.via) if args.via else None
        delivery = resolve_init_draw_delivery(action=action, via=via, settings=settings)
        validate_init_draw_options(delivery=delivery, output_dir=args.output_dir)
        try:
            asyncio.run(
                run_init_draw(
                    excel_path=args.excel,
                    settings=settings,
                    output_dir=args.output_dir,
                    sheet_name=args.sheet,
                    force=bool(args.force),
                    action=action,
                    via=via,
                )
            )
        except ManifestOverwriteError:
            announce("Active draw already exists. Pass --force to replace it intentionally.")
            return 1
        return 0
    if args.command == OrganizerCommand.MAIL:
        asyncio.run(
            run_mail(
                kind=EmailCampaignKind(args.kind),
                settings=settings,
                action=CliMailAction(args.action) if args.action else None,
                via=CliMailTransport(args.via) if args.via else None,
                retry=bool(args.retry),
                arrival_date=args.arrival_date,
                include_revealed=bool(args.include_revealed),
                force=bool(args.force),
                unrevealed_excel_path=args.unrevealed_file,
                output_dir=args.output_dir,
                confirm_repeat=confirm_repeat_campaign,
            )
        )
        return 0
    if args.command == OrganizerCommand.WORKER:
        return asyncio.run(
            run_worker(
                settings,
                via=EmailWorkerPlugin(args.via),
                watch=bool(args.watch),
                retry_failed=bool(args.retry_failed),
                sleep=asyncio.sleep,
            )
        )
    return 1


__all__ = [
    "InitDrawResult",
    "MailRunResult",
    "build_parser",
    "main",
    "run_init_draw",
    "run_mail",
    "run_set_check_in",
    "run_worker",
]


if __name__ == "__main__":
    raise SystemExit(main())
