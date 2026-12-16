"""Test suite for the Secret Santa platform."""

from collections.abc import Iterator
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
APP_DIR = TESTS_DIR.parent
PROJECT_ROOT = APP_DIR.parent


def web_sources() -> Iterator[Path]:
    """Yield production Python files from the backend package, excluding this suite."""
    assert APP_DIR.is_dir(), APP_DIR
    for source in sorted(APP_DIR.rglob("*.py")):
        if not source.is_relative_to(TESTS_DIR):
            yield source
