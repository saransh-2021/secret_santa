"""Test suite for the Secret Santa platform."""

import re
from collections.abc import Iterator
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
APP_DIR = TESTS_DIR.parent
PROJECT_ROOT = APP_DIR.parent
PUBLIC_ROUTES_JS = PROJECT_ROOT / "frontend" / "src" / "app" / "router.js"
ORGANIZER_ROUTES_JS = PROJECT_ROOT / "frontend" / "src" / "features" / "organizer" / "routes.js"
API_CLIENT_JS = PROJECT_ROOT / "frontend" / "src" / "shared" / "api" / "client.js"


def browser_route_table(module: Path, name: str) -> dict[str, str]:
    """Read one exported route table, such as `routes` or `pages`, from a frontend module."""
    block = re.search(
        rf"^export const {name} = \{{\n(.*?)^\}}", module.read_text(encoding="utf-8"), re.M | re.S
    )
    assert block is not None, f"{name} not found in {module.name}"
    table = dict(re.findall(r"^\s+(\w+): '([^']*)',$", block[1], re.M))
    assert table, f"{name} in {module.name} has no routes"
    assert len(table) == len(block[1].splitlines()), f"Unreadable {name} entry in {module.name}"
    return table


def web_sources() -> Iterator[Path]:
    """Yield production Python files from the backend package, excluding this suite."""
    assert APP_DIR.is_dir(), APP_DIR
    for source in sorted(APP_DIR.rglob("*.py")):
        if not source.is_relative_to(TESTS_DIR):
            yield source
