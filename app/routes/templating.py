"""Shared Jinja2 template renderer with strict HTML autoescaping."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.constants import (
    BRAND_CREAM,
    BRAND_CRIMSON,
    BRAND_FOREST,
    BRAND_GOLD,
    DISPATCH_NO_BACKGROUND,
    DISPATCH_YES_BACKGROUND,
    DispatchAnswer,
    EmailCampaignKind,
    EmailDeliveryMode,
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
            "brand_cream": BRAND_CREAM,
            "brand_forest": BRAND_FOREST,
            "brand_gold": BRAND_GOLD,
            "dispatch_yes_background": DISPATCH_YES_BACKGROUND,
            "dispatch_no_background": DISPATCH_NO_BACKGROUND,
            "DispatchAnswer": DispatchAnswer,
            "EmailCampaignKind": EmailCampaignKind,
            "EmailDeliveryMode": EmailDeliveryMode,
        }
    )
    env.filters["activity_utc"] = format_activity_utc
    return Jinja2Templates(env=env)
