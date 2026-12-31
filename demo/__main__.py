"""Launch the Secret Santa portal and demo controls on one loopback port."""

from __future__ import annotations

import argparse
import socket
import sys
import threading
import webbrowser
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn
from fastapi import FastAPI

if TYPE_CHECKING:
    from demo.session import SessionHooks

from demo.constants import (
    DEMO_LAUNCH_PREFIX,
    DEMO_PATH_PREFIX,
    DEMO_STOP_GUIDANCE,
    LOOPBACK_HOST,
    MAX_PORT,
    MIN_PORT,
    ScenarioCatalog,
)

_BROWSER_DELAY_SECONDS = 0.75


def create_demo_app(
    *,
    portal_root: Path | None = None,
    port: int = 0,
    scenario_id: str = "ready-to-unwrap",
    scenario_catalog: ScenarioCatalog = ScenarioCatalog.CLIENT,
    pbkdf2_iterations: int | None = None,
    hooks: SessionHooks | None = None,
    hooks_factory: Callable[[], SessionHooks] | None = None,
) -> FastAPI:
    """Create the demo app without eagerly loading its backend import cycle."""
    from demo.server import create_demo_app as server_create_demo_app

    return server_create_demo_app(
        portal_root=portal_root,
        port=port,
        scenario_id=scenario_id,
        scenario_catalog=scenario_catalog,
        pbkdf2_iterations=pbkdf2_iterations,
        hooks=hooks,
        hooks_factory=hooks_factory,
    )


def _reserve_port() -> int:
    """Ask the operating system for an available IPv4 loopback port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind((LOOPBACK_HOST, 0))
        host, port = candidate.getsockname()
        if host != LOOPBACK_HOST or not MIN_PORT <= int(port) <= MAX_PORT:
            raise RuntimeError("Unable to reserve an IPv4 loopback port.")
        return int(port)


def _running_from_source_checkout() -> bool:
    """Return whether this launcher is executing from an unpacked source checkout."""
    if getattr(sys, "frozen", False):
        return False
    return (Path(__file__).resolve().parents[1] / "pyproject.toml").is_file()


def _runtime_scenario_catalog() -> ScenarioCatalog:
    """Keep packaged demos compact while source checkouts expose the developer catalog."""
    if _running_from_source_checkout():
        return ScenarioCatalog.DEVELOPER
    return ScenarioCatalog.CLIENT


def main(argv: Sequence[str] | None = None) -> None:
    """Run one Uvicorn worker and optionally open the local control page."""
    parser = argparse.ArgumentParser(description="Run the offline Secret Santa demo.")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="start the server without opening a browser",
    )
    arguments = parser.parse_args(argv)
    port = _reserve_port()
    app = create_demo_app(port=port, scenario_catalog=_runtime_scenario_catalog())
    url = f"http://{LOOPBACK_HOST}:{port}{DEMO_PATH_PREFIX}"
    if not arguments.no_browser:
        timer = threading.Timer(_BROWSER_DELAY_SECONDS, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()
    print(f"{DEMO_LAUNCH_PREFIX}{url}", flush=True)
    print(DEMO_STOP_GUIDANCE, flush=True)
    uvicorn.run(app, host=LOOPBACK_HOST, port=port, workers=1, log_level="warning")


if __name__ == "__main__":
    main()
