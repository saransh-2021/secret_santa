"""Fixed values shared across the demo package."""

from __future__ import annotations

from pathlib import Path
from typing import Final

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
BRAND_ASSETS_RELATIVE_DIR: Final[Path] = Path("frontend") / "src" / "assets" / "brand"
BRAND_LOGO_VITE_MODULE: Final[str] = "src/assets/brand/secret-santa.svg"
WINDOWS_ICON_RELATIVE_PATH: Final[Path] = BRAND_ASSETS_RELATIVE_DIR / "secret-santa.ico"
