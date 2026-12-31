"""One-shot and polling organizer command for the durable email queue."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from backend.cli.context import DatabaseBuilder, managed_database
from backend.cli.delivery import CliUsageError, EmailPluginBuilder
from backend.constants import (
    PBKDF2_ITERATIONS,
    EmailPluginName,
    EmailWorkerPlugin,
    OutlookMode,
)
from backend.database import (
    DatabasePlugin,
    ManifestStorageError,
    QueueUnavailableError,
)
from backend.email import EmailPlugin, build_email_plugin
from backend.models.domain import EnvironmentSettings
from backend.services.email_worker import EmailQueueWorker
from backend.services.environment_settings import refresh_runtime_settings
from backend.services.mailer import ensure_mail_allowed
from backend.services.progress import announce, report
from backend.settings import AppSettings


async def run_worker(
    settings: AppSettings,
    *,
    via: EmailWorkerPlugin,
    watch: bool = False,
    retry_failed: bool = False,
    database: DatabasePlugin | None = None,
    email_plugin: EmailPlugin | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    database_builder: DatabaseBuilder | None = None,
    email_plugin_builder: EmailPluginBuilder | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> int:
    """Process queued email once or keep polling, then return a command exit status."""
    if watch and retry_failed:
        raise CliUsageError("--retry-failed cannot be combined with --watch.")
    ensure_mail_allowed(settings)
    plugin_settings = (
        settings.model_copy(update={"outlook_mode": OutlookMode.SEND})
        if via == EmailWorkerPlugin.OUTLOOK
        else settings
    )
    email = email_plugin or (email_plugin_builder or build_email_plugin)(
        EmailPluginName(via.value),
        plugin_settings,
    )
    sleep_fn = sleep or asyncio.sleep

    async with managed_database(
        settings,
        database,
        database_builder=database_builder,
    ) as active_db:
        if await active_db.environment_settings.read_environment_settings() is None:
            await active_db.environment_settings.write_environment_settings(
                EnvironmentSettings.from_app_settings(settings)
            )
        worker = EmailQueueWorker(
            settings,
            database=active_db,
            email=email,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        checked_in = False
        try:
            while True:
                await active_db.environment_settings.check_in(via)
                checked_in = True
                try:
                    counts = await worker.process(retry_failed=retry_failed)
                except (ManifestStorageError, QueueUnavailableError):
                    announce("Email worker storage is unavailable.")
                    if not watch:
                        return 1
                else:
                    announce(
                        f"Email worker: sent={counts.sent}, failed={counts.failed}, "
                        f"skipped={counts.skipped}, pending={counts.pending}, "
                        f"awaiting_retry={counts.awaiting_retry}."
                    )
                    if counts.pending > 0:
                        continue
                    if not watch:
                        return int(bool(counts.failed))
                await refresh_runtime_settings(settings, active_db)
                report(f"Waiting {settings.email_worker_poll_seconds} seconds")
                await sleep_fn(settings.email_worker_poll_seconds)
        finally:
            if checked_in:
                await active_db.environment_settings.check_out()
