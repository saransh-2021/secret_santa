"""Windows Classic Outlook email transport plugin."""

from backend.constants import EmailPluginName
from backend.email.interface import EmailPluginSpec
from backend.email.plugins.outlook.transport import OutlookEmailPlugin, validate_settings

PLUGIN_SPEC = EmailPluginSpec(
    name=EmailPluginName.OUTLOOK,
    label=OutlookEmailPlugin.label,
    action_label=OutlookEmailPlugin.action_label,
    validate_settings=validate_settings,
    build_plugin=OutlookEmailPlugin,
)

__all__ = ["PLUGIN_SPEC"]
