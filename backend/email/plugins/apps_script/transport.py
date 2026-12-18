"""Send prepared messages through a configured Google Apps Script webhook."""

from __future__ import annotations

from collections.abc import Sequence

import httpx

from backend.constants import (
    EmailDeliveryMode,
    EmailPluginActionLabel,
    EmailPluginLabel,
    EmailPluginName,
)
from backend.email.exceptions import (
    EmailConfigurationError,
    EmailTransportError,
    PartialDeliveryError,
)
from backend.email.interface import EmailPlugin
from backend.security.sanitize import validate_https_webhook_url
from backend.services import mailer
from backend.services.mailer import PreparedEmail
from backend.settings import AppSettings


class AppsScriptEmailPlugin(EmailPlugin):
    """Immediate portal delivery over the HTTPS Apps Script relay."""

    name = EmailPluginName.APPS_SCRIPT.value
    label = EmailPluginLabel.APPS_SCRIPT.value
    action_label = EmailPluginActionLabel.APPS_SCRIPT.value
    delivery_mode = EmailDeliveryMode.WEBHOOK

    def __init__(
        self,
        settings: AppSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Hold request settings and an optional transport for isolated tests."""
        validate_settings(settings)
        self._settings = settings
        self._transport = transport

    async def send_messages(self, messages: Sequence[PreparedEmail]) -> int:
        """Send one acknowledged batch through Apps Script."""
        mailer.ensure_mail_allowed(self._settings)
        try:
            return await mailer.dispatch_messages_via_google_script(
                messages,
                webhook_url=self._settings.google_script_webhook_url,
                webhook_secret=self._settings.google_script_secret.get_secret_value(),
                transport=self._transport,
            )
        except EmailConfigurationError as exc:
            raise EmailConfigurationError(
                "Google Apps Script webhook configuration is invalid."
            ) from exc
        except PartialDeliveryError:
            raise
        except RuntimeError as exc:
            raise EmailTransportError(
                "Google Apps Script delivery could not be confirmed."
            ) from exc


def validate_settings(settings: AppSettings) -> None:
    """Require a complete HTTPS Apps Script URL and secret pair."""
    webhook_url = settings.google_script_webhook_url.strip()
    webhook_secret = settings.google_script_secret.get_secret_value().strip()
    if not webhook_url or not webhook_secret:
        raise EmailConfigurationError(
            "Google Apps Script webhook URL and secret must both be configured."
        )
    try:
        validate_https_webhook_url(webhook_url)
    except ValueError as exc:
        raise EmailConfigurationError(
            "Google Apps Script webhook URL and secret must both be validly configured."
        ) from exc
