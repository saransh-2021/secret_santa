"""Contracts shared by every supported email transport plugin."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import cast
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.constants import (
    EmailDeliveryMode,
    EmailPluginName,
    EmailWorkerPlugin,
    OutlookMode,
)
from backend.email import (
    EmailConfigurationError,
    EmailTransportError,
    PartialDeliveryError,
    SeedBlocksMailError,
    build_email_plugin,
    resolve_portal_email_state,
)
from backend.models.domain import EnvironmentSettings
from backend.services.mailer import PreparedEmail
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryEmailPlugin


class _MailItem:
    """Minimal Outlook MailItem fake recording configured content and actions."""

    def __init__(self) -> None:
        """Start with empty message fields and no recorded action."""
        self.To = ""
        self.Subject = ""
        self.Body = ""
        self.HTMLBody = ""
        self.saved = False
        self.sent = False

    def Save(self) -> None:  # noqa: N802
        """Record a draft save."""
        self.saved = True

    def Send(self) -> None:  # noqa: N802
        """Record an outbound send."""
        self.sent = True


class _OutlookApplication:
    """Minimal Outlook Application fake returning one MailItem per message."""

    def __init__(self) -> None:
        """Start with an empty item list."""
        self.items: list[_MailItem] = []

    def CreateItem(self, _item_type: int) -> _MailItem:  # noqa: N802
        """Create and retain a mail item."""
        item = _MailItem()
        self.items.append(item)
        return item


def _settings(**overrides: object) -> AppSettings:
    """Build transport settings without reading process configuration."""
    values: dict[str, object] = {
        "app_env": "test",
        "admin_pin": "A" * 16,
        "admin_session_secret": "s" * 32,
        "master_encryption_key": "m" * 48,
        "google_script_webhook_url": "https://script.google.com/macros/s/test/exec",
        "google_script_secret": "webhook-secret-value",
    }
    values.update(overrides)
    return AppSettings(**values)


def _messages() -> list[PreparedEmail]:
    """Return a small, deterministic batch for contract checks."""
    return [
        PreparedEmail(
            to=f"johndoe{index}@example.com",
            subject=f"Subject {index}",
            plain_body=f"Plain {index}",
            html_body=f"<p>HTML {index}</p>",
        )
        for index in range(3)
    ]


async def test_in_memory_plugin_contract_tracks_complete_and_partial_batches() -> None:
    """The in-memory test plugin exposes complete and partial delivery results."""
    complete = InMemoryEmailPlugin()
    assert complete.name == "memory"
    assert complete.delivery_mode == EmailDeliveryMode.WEBHOOK
    assert await complete.send_messages(_messages()) == 3
    assert len(complete.sent_batches) == 1

    partial = InMemoryEmailPlugin(failed_indexes=[1])
    with pytest.raises(PartialDeliveryError) as error:
        await partial.send_messages(_messages())
    assert error.value.sent == 2
    assert error.value.failed_indexes == frozenset({1})


@pytest.mark.parametrize(
    "overrides",
    [
        {"google_script_webhook_url": ""},
        {"google_script_secret": ""},
    ],
)
def test_registry_fails_closed_for_partial_apps_script_configuration(
    overrides: dict[str, object],
) -> None:
    """The registry rejects either half of webhook configuration instead of falling through."""
    with pytest.raises(EmailConfigurationError, match="both be configured"):
        build_email_plugin(EmailPluginName.APPS_SCRIPT, _settings(**overrides))


def test_portal_state_routes_apps_script_then_active_or_inactive_worker() -> None:
    """Runtime settings select immediate relay or durable active/offline queue routing."""
    active = _settings(google_script_webhook_url="", google_script_secret="")
    active.apply_environment_settings(
        EnvironmentSettings.from_app_settings(active).model_copy(
            update={
                "email_worker_plugin": EmailWorkerPlugin.SMTP,
                "email_worker_checked_at": datetime.now(UTC),
                "email_worker_poll_seconds": 20,
            }
        )
    )
    queued = resolve_portal_email_state(active)
    assert queued.delivery_mode == EmailDeliveryMode.QUEUE
    assert queued.provider_ready is True
    assert queued.provider_label == "Queue for active worker (SMTP)"

    active.apply_environment_settings(
        EnvironmentSettings.from_app_settings(active).model_copy(
            update={
                "email_worker_plugin": EmailWorkerPlugin.SMTP,
                "email_worker_checked_at": datetime.now(UTC) - timedelta(minutes=10),
                "email_worker_poll_seconds": 20,
            }
        )
    )
    inactive = resolve_portal_email_state(active)
    assert inactive.delivery_mode == EmailDeliveryMode.QUEUE
    assert inactive.provider_ready is True
    assert inactive.provider_label == "Queue for SMTP worker (offline)"
    assert "remain queued" in (inactive.provider_note or "").lower()

    unregistered = _settings(google_script_webhook_url="", google_script_secret="")
    waiting = resolve_portal_email_state(unregistered)
    assert waiting.delivery_mode == EmailDeliveryMode.QUEUE
    assert waiting.provider_ready is True
    assert waiting.provider_label == "Email queue (waiting for consumer)"
    assert "remain queued" in (waiting.provider_note or "").lower()

    relay = resolve_portal_email_state(_settings())
    assert relay.delivery_mode == EmailDeliveryMode.QUEUE
    assert relay.plugin is None
    assert relay.provider_ready is True

    partial = _settings(google_script_secret="")
    failed = resolve_portal_email_state(partial)
    assert failed.delivery_mode == EmailDeliveryMode.QUEUE
    assert failed.provider_ready is True


def test_registry_loads_only_the_requested_plugin() -> None:
    """Building Apps Script never imports Outlook, and the reverse is also true."""
    apps_prefix = "backend.email.plugins.apps_script"
    outlook_prefix = "backend.email.plugins.outlook"
    for module_name in tuple(sys.modules):
        if module_name.startswith(outlook_prefix):
            sys.modules.pop(module_name)
    build_email_plugin(EmailPluginName.APPS_SCRIPT, _settings())
    assert not any(name.startswith(outlook_prefix) for name in sys.modules)

    for module_name in tuple(sys.modules):
        if module_name.startswith(apps_prefix):
            sys.modules.pop(module_name)
    build_email_plugin(EmailPluginName.OUTLOOK, _settings(outlook_mode=OutlookMode.DRAFTS))
    assert not any(name.startswith(apps_prefix) for name in sys.modules)


async def test_apps_script_plugin_honors_delivery_contract() -> None:
    """Apps Script serializes batches and reports partial per-message failures."""
    observed: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Capture the relay request and return a two-of-three partial result."""
        payload = json.loads(request.content)
        observed.append(payload)
        return httpx.Response(
            HTTPStatus.OK,
            json={"ok": True, "sent_count": 2, "failed_indexes": [1]},
        )

    plugin = build_email_plugin(EmailPluginName.APPS_SCRIPT, _settings())
    object.__setattr__(
        plugin,
        "_transport",
        cast(httpx.AsyncBaseTransport, httpx.MockTransport(respond)),
    )
    assert plugin.name == EmailPluginName.APPS_SCRIPT
    assert plugin.action_label == "Send via Apps Script"
    with pytest.raises(PartialDeliveryError) as error:
        await plugin.send_messages(_messages())
    assert error.value.failed_indexes == frozenset({1})
    assert len(observed) == 1
    assert len(cast(list[object], observed[0]["messages"])) == 3


