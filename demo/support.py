"""Single source of truth for optional project-support links."""

from __future__ import annotations

import urllib.parse
from typing import Final

KULHAD_URL: Final[str] = "https://kulhad.co/saransh"
KULHAD_LABEL: Final[str] = "Buy me a kulhad"
KULHAD_BUTTON_COLOR: Final[str] = "#8E3414"
KULHAD_BUTTON_URL: Final[str] = (
    "https://kulhad.co/api/button.png?text="
    f"{urllib.parse.quote(KULHAD_LABEL, safe='')}&amp;color="
    f"{urllib.parse.quote(KULHAD_BUTTON_COLOR, safe='')}"
)
KULHAD_NEW_TAB_ATTRIBUTES: Final[str] = 'target="_blank" rel="noopener noreferrer"'
KULHAD_FLOATING_LINK: Final[str] = (
    f'<a href="{KULHAD_URL}" {KULHAD_NEW_TAB_ATTRIBUTES} '
    'aria-label="Support this project on Kulhad" '
    'style="position:fixed;right:20px;bottom:20px;z-index:1000;'
    f"padding:10px 14px;border-radius:8px;background:{KULHAD_BUTTON_COLOR};color:#fff;"
    "font:600 14px/1.2 sans-serif;text-decoration:none;box-shadow:0 2px 10px "
    f'rgba(0,0,0,.18)">{KULHAD_LABEL}</a>'
)
KULHAD_RELEASE_LINK: Final[str] = (
    '<p align="left">'
    f'<a href="{KULHAD_URL}" {KULHAD_NEW_TAB_ATTRIBUTES}>'
    f'<img src="{KULHAD_BUTTON_URL}" alt="{KULHAD_LABEL}" height="44">'
    "</a>"
    "</p>"
)
