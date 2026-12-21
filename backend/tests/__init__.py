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
    """Read one exported route table, including references to another route table."""
    source = module.read_text(encoding="utf-8")
    block = re.search(rf"^export const {name} = \{{\n(.*?)^\}}", source, re.M | re.S)
    assert block is not None, f"{name} not found in {module.name}"
    table: dict[str, str] = {}
    for line in block[1].splitlines():
        literal = re.fullmatch(r"\s+(\w+): '([^']*)',", line)
        reference = re.fullmatch(r"\s+(\w+): (\w+)\.(\w+),", line)
        if literal is not None:
            table[literal[1]] = literal[2]
            continue
        assert reference is not None, f"Unreadable {name} entry in {module.name}: {line}"
        referenced = browser_route_table(module, reference[2])
        table[reference[1]] = referenced[reference[3]]
    assert table, f"{name} in {module.name} has no routes"
    return table


def web_sources() -> Iterator[Path]:
    """Yield production Python files from the backend package, excluding this suite."""
    assert APP_DIR.is_dir(), APP_DIR
    for source in sorted(APP_DIR.rglob("*.py")):
        if not source.is_relative_to(TESTS_DIR):
            yield source
