"""Shared Jinja2 template renderer with strict HTML autoescaping."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape

from backend.constants import (
    BRAND_CREAM,
    BRAND_CRIMSON,
    BRAND_CRIMSON_DARK,
    BRAND_FOREST,
    BRAND_GOLD,
    DISPATCH_BUTTON_TEXT,
    DISPATCH_NO_BACKGROUND,
    DISPATCH_YES_BACKGROUND,
    MAX_ADMIN_PIN_INPUT_LENGTH,
    MAX_CREDENTIAL_INPUT_LENGTH,
    ROUTE_INDEX,
    ROUTE_REGISTER,
    ROUTE_REVEAL,
    TOTP_DIGITS,
    DispatchAnswer,
    EmailCampaignKind,
    EmailDeliveryMode,
    ParticipantText,
    RegistrationAction,
    ResetScope,
)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


def format_activity_utc(value: str | None) -> str:
    """Format an aware activity timestamp in UTC, preserving invalid values for inspection."""
    if not value:
        return "—"
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return value
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        return value
    timestamp = timestamp.astimezone(UTC)
    return f"{timestamp:%a}, {timestamp.day} {timestamp:%b, %Y} at {timestamp:%H:%M}"


def create_jinja_templates() -> Jinja2Templates:
    """Build Jinja2Templates instance with mandatory HTML/XML autoescaping."""
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.globals.update(
        {
            "brand_crimson": BRAND_CRIMSON,
            "brand_crimson_dark": BRAND_CRIMSON_DARK,
            "brand_cream": BRAND_CREAM,
            "brand_forest": BRAND_FOREST,
            "brand_gold": BRAND_GOLD,
            "dispatch_yes_background": DISPATCH_YES_BACKGROUND,
            "dispatch_no_background": DISPATCH_NO_BACKGROUND,
            "dispatch_button_text": DISPATCH_BUTTON_TEXT,
            "index_url": ROUTE_INDEX,
            "register_url": ROUTE_REGISTER,
            "reveal_url": ROUTE_REVEAL,
            "max_credential_length": MAX_CREDENTIAL_INPUT_LENGTH,
            "max_admin_pin_length": MAX_ADMIN_PIN_INPUT_LENGTH,
            "totp_digits": TOTP_DIGITS,
            "RegistrationAction": RegistrationAction,
            "ResetScope": ResetScope,
            "DispatchAnswer": DispatchAnswer,
            "ParticipantText": ParticipantText,
            "EmailCampaignKind": EmailCampaignKind,
            "EmailDeliveryMode": EmailDeliveryMode,
        }
    )
    env.filters["activity_utc"] = format_activity_utc
    return Jinja2Templates(env=env)
