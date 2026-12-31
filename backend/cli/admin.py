"""Organizer check-in, pairing, settings, and MFA administration commands."""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal

import pyotp

from backend.cli.context import DatabaseBuilder, managed_database, managed_repository
from backend.constants import (
    PBKDF2_ITERATIONS,
    TOTP_ISSUER_NAME,
    AdminCheckInState,
    AppEnv,
    CheckInPurpose,
    EmailCampaignKind,
    EnvironmentSettingName,
)
from backend.database import (
    DatabaseConfigurationError,
    ManifestOverwriteError,
    ManifestRepository,
    ManifestStorageError,
    QueueUnavailableError,
)
from backend.env_report import SettingsReport, format_report, settings_report
from backend.models.domain import EncryptedEntry
from backend.security.crypto import CryptoDecryptionError
from backend.services.environment_settings import (
    load_runtime_environment_settings,
    refresh_runtime_settings,
    runtime_setting_value,
    save_runtime_environment_settings,
)
from backend.services.matcher import ZeroKnowledgeProofError
from backend.services.pairing_swaps import (
    PairingRow,
    SwapError,
    confirm_swap,
    pairing_rows,
    plan_reroll,
)
from backend.services.progress import announce
from backend.settings import AppSettings, get_settings

logger = logging.getLogger(__name__)

RuntimeSettingValue = bool | int | str | Decimal | date | None


async def run_set_check_in(
    *,
    settings: AppSettings,
    repository: ManifestRepository | None = None,
    giver_id: str,
    purpose: CheckInPurpose,
    status: AdminCheckInState,
    database_builder: DatabaseBuilder | None = None,
) -> EncryptedEntry:
    """Persist and return one organizer-confirmed participant check-in status."""
    async with managed_repository(
        settings,
        repository,
        database_builder=database_builder,
    ) as active_repository:
        manifest = await active_repository.refresh_if_clean()
        if manifest is None:
            raise ManifestStorageError("No active draw is available.", retryable=False)
        return await active_repository.record_check_in_status(
            giver_id,
            answer=status.answer,
            updated_at_iso=datetime.now(UTC).isoformat(),
            purpose=purpose,
            expected_draw_id=manifest.draw_id,
        )


async def run_pairings(
    args: argparse.Namespace,
    settings: AppSettings,
    *,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    database_builder: DatabaseBuilder | None = None,
) -> int:
    """List pairings or perform a previewed swap, returning its command exit status."""
    if args.reroll is None and (
        args.recipients or args.again is not None or args.confirm is not None
    ):
        announce("Choose one giver with --reroll GIVER_ID.")
        return 1
    if args.confirm is not None and not args.exclusive:
        announce("Stop the portal and other writers, then confirm with --exclusive.")
        return 1
    if args.exclusive and args.confirm is None:
        announce("Use --exclusive only with --confirm PREVIEW_CODE.")
        return 1
    try:
        async with managed_database(settings, database_builder=database_builder) as database:
            repository = database.manifests
            manifest = await repository.refresh_if_clean()
            if manifest is None:
                raise SwapError("No active draw.")
            if args.reroll is None:
                rows = await pairing_rows(
                    manifest,
                    settings,
                    pbkdf2_iterations=pbkdf2_iterations,
                )
                announce("Secret Santa -> Recipient")
                for row in rows:
                    state = "eligible" if row.eligible else "locked"
                    print(f"{row.giver_id}  {row.giver} -> {row.recipient}  [{state}]")
                return 0
            plan = await plan_reroll(
                manifest,
                args.reroll,
                settings,
                recipients=tuple(args.recipients) if args.recipients is not None else None,
                confirmation=args.confirm,
                previous=args.again,
                pbkdf2_iterations=pbkdf2_iterations,
            )
            if args.confirm is None:
                _print_pairing_preview(plan.changes, plan.confirmation, args.again)
                return 0
            if await database.recovery_queue.has_active_campaign(
                manifest,
                EmailCampaignKind.UNREVEALED_FALLBACK,
            ):
                announce("A direct reveal campaign is still pending or sending.")
                return 1
            await confirm_swap(
                repository,
                manifest,
                plan,
                args.confirm,
                settings,
                pbkdf2_iterations=pbkdf2_iterations,
            )
            announce("Three assignments updated. PINs unchanged. No email sent.")
            return 0
    except SwapError as exc:
        announce(str(exc))
    except ManifestOverwriteError:
        announce("Draw or selection changed. Preview again.")
    except (
        ManifestStorageError,
        QueueUnavailableError,
        CryptoDecryptionError,
        ZeroKnowledgeProofError,
    ):
        announce("Could not verify or save the draw. Check assignments before retrying.")
    return 1


