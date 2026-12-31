"""Fixed values shared across the demo package."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Final


class ScenarioCatalog(StrEnum):
    """Available scenario scope for one packaged or source demo process."""

    CLIENT = "client"
    DEVELOPER = "developer"


LOOPBACK_HOST: Final[str] = "127.0.0.1"
MIN_PORT: Final[int] = 1
MAX_PORT: Final[int] = 65_535
DEMO_PATH_PREFIX: Final[str] = "/__demo"
DEMO_SESSION_API_PATH: Final[str] = f"{DEMO_PATH_PREFIX}/api/session"
DEMO_SCENARIOS_API_PATH: Final[str] = f"{DEMO_PATH_PREFIX}/api/scenarios"
DEMO_RESET_PATH: Final[str] = f"{DEMO_PATH_PREFIX}/reset"
DEMO_SAMPLE_PATH: Final[str] = f"{DEMO_PATH_PREFIX}/sample.xlsx"
DEMO_INBOX_PATH: Final[str] = f"{DEMO_PATH_PREFIX}/inbox"
DEMO_LAUNCH_PREFIX: Final[str] = "Secret Santa demo: "
DEMO_STOP_GUIDANCE: Final[str] = "Keep this window open. Press Ctrl+C to stop the demo."
DEFAULT_SCENARIO: Final[str] = "ready-to-unwrap"
CLIENT_SCENARIO_IDS: Final[tuple[str, ...]] = (
    "spreadsheet-import",
    "draw-ready",
    "adjust-pairings",
    "invitation-emails-delivered",
    "pin-recovery-email-ready",
    "ready-to-unwrap",
    "return-visit",
    "unwrap-reminders",
    "manual-direct-reveal",
    "dispatch-emails-delivered",
    "dispatch-progress",
    "receipt-emails-delivered",
    "combined-check-in-ready",
    "all-gifts-received",
    "reveal-day",
)
SCENARIO_MODULES: Final[tuple[str, ...]] = (
    "demo.scenarios.registration",
    "demo.scenarios.draw_setup",
    "demo.scenarios.invitations",
    "demo.scenarios.unwrap",
    "demo.scenarios.follow_up",
    "demo.scenarios.dispatch",
    "demo.scenarios.receipt",
    "demo.scenarios.email_queue",
    "demo.scenarios.event_close",
)
BRAND_ASSETS_RELATIVE_DIR: Final[Path] = Path("frontend") / "src" / "assets" / "brand"
BRAND_LOGO_VITE_MODULE: Final[str] = "src/assets/brand/secret-santa.svg"
WINDOWS_ICON_RELATIVE_PATH: Final[Path] = BRAND_ASSETS_RELATIVE_DIR / "secret-santa.ico"
