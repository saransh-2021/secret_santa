"""Public email transport contracts and registry helpers."""

from backend.email.exceptions import (
    EmailConfigurationError,
    EmailTransportError,
    PartialDeliveryError,
    SeedBlocksMailError,
)
from backend.email.interface import (
    EmailPlugin,
    EmailPluginSpec,
    OutlookAppFactory,
    OutlookApplicationProtocol,
    OutlookMailItemProtocol,
    PortalEmailState,
)
from backend.email.registry import (
    build_email_plugin,
    email_consumer_active,
    email_worker_active,
    load_email_plugin_spec,
    resolve_portal_email_state,
)

__all__ = [
    "EmailConfigurationError",
    "EmailPlugin",
    "EmailPluginSpec",
    "EmailTransportError",
    "OutlookAppFactory",
    "OutlookApplicationProtocol",
    "OutlookMailItemProtocol",
    "PartialDeliveryError",
    "PortalEmailState",
    "SeedBlocksMailError",
    "build_email_plugin",
    "email_consumer_active",
    "email_worker_active",
    "load_email_plugin_spec",
    "resolve_portal_email_state",
]
