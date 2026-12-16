"""Test suite for the Secret Santa platform."""

from collections.abc import Iterator
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
APP_DIR = TESTS_DIR.parent
PROJECT_ROOT = APP_DIR.parent
LEGACY_DIR = PROJECT_ROOT / "legacy"


def web_sources() -> Iterator[Path]:
    """Yield production Python files from both web packages, excluding this suite."""
    for root in (APP_DIR, LEGACY_DIR):
        assert root.is_dir(), root
        for source in sorted(root.rglob("*.py")):
            if not source.is_relative_to(TESTS_DIR):
                yield source
