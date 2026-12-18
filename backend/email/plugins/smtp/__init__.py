"""Direct TLS SMTP email transport plugin."""

from backend.constants import EmailPluginName
from backend.email.interface import EmailPluginSpec
from backend.email.plugins.smtp.transport import SmtpEmailPlugin, validate_settings

PLUGIN_SPEC = EmailPluginSpec(
    name=EmailPluginName.SMTP,
    label=SmtpEmailPlugin.label,
    action_label=SmtpEmailPlugin.action_label,
    validate_settings=validate_settings,
    build_plugin=SmtpEmailPlugin,
)

__all__ = ["PLUGIN_SPEC"]
