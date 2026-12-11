"""Shared Jinja2 template renderer with strict HTML autoescaping."""

from __future__ import annotations

from pathlib import Path

from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.constants import BRAND_CREAM, BRAND_CRIMSON, BRAND_FOREST, BRAND_GOLD

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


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
        }
    )
    return Jinja2Templates(env=env)
