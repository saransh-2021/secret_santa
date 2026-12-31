"""Shared helpers for tests that mount the built demo portal."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from demo.constants import BRAND_LOGO_VITE_MODULE


def write_portal(
    root: Path,
    *,
    public_routes: Sequence[str],
    organizer_routes: Sequence[str],
    include_brand_logo: bool = False,
) -> None:
    """Write one minimal complete portal fixture with explicit route ownership."""
    (root / ".vite").mkdir(parents=True)
    (root / "assets").mkdir()
    page = "<!doctype html><html><head><title>Portal</title></head><body>Portal</body></html>"
    (root / "index.html").write_text(page, encoding="utf-8")
    manifest: dict[str, object] = {
        "src/features/organizer/organizer.jsx": {"file": "assets/organizer-a1.js"}
    }
    if include_brand_logo:
        manifest[BRAND_LOGO_VITE_MODULE] = {"file": "assets/secret-santa-a1.svg"}
        (root / "assets" / "secret-santa-a1.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8"
        )
    (root / ".vite" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "assets" / "app.js").write_text("export {};", encoding="utf-8")
    (root / "assets" / "organizer-a1.js").write_text("export {};", encoding="utf-8")
    (root / "routes.json").write_text(
        json.dumps(
            {
                "public": list(public_routes),
                "organizer": list(organizer_routes),
            }
        ),
        encoding="utf-8",
    )
