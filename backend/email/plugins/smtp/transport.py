"""Send prepared messages with STARTTLS or implicit-TLS SMTP."""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from collections.abc import Sequence
from contextlib import suppress

from backend.constants import (
    SMTP_TIMEOUT_SECONDS,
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
from backend.security.sanitize import SmtpSettings, validate_smtp_settings
from backend.services.mailer import PreparedEmail, ensure_mail_allowed
from backend.settings import AppSettings

_SMTP_IMPLICIT_TLS_PORT = 465


def _validated_settings(settings: AppSettings) -> SmtpSettings:
    """Validate complete transport configuration and hide detailed raw inputs."""
    try:
        return validate_smtp_settings(
            smtp_host=settings.smtp_host,
            smtp_port=settings.smtp_port,
            smtp_sender_email=settings.smtp_sender_email,
            smtp_app_password=settings.smtp_app_password.get_secret_value(),
            live=settings.is_live,
            require_complete=True,
        )
    except ValueError as exc:
        raise EmailConfigurationError("SMTP settings are incomplete or invalid.") from exc


def _tls_context() -> ssl.SSLContext:
    """Require verified TLS 1.2 or newer for both SMTP security modes."""
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _close_server(server: smtplib.SMTP | smtplib.SMTP_SSL) -> None:
    """Try graceful quit, then always release the socket if quit fails."""
    try:
        server.quit()
    except (smtplib.SMTPException, OSError):
        with suppress(smtplib.SMTPException, OSError):
            server.close()


def _send_sync(
    messages: Sequence[PreparedEmail],
    *,
    transport: SmtpSettings,
    sender_name: str,
) -> int:
    """Authenticate once and send a bounded prepared batch with confirmed failures."""
    server: smtplib.SMTP | smtplib.SMTP_SSL | None = None
    try:
        context = _tls_context()
        if transport.smtp_port == _SMTP_IMPLICIT_TLS_PORT:
            server = smtplib.SMTP_SSL(
                host=transport.smtp_host,
                port=transport.smtp_port,
                timeout=SMTP_TIMEOUT_SECONDS,
                context=context,
            )
            server.ehlo()
        else:
            server = smtplib.SMTP(
                host=transport.smtp_host,
                port=transport.smtp_port,
                timeout=SMTP_TIMEOUT_SECONDS,
            )
            server.ehlo()
            if not server.has_extn("starttls"):
                raise EmailConfigurationError("SMTP server does not support STARTTLS.")
            server.starttls(context=context)
            server.ehlo()
        server.login(transport.smtp_sender_email, transport.smtp_app_password)

        failed_indexes: list[int] = []
        for index, prepared in enumerate(messages):
            message = prepared.to_smtp_message(
                sender_email=transport.smtp_sender_email,
                sender_name=sender_name,
            )
            try:
                refused = server.send_message(message)
            except smtplib.SMTPRecipientsRefused:
                failed_indexes.append(index)
                continue
            if refused:
                failed_indexes.append(index)
        if failed_indexes:
            raise PartialDeliveryError(len(messages), failed_indexes)
        return len(messages)
    except (EmailConfigurationError, PartialDeliveryError, EmailTransportError):
        raise
    except (smtplib.SMTPException, OSError, ValueError) as exc:
        raise EmailTransportError("SMTP relay delivery could not be confirmed.") from exc
    finally:
        if server is not None:
            _close_server(server)


class SmtpEmailPlugin(EmailPlugin):
    """Local or self-hosted SMTP delivery over verified TLS."""

    name = EmailPluginName.SMTP.value
    label = EmailPluginLabel.SMTP.value
    action_label = EmailPluginActionLabel.SMTP.value
    delivery_mode = EmailDeliveryMode.WEBHOOK

    def __init__(self, settings: AppSettings) -> None:
        """Validate and snapshot the transport settings and event sender name."""
        self._settings = settings
        self._transport = _validated_settings(settings)
        self._sender_name = settings.event_title

    async def send_messages(self, messages: Sequence[PreparedEmail]) -> int:
        """Send one batch off the event loop through one authenticated TLS connection."""
        ensure_mail_allowed(self._settings)
        if not messages:
            return 0
        return await asyncio.to_thread(
            _send_sync,
            list(messages),
            transport=self._transport,
            sender_name=self._sender_name,
        )


def validate_settings(settings: AppSettings) -> None:
    """Reject incomplete or unsafe direct SMTP configuration."""
    _validated_settings(settings)
