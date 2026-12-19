"""Render the single-container proxy configuration from runtime settings."""

import json
import os
import re
import sys
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

from backend.constants import (
    ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
    ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
    ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
    ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    API_PREFIX,
    RENDER_EXTERNAL_URL_ENV,
    ROUTE_HEALTH,
    ROUTE_PING,
    SECURITY_RESPONSE_HEADERS,
)
from backend.database import DatabaseConfigurationError, validate_plugin_settings
from backend.settings import get_settings

_CONFIG_DIR = Path("/opt/portal")
_STATIC_DIR = Path("/srv/portal")
_BUILD_MANIFEST = Path(".vite") / "manifest.json"
_ORGANIZER_MODULE = "src/features/organizer/organizer.jsx"
_SAFE_ADMIN_ROOT = re.compile(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*")
_SAFE_BUNDLE_FILE = re.compile(r"assets/[A-Za-z0-9._-]+\.js")


class PageRoutes(TypedDict):
    """The public and organizer page paths the single-page app serves."""

    public: list[str]
    organizer: list[str]


def spa_route_entries(routes: PageRoutes, admin_root: str) -> str:
    """Allow only exact, read-only SPA page URLs; never fall back for writes or APIs."""
    segments = admin_root.split("/")[1:]
    if (
        not _SAFE_ADMIN_ROOT.fullmatch(admin_root)
        or {".", ".."}.intersection(segments)
        or segments[0] == "assets"
        or admin_root in routes["public"]
    ):
        raise ValueError("ADMIN_SECRET_PATH is not a valid container page prefix.")
    public_pages = [(path, "/public.html") for path in routes["public"]]
    organizer_pages = [(admin_root + suffix, "/organizer.html") for suffix in routes["organizer"]]
    return "\n".join(
        f"        ~^(?:GET|HEAD):{re.escape(path)}$ {shell};"
        for path, shell in (*public_pages, *organizer_pages)
    )


def _backend_route_entries(admin_root: str) -> str:
    """Build the Nginx map lines for paths that must go to the backend."""
    exact_paths = [
        ROUTE_HEALTH,
        ROUTE_PING,
        *(
            admin_root + suffix
            for suffix in (
                ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
                ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
                ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
                ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
                ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED,
                ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
            )
        ),
    ]
    patterns = [f"{re.escape(path)}$" for path in exact_paths]
    patterns.extend(
        f"{re.escape(prefix)}(?:/|$)" for prefix in (API_PREFIX, admin_root + API_PREFIX)
    )
    return "\n".join(f"        ~^{pattern} 1;" for pattern in patterns)


def _organizer_preload() -> str:
    """Return a tag that downloads the organizer code alongside the main bundle."""
    manifest = json.loads((_STATIC_DIR / _BUILD_MANIFEST).read_text(encoding="utf-8"))
    try:
        bundle = manifest[_ORGANIZER_MODULE]["file"]
    except (KeyError, TypeError):
        raise ValueError("The build manifest has no organizer bundle.") from None
    if not isinstance(bundle, str) or not _SAFE_BUNDLE_FILE.fullmatch(bundle):
        raise ValueError("The organizer bundle path is not a plain asset file.")
    return f'<link rel="modulepreload" href="/{bundle}">'


def _write_spa_shells(runtime_dir: Path, admin_root: str) -> str:
    """Write the public and organizer page shells and return the Nginx page route lines."""
    routes: PageRoutes = json.loads((_CONFIG_DIR / "routes.json").read_text(encoding="utf-8"))
    entries = spa_route_entries(routes, admin_root)
    page = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
    organizer_tags = (
        f'<meta name="organizer-root" content="{quote(admin_root, safe="")}">\n'
        f"    {_organizer_preload()}"
    )
    (runtime_dir / "public.html").write_text(page, encoding="utf-8")
    (runtime_dir / "organizer.html").write_text(
        page.replace("</head>", f"    {organizer_tags}\n  </head>", 1), encoding="utf-8"
    )
    return entries


def main() -> None:
    """Prepare private runtime files before starting Nginx and Uvicorn."""
    directory, public_port, backend_port = sys.argv[1:]
    runtime_dir = Path(directory)
    settings = get_settings()
    try:
        validate_plugin_settings(settings)
    except DatabaseConfigurationError as exc:
        raise SystemExit(str(exc)) from None
    admin_root = settings.admin_secret_path
    try:
        entries = _write_spa_shells(runtime_dir, admin_root)
    except ValueError:
        raise SystemExit("Unable to configure the React page routes.") from None

    render_url = os.environ.get(RENDER_EXTERNAL_URL_ENV, "")
    scheme = "https" if render_url.startswith("https://") else "$scheme"
    replacements = {
        "__PUBLIC_PORT__": public_port,
        "__BACKEND_PORT__": backend_port,
        "__RUNTIME_DIR__": runtime_dir.as_posix(),
        "__FORWARDED_SCHEME__": scheme,
        "__SPA_ROUTES__": entries,
        "__BACKEND_ROUTES__": _backend_route_entries(admin_root),
        "__SPA_HEADERS__": "\n".join(
            f'            add_header {name} "{value}" always;'
            for name, value in SECURITY_RESPONSE_HEADERS.items()
        ),
    }
    config = (_CONFIG_DIR / "nginx.conf.template").read_text(encoding="utf-8")
    config = re.sub(r"__[A-Z_]+__", lambda match: replacements[match[0]], config)
    (runtime_dir / "nginx.conf").write_text(config, encoding="utf-8")


if __name__ == "__main__":
    main()
