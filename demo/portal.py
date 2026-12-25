"""Discover and prepare the built React portal for the local demo server."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import quote

from backend.container import PageRoutes, spa_route_entries
from demo.constants import BRAND_LOGO_VITE_MODULE
from demo.support import KULHAD_FLOATING_LINK

_BUILD_MANIFEST = Path(".vite") / "manifest.json"
_ORGANIZER_MODULE = "src/features/organizer/organizer.jsx"
_SAFE_BUNDLE_FILE = re.compile(r"assets/[A-Za-z0-9._-]+\.js")
_SAFE_LOGO_FILE = re.compile(r"assets/[A-Za-z0-9._-]+\.svg")
_REQUIRED_FILES = (Path("index.html"), _BUILD_MANIFEST, Path("routes.json"))


@dataclass(frozen=True, slots=True)
class PortalAssets:
    """Built files, exact page routes and rendered SPA shells."""

    root: Path
    public_shell: str
    organizer_shell: str
    public_routes: frozenset[str]
    organizer_routes: frozenset[str]
    logo_url: str | None = None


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


def _manifest_asset_path(
    root: Path,
    manifest: dict[str, object],
    *,
    module_key: str,
    pattern: re.Pattern[str],
    description: str,
) -> str:
    """Return one safe, existing asset path from a Vite manifest entry."""
    module = manifest.get(module_key)
    asset: object = module.get("file") if isinstance(module, dict) else None
    if not isinstance(asset, str) or not pattern.fullmatch(asset):
        raise ValueError(f"The {description} path is not a plain asset file.")
    candidate = root / asset
    if candidate.is_symlink():
        raise ValueError(f"The {description} asset must not be a symlink.")
    if not candidate.is_file():
        raise ValueError(f"The {description} asset is missing from the portal build.")
    if not candidate.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"The {description} asset path escapes the portal build.")
    return asset


def _organizer_preload(root: Path, manifest: dict[str, object]) -> str:
    """Return the production organizer module preload tag."""
    bundle = _manifest_asset_path(
        root,
        manifest,
        module_key=_ORGANIZER_MODULE,
        pattern=_SAFE_BUNDLE_FILE,
        description="organizer bundle",
    )
    return f'<link rel="modulepreload" href="/{bundle}">'


def _logo_url(root: Path, manifest: dict[str, object]) -> str | None:
    """Return the validated built SVG logo path when present in the Vite manifest."""
    if BRAND_LOGO_VITE_MODULE not in manifest:
        return None
    asset = _manifest_asset_path(
        root,
        manifest,
        module_key=BRAND_LOGO_VITE_MODULE,
        pattern=_SAFE_LOGO_FILE,
        description="brand logo",
    )
    return f"/{asset}"


def inject_demo_shell_extras(page: str, *, extra_head: str = "") -> str:
    """Inject optional head tags and the passive support link into a demo shell."""
    with_head = page
    if extra_head:
        with_head = page.replace("</head>", f"    {extra_head}\n  </head>", 1)
    return with_head.replace("</body>", f"    {KULHAD_FLOATING_LINK}\n  </body>", 1)


def load_portal_assets(root: Path, *, admin_root: str) -> PortalAssets:
    """Load validated route lists and render both SPA shells in memory."""
    if not _is_complete_portal(root):
        raise ValueError("The portal root is incomplete.")
    routes = _read_routes(root)
    spa_route_entries(routes, admin_root)
    manifest = _read_object(root / _BUILD_MANIFEST)
    page = (root / "index.html").read_text(encoding="utf-8")
    organizer_tags = (
        f'<meta name="organizer-root" content="{quote(admin_root, safe="")}">\n'
        f"    {_organizer_preload(root, manifest)}"
    )
    return PortalAssets(
        root=root,
        public_shell=inject_demo_shell_extras(page),
        organizer_shell=inject_demo_shell_extras(page, extra_head=organizer_tags),
        public_routes=frozenset(routes["public"]),
        organizer_routes=frozenset(admin_root + suffix for suffix in routes["organizer"]),
        logo_url=_logo_url(root, manifest),
    )
