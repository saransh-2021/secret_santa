"""Contracts for isolated email transport plugins."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from backend.constants import EmailDeliveryMode, EmailPluginName
from backend.settings import AppSettings

if TYPE_CHECKING:
    from backend.services.mailer import PreparedEmail


class EmailPlugin(ABC):
    """Send one batch through a single isolated email transport."""

    name: str
    label: str
    action_label: str
    delivery_mode: EmailDeliveryMode

    @abstractmethod
    async def send_messages(self, messages: Sequence[PreparedEmail]) -> int:
        """Send messages and return the acknowledged recipient count."""


@dataclass(frozen=True)
class EmailPluginSpec:
    """Registration metadata for one lazy-loaded email plugin."""

    name: EmailPluginName
    label: str
    action_label: str
    validate_settings: Callable[[AppSettings], None]
    build_plugin: Callable[..., EmailPlugin]


class OutlookMailItemProtocol(Protocol):
    """Typed surface used on an Outlook MailItem COM object."""

    To: str
    Subject: str
    Body: str
    HTMLBody: str

    def Save(self) -> None:  # noqa: N802
        """Save the item to Outlook Drafts."""

    def Send(self) -> None:  # noqa: N802
        """Send the item through Outlook."""


class OutlookApplicationProtocol(Protocol):
    """Typed surface used on an Outlook Application COM object."""

    def CreateItem(self, item_type: int) -> OutlookMailItemProtocol:  # noqa: N802
        """Create an Outlook item of the requested type."""


OutlookAppFactory = Callable[[], OutlookApplicationProtocol]


@dataclass(frozen=True)
class PortalEmailState:
    """Per-request email provider state exposed to portal routes."""

    plugin: EmailPlugin | None
    provider: str
    delivery_mode: EmailDeliveryMode
    provider_label: str
    provider_ready: bool
    provider_note: str | None = None
