"""Lazy-load email transport plugins and resolve portal delivery state."""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from backend.constants import (
    EMAIL_WORKER_APPS_SCRIPT_LABEL,
    EMAIL_WORKER_APPS_SCRIPT_NOTE,
    EMAIL_WORKER_INACTIVE_LABEL,
    EMAIL_WORKER_INACTIVE_NOTE,
    EMAIL_WORKER_OFFLINE_LABELS,
    EMAIL_WORKER_OFFLINE_NOTE,
    EMAIL_WORKER_QUEUE_LABELS,
    WORKER_MIN_ACTIVE_WINDOW_SECONDS,
    WORKER_STALE_MULTIPLIER,
    EmailDeliveryMode,
    EmailPluginName,
    OutlookMode,
)
from backend.email.exceptions import EmailConfigurationError
from backend.email.interface import (
    EmailPlugin,
    EmailPluginSpec,
    OutlookAppFactory,
    PortalEmailState,
)

if TYPE_CHECKING:
    from backend.services.mailer import PreparedEmail
from backend.settings import AppSettings

PLUGIN_MODULES: Final[dict[EmailPluginName, str]] = {
    EmailPluginName.APPS_SCRIPT: "backend.email.plugins.apps_script",
    EmailPluginName.OUTLOOK: "backend.email.plugins.outlook",
    EmailPluginName.SMTP: "backend.email.plugins.smtp",
}


def load_email_plugin_spec(name: EmailPluginName) -> EmailPluginSpec:
    """Import and validate only the requested email plugin specification."""
    module_path = PLUGIN_MODULES[name]
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        msg = f"Email plugin '{name.value}' is not available in this build."
        raise EmailConfigurationError(msg) from exc
    spec = getattr(module, "PLUGIN_SPEC", None)
    if not isinstance(spec, EmailPluginSpec) or spec.name != name:
        msg = f"Module for email plugin '{name.value}' does not provide its plugin spec."
        raise EmailConfigurationError(msg)
    return spec


def build_email_plugin(name: EmailPluginName, settings: AppSettings) -> EmailPlugin:
    """Validate settings and build the requested email plugin, failing closed."""
    spec = load_email_plugin_spec(name)
    spec.validate_settings(settings)
    return spec.build_plugin(settings)


async def dispatch_messages_via_outlook(
    messages: Sequence[PreparedEmail],
    *,
    settings: AppSettings,
    mode: OutlookMode,
    app_factory: OutlookAppFactory | None = None,
) -> int:
    """Build the Outlook plugin for one CLI call and send the prepared batch."""
    spec = load_email_plugin_spec(EmailPluginName.OUTLOOK)
    plugin = spec.build_plugin(settings, mode=mode, app_factory=app_factory)
    return await plugin.send_messages(messages)


def email_consumer_active(
    settings: AppSettings, checked_at: datetime | None, *, now: datetime | None = None
) -> bool:
    """Return whether one queue consumer heartbeat is inside its active window."""
    if checked_at is None:
        return False
    observed = now or datetime.now(UTC)
    active_window = max(
        WORKER_MIN_ACTIVE_WINDOW_SECONDS,
        WORKER_STALE_MULTIPLIER * settings.email_worker_poll_seconds,
    )
    return (observed - checked_at).total_seconds() <= active_window


def email_worker_active(settings: AppSettings, *, now: datetime | None = None) -> bool:
    """Return whether the registered local worker heartbeat is currently fresh."""
    return settings.email_worker_plugin is not None and email_consumer_active(
        settings, settings.email_worker_checked_at, now=now
    )


def _resolve_worker_email_state(settings: AppSettings) -> PortalEmailState:
    """Resolve registered worker activity without changing queue availability."""
    registered_plugin = settings.email_worker_plugin
    if registered_plugin is None:
        return PortalEmailState(
            plugin=None,
            provider="email_queue",
            delivery_mode=EmailDeliveryMode.QUEUE,
            provider_label=EMAIL_WORKER_INACTIVE_LABEL,
            provider_ready=True,
            provider_note=EMAIL_WORKER_INACTIVE_NOTE,
        )
    active = email_worker_active(settings)
    return PortalEmailState(
        plugin=None,
        provider="local_worker",
        delivery_mode=EmailDeliveryMode.QUEUE,
        provider_label=(
            EMAIL_WORKER_QUEUE_LABELS[registered_plugin]
            if active
            else EMAIL_WORKER_OFFLINE_LABELS[registered_plugin]
        ),
        provider_ready=True,
        provider_note=None if active else EMAIL_WORKER_OFFLINE_NOTE,
    )


def resolve_portal_email_state(
    settings: AppSettings,
    *,
    injected: EmailPlugin | None = None,
) -> PortalEmailState:
    """Resolve immediate relay or durable worker queue routing from fresh settings."""
    if injected is not None:
        return PortalEmailState(
            plugin=injected,
            provider=injected.name,
            delivery_mode=injected.delivery_mode,
            provider_label=injected.action_label,
            provider_ready=True,
        )

    webhook_secret = settings.google_script_secret.get_secret_value().strip()
    if webhook_secret:
        return PortalEmailState(
            plugin=None,
            provider=EmailPluginName.APPS_SCRIPT,
            delivery_mode=EmailDeliveryMode.QUEUE,
            provider_label=EMAIL_WORKER_APPS_SCRIPT_LABEL,
            provider_ready=True,
            provider_note=EMAIL_WORKER_APPS_SCRIPT_NOTE,
        )
    return _resolve_worker_email_state(settings)
