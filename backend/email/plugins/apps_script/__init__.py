"""Google Apps Script email transport plugin."""

from backend.constants import EmailPluginName
from backend.email.interface import EmailPluginSpec
from backend.email.plugins.apps_script.transport import (
    AppsScriptEmailPlugin,
    validate_settings,
)

PLUGIN_SPEC = EmailPluginSpec(
    name=EmailPluginName.APPS_SCRIPT,
    label=AppsScriptEmailPlugin.label,
    action_label=AppsScriptEmailPlugin.action_label,
    validate_settings=validate_settings,
    build_plugin=AppsScriptEmailPlugin,
)

__all__ = ["PLUGIN_SPEC"]
