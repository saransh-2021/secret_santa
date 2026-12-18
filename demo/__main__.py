"""Launch the Secret Santa portal and demo controls on one loopback port."""

from __future__ import annotations

import argparse
import socket
import threading
import webbrowser
from collections.abc import Sequence

import uvicorn

from demo.server import create_demo_app

_BROWSER_DELAY_SECONDS = 0.75


def _reserve_port() -> int:
    """Ask the operating system for an available IPv4 loopback port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        host, port = candidate.getsockname()
        if host != "127.0.0.1":
            raise RuntimeError("Unable to reserve an IPv4 loopback port.")
        return int(port)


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
    app = create_demo_app(port=port)
    url = f"http://127.0.0.1:{port}/__demo/"
    if not arguments.no_browser:
        timer = threading.Timer(_BROWSER_DELAY_SECONDS, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()
    print(f"Secret Santa demo: {url}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, workers=1, log_level="warning")


if __name__ == "__main__":
    main()
