"""Send or draft prepared messages through Windows Classic Outlook COM."""

from __future__ import annotations

import asyncio
import importlib
import os
from collections.abc import Sequence
from typing import Protocol, cast

from backend.constants import (
    OUTLOOK_OL_MAIL_ITEM,
    RENDER_PLATFORM_ENV,
    TRUTHY_ENV_VALUES,
    EmailDeliveryMode,
    EmailPluginActionLabel,
    EmailPluginLabel,
    EmailPluginName,
    OutlookMode,
)
from backend.email.exceptions import (
    EmailConfigurationError,
    EmailTransportError,
    PartialDeliveryError,
)
from backend.email.interface import EmailPlugin, OutlookAppFactory, OutlookApplicationProtocol
from backend.services.mailer import PreparedEmail, ensure_mail_allowed
from backend.settings import AppSettings


class Win32ClientProtocol(Protocol):
    """Typed surface used on pywin32's win32com.client module."""

    def Dispatch(self, prog_id: str) -> object:  # noqa: N802
        """Create a COM application object for a registered program ID."""


def _is_render_runtime() -> bool:
    """Return whether the app is running on the hosted Render platform."""
    return os.environ.get(RENDER_PLATFORM_ENV, "").strip().lower() in TRUTHY_ENV_VALUES


def _outlook_errors() -> tuple[type[Exception], ...]:
    """Include the pywin32 automation error type when it is installed."""
    errors: tuple[type[Exception], ...] = (OSError, RuntimeError, ValueError)
    try:
        native = importlib.import_module("pywintypes")
    except ImportError:
        return errors
    return (*errors, native.com_error)


def _dispatch_sync(
    messages: Sequence[PreparedEmail],
    mode: OutlookMode,
    app_factory: OutlookAppFactory | None,
) -> int:
    """Create one Outlook item per message and report acknowledged failures."""
    coinit_done = False
    pythoncom_module: object | None = None
    win32_client: object | None = None
    if app_factory is None:
        try:
            pythoncom_module = importlib.import_module("pythoncom")
            win32_client = importlib.import_module("win32com.client")
        except ImportError as exc:
            raise EmailConfigurationError(
                "Desktop Outlook automation requires Windows and pywin32."
            ) from exc
        co_initialize = getattr(pythoncom_module, "CoInitialize", None)
        if callable(co_initialize):
            co_initialize()
            coinit_done = True
    try:
        outlook_app = (
            app_factory()
            if app_factory is not None
            else cast(
                OutlookApplicationProtocol,
                cast(Win32ClientProtocol, win32_client).Dispatch("Outlook.Application"),
            )
        )
        failed: list[int] = []
        errors = _outlook_errors()
        for index, prepared in enumerate(messages):
            try:
                if prepared.attachments:
                    raise EmailConfigurationError(
                        "Thank-you image attachments require SMTP or Apps Script delivery."
                    )
                item = outlook_app.CreateItem(OUTLOOK_OL_MAIL_ITEM)
                item.To = prepared.outlook_to
                item.Subject = prepared.subject
                item.Body = prepared.plain_body
                if prepared.html_body:
                    item.HTMLBody = prepared.html_body
                if mode == OutlookMode.DRAFTS:
                    item.Save()
                elif mode == OutlookMode.SEND:
                    item.Send()
            except errors:
                if mode != OutlookMode.SEND:
                    raise
                failed.append(index)
        if len(failed) == len(messages) and failed:
            raise EmailTransportError("Outlook send failed for the complete batch.")
        if failed:
            raise PartialDeliveryError(len(messages), failed)
        return len(messages)
    finally:
        if coinit_done and pythoncom_module is not None:
            co_uninitialize = getattr(pythoncom_module, "CoUninitialize", None)
            if callable(co_uninitialize):
                co_uninitialize()


class OutlookEmailPlugin(EmailPlugin):
    """Local email delivery using authenticated Classic Outlook."""

    name = EmailPluginName.OUTLOOK.value
    label = EmailPluginLabel.OUTLOOK.value
    action_label = EmailPluginActionLabel.OUTLOOK.value
    delivery_mode = EmailDeliveryMode.WEBHOOK

    def __init__(
        self,
        settings: AppSettings,
        *,
        mode: OutlookMode | None = None,
        app_factory: OutlookAppFactory | None = None,
    ) -> None:
        """Hold settings plus the local Drafts or Send mode and COM factory."""
        self._settings = settings
        self._mode = mode or settings.outlook_mode
        self._app_factory = app_factory

    async def send_messages(self, messages: Sequence[PreparedEmail]) -> int:
        """Send or save a batch off the asyncio event loop."""
        ensure_mail_allowed(self._settings)
        if self._mode == OutlookMode.NONE:
            return 0
        if _is_render_runtime():
            raise EmailConfigurationError(
                "Desktop Outlook automation is disabled on the Render platform."
            )
        if not messages:
            return 0
        try:
            return await asyncio.to_thread(
                _dispatch_sync, list(messages), self._mode, self._app_factory
            )
        except (EmailConfigurationError, PartialDeliveryError, EmailTransportError):
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise EmailTransportError("Outlook send failed.") from exc


def validate_settings(settings: AppSettings) -> None:
    """Refuse hosted runtimes and a disabled Outlook mode."""
    if _is_render_runtime():
        raise EmailConfigurationError(
            "Desktop Outlook automation is disabled on the Render platform."
        )
    if settings.outlook_mode == OutlookMode.NONE:
        raise EmailConfigurationError("OUTLOOK_MODE must enable drafts or send.")
