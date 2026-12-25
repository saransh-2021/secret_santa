"""Discover and prepare the built React portal for the local demo server."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import quote

from backend.container import PageRoutes, spa_route_entries

_BUILD_MANIFEST = Path(".vite") / "manifest.json"
_ORGANIZER_MODULE = "src/features/organizer/organizer.jsx"
_SAFE_BUNDLE_FILE = re.compile(r"assets/[A-Za-z0-9._-]+\.js")
_REQUIRED_FILES = (Path("index.html"), _BUILD_MANIFEST, Path("routes.json"))
KULHAD_URL = "https://kulhad.co/saransh"
KULHAD_BUTTON_LINK = (
    f'<a href="{KULHAD_URL}" target="_blank" rel="noopener noreferrer" '
    'aria-label="Support this project on Kulhad" '
    'style="position:fixed;right:20px;bottom:20px;z-index:1000;'
    "padding:10px 14px;border-radius:8px;background:#8E3414;color:#fff;"
    "font:600 14px/1.2 sans-serif;text-decoration:none;box-shadow:0 2px 10px "
    'rgba(0,0,0,.18)">Buy me a kulhad</a>'
)


@dataclass(frozen=True, slots=True)
class PortalAssets:
    """Built files, exact page routes and rendered SPA shells."""

    root: Path
    public_shell: str
    organizer_shell: str
    public_routes: frozenset[str]
    organizer_routes: frozenset[str]


def _is_complete_portal(root: Path) -> bool:
    """Return whether a candidate has every file the offline launcher serves."""
    return (
        all((root / relative).is_file() for relative in _REQUIRED_FILES)
        and (root / "assets").is_dir()
    )


def discover_portal_root(*, packaged: Path | None = None, developer: Path | None = None) -> Path:
    """Prefer bundled release assets, then use a developer build beside the package."""
    demo_root = Path(__file__).resolve().parent
    project_root = demo_root.parent
    packaged_root = packaged or demo_root / "_portal"
    developer_root = developer or project_root / "frontend" / "dist"
    for candidate in (packaged_root, developer_root):
        if _is_complete_portal(candidate):
            return candidate
    raise SystemExit(
        "Portal build missing. Run `npm --prefix frontend ci && "
        "npm --prefix frontend run build` before launching."
    )


def _read_object(path: Path) -> dict[str, object]:
    """Read one JSON object and reject non-object payloads."""
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"{path.name} must contain a JSON object.")
    return cast(dict[str, object], value)


def _read_routes(root: Path) -> PageRoutes:
    """Validate and type the public and organizer route lists."""
    value = _read_object(root / "routes.json")
    public = value.get("public")
    organizer = value.get("organizer")
    if (
        not isinstance(public, list)
        or not isinstance(organizer, list)
        or not all(isinstance(path, str) for path in public)
        or not all(isinstance(path, str) for path in organizer)
    ):
        raise ValueError("routes.json must contain string lists named public and organizer.")
    return {"public": cast(list[str], public), "organizer": cast(list[str], organizer)}


def _organizer_preload(root: Path) -> str:
    """Return the production organizer module preload tag."""
    manifest = _read_object(root / _BUILD_MANIFEST)
    module = manifest.get(_ORGANIZER_MODULE)
    bundle: object = module.get("file") if isinstance(module, dict) else None
    if not isinstance(bundle, str) or not _SAFE_BUNDLE_FILE.fullmatch(bundle):
        raise ValueError("The organizer bundle path is not a plain asset file.")
    return f'<link rel="modulepreload" href="/{bundle}">'


def inject_kulhad_button(page: str, *, extra_head: str = "") -> str:
    """Inject a passive support link and optional tags into a demo HTML shell."""
    with_head = page
    if extra_head:
        with_head = page.replace("</head>", f"    {extra_head}\n  </head>", 1)
    return with_head.replace("</body>", f"    {KULHAD_BUTTON_LINK}\n  </body>", 1)


def load_portal_assets(root: Path, *, admin_root: str) -> PortalAssets:
    """Load validated route lists and render both SPA shells in memory."""
    if not _is_complete_portal(root):
        raise ValueError("The portal root is incomplete.")
    routes = _read_routes(root)
    spa_route_entries(routes, admin_root)
    page = (root / "index.html").read_text(encoding="utf-8")
    organizer_tags = (
        f'<meta name="organizer-root" content="{quote(admin_root, safe="")}">\n'
        f"    {_organizer_preload(root)}"
    )
    return PortalAssets(
        root=root,
        public_shell=inject_kulhad_button(page),
        organizer_shell=inject_kulhad_button(page, extra_head=organizer_tags),
        public_routes=frozenset(routes["public"]),
        organizer_routes=frozenset(admin_root + suffix for suffix in routes["organizer"]),
    )