async def test_apps_script_plugin_translates_runtime_error_and_is_monkeypatchable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mailer RuntimeError becomes a transport error through the patched helper path."""
    failure = RuntimeError("provider detail")
    dispatch = AsyncMock(side_effect=failure)
    monkeypatch.setattr(
        "backend.services.mailer.dispatch_messages_via_google_script",
        dispatch,
    )
    plugin = build_email_plugin(EmailPluginName.APPS_SCRIPT, _settings())

    with pytest.raises(EmailTransportError) as raised:
        await plugin.send_messages(_messages())

    dispatch.assert_awaited_once()
    assert raised.value.__cause__ is failure
    assert "provider detail" not in str(raised.value)


async def test_apps_script_plugin_preserves_partial_delivery_error_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plugin returns a partial failure unchanged for campaign accounting callers."""
    failure = PartialDeliveryError(3, [1])
    dispatch = AsyncMock(side_effect=failure)
    monkeypatch.setattr(
        "backend.services.mailer.dispatch_messages_via_google_script",
        dispatch,
    )
    plugin = build_email_plugin(EmailPluginName.APPS_SCRIPT, _settings())

    with pytest.raises(PartialDeliveryError) as raised:
        await plugin.send_messages(_messages())

    dispatch.assert_awaited_once()
    assert raised.value is failure