def _print_pairing_preview(
    changes: list[tuple[PairingRow, str]],
    confirmation: str,
    previous: str | None,
) -> None:
    announce("Preview only: current recipient -> new recipient")
    for row, recipient in changes:
        print(f"{row.giver_id}  {row.giver}: {row.recipient} -> {recipient}")
    if confirmation == previous:
        print("Only one rotation is possible for this selection.")
    print("Keep the same giver and shortlist. Choose one action:")
    print(f"  New preview: --again {confirmation}")
    print(f"  Stop other writers, then apply: --confirm {confirmation} --exclusive")


def _display_runtime_value(value: RuntimeSettingValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return "not set" if value is None else str(value)


async def run_settings_command(
    args: argparse.Namespace,
    settings: AppSettings,
    *,
    database_builder: DatabaseBuilder | None = None,
) -> int:
    """Run a settings operation with typed validation and revision-checked writes."""
    selected_environment = AppEnv(args.env) if args.env is not None else None
    if settings.is_live and selected_environment != AppEnv.LIVE:
        announce("LIVE settings changes require --env live.")
        return 1
    if selected_environment is not None and selected_environment != settings.app_env:
        announce("--env must match APP_ENV.")
        return 1
    async with managed_database(settings, database_builder=database_builder) as database:
        snapshot = await load_runtime_environment_settings(settings, database)
        if args.settings_action == "show":
            for setting_name in EnvironmentSettingName:
                value = snapshot.value(setting_name)
                marker = "default" if snapshot.is_default(setting_name) else "stored"
                print(f"{setting_name.value}=\t{_display_runtime_value(value)}\t{marker}")
            return 0

        setting_name = EnvironmentSettingName(args.name)
        old_value = snapshot.value(setting_name)
        updated = await save_runtime_environment_settings(
            settings,
            database,
            changes={setting_name: args.value} if args.settings_action == "set" else {},
            reset_names=(setting_name,) if args.settings_action == "del" else (),
            expected_updated_at=snapshot.version,
            confirmed_environment=selected_environment,
        )
        new_value = runtime_setting_value(updated, setting_name)
        logger.info(
            "Runtime setting changed: name=%s old=%s new=%s at=%s",
            setting_name.value,
            _display_runtime_value(old_value),
            _display_runtime_value(new_value),
            updated.updated_at.isoformat(),
        )
        print(f"{setting_name.value}=\t{_display_runtime_value(new_value)}")
        return 0


async def _load_settings_report(
    settings_loader: Callable[[], AppSettings],
    database_builder: DatabaseBuilder | None,
) -> SettingsReport:
    static = settings_report()
    if static.problems:
        return static
    settings = settings_loader()
    async with managed_database(settings, database_builder=database_builder) as database:
        await refresh_runtime_settings(settings, database)
        stored = await database.environment_settings.read_environment_settings()
        return settings_report(
            effective_settings=settings,
            database_loaded=stored is not None,
        )


def print_settings_report(
    *,
    settings_loader: Callable[[], AppSettings] = get_settings,
    database_builder: DatabaseBuilder | None = None,
) -> int:
    """Print configuration diagnostics, returning one when unsafe or unavailable."""
    try:
        found = asyncio.run(_load_settings_report(settings_loader, database_builder))
    except (DatabaseConfigurationError, ManifestStorageError):
        found = settings_report()
        found.problems.append("DATABASE SETTINGS: unavailable; check the configured database.")
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")
    print(format_report(found))
    return 1 if found.problems else 0


def run_setup_mfa(account: str) -> int:
    """Print fresh TOTP setup details for an account and return zero on success."""
    secret = pyotp.random_base32()
    uri = pyotp.totp.TOTP(secret).provisioning_uri(
        name=account,
        issuer_name=TOTP_ISSUER_NAME,
    )
    print(f"Generated Base32 Secret: {secret}")
    print(f"Provisioning URI: {uri}")
    return 0