async def test_outlook_plugin_honors_send_and_draft_modes() -> None:
    """Outlook sends or saves every prepared message through an isolated COM factory."""
    sent_app = _OutlookApplication()
    sender = build_email_plugin(EmailPluginName.OUTLOOK, _settings(outlook_mode=OutlookMode.SEND))
    object.__setattr__(sender, "_app_factory", lambda: sent_app)
    assert sender.name == EmailPluginName.OUTLOOK
    assert sender.action_label == "Send via Outlook"
    assert await sender.send_messages(_messages()) == 3
    assert all(item.sent and not item.saved for item in sent_app.items)

    draft_app = _OutlookApplication()
    drafter = build_email_plugin(
        EmailPluginName.OUTLOOK, _settings(outlook_mode=OutlookMode.DRAFTS)
    )
    object.__setattr__(drafter, "_app_factory", lambda: draft_app)
    assert await drafter.send_messages(_messages()) == 3
    assert all(item.saved and not item.sent for item in draft_app.items)


async def test_plugins_block_seeded_sends_before_transport_use() -> None:
    """Seeded draws cannot reach Apps Script or Outlook transports."""
    settings = _settings(deterministic_seed=2026)
    calls = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        """Fail the test if Apps Script was reached."""
        nonlocal calls
        calls += 1
        return httpx.Response(HTTPStatus.OK, json={"ok": True, "sent_count": 0})

    plugin = build_email_plugin(EmailPluginName.APPS_SCRIPT, settings)
    object.__setattr__(plugin, "_transport", httpx.MockTransport(respond))
    with pytest.raises(SeedBlocksMailError):
        await plugin.send_messages(_messages())
    assert calls == 0

    outlook = build_email_plugin(
        EmailPluginName.OUTLOOK, settings.model_copy(update={"outlook_mode": OutlookMode.SEND})
    )
    object.__setattr__(outlook, "_app_factory", lambda: _OutlookApplication())
    with pytest.raises(SeedBlocksMailError):
        await outlook.send_messages(_messages())


async def test_plugins_redact_transport_failures() -> None:
    """Provider errors never expose relay or COM exception text at the boundary."""
    sensitive = "participant@example.com provider banner"

    def respond(_request: httpx.Request) -> httpx.Response:
        """Return a provider response containing sensitive banner-like detail."""
        return httpx.Response(HTTPStatus.BAD_GATEWAY, text=sensitive)

    apps_plugin = build_email_plugin(EmailPluginName.APPS_SCRIPT, _settings())
    object.__setattr__(apps_plugin, "_transport", httpx.MockTransport(respond))
    with pytest.raises(EmailTransportError) as apps_error:
        await apps_plugin.send_messages(_messages())
    assert sensitive not in str(apps_error.value)

    class _BrokenApplication:
        """Simulate an Outlook application that fails during item creation."""

        def CreateItem(self, _item_type: int) -> _MailItem:  # noqa: N802
            """Raise an implementation-specific automation error."""
            raise RuntimeError("participant@example.com COM banner")

    plugin = build_email_plugin(EmailPluginName.OUTLOOK, _settings(outlook_mode=OutlookMode.SEND))
    object.__setattr__(plugin, "_app_factory", lambda: _BrokenApplication())
    with pytest.raises(EmailTransportError, match=r"Outlook send failed") as error:
        await plugin.send_messages(_messages())
    assert "participant@example.com" not in str(error.value)
    assert "COM banner" not in str(error.value)
