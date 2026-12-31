"""Discover and prepare the built React portal for the local demo server."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast
from urllib.parse import quote

from backend.container import PageRoutes, spa_route_entries
from demo.constants import (
    BRAND_LOGO_VITE_MODULE,
    DEMO_INBOX_PATH,
    DEMO_RESET_PATH,
    DEMO_SAMPLE_PATH,
    DEMO_SESSION_API_PATH,
)
from demo.scenarios import list_scenarios
from demo.support import KULHAD_FLOATING_LINK

if TYPE_CHECKING:
    from demo.session import DemoHelperCard, DemoSession, SessionPayload

_BUILD_MANIFEST = Path(".vite") / "manifest.json"
_ORGANIZER_MODULE = "src/features/organizer/organizer.jsx"
_SAFE_BUNDLE_FILE = re.compile(r"assets/[A-Za-z0-9._-]+\.js")
_SAFE_LOGO_FILE = re.compile(r"assets/[A-Za-z0-9._-]+\.svg")
_CONTROL_TEMPLATE = Path(__file__).with_name("web") / "control.html"
_CONTROL_TEMPLATE_TEXT = _CONTROL_TEMPLATE.read_text(encoding="utf-8")
_COPY_ICON_HTML = (
    '<svg class="copy-icon" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
    'stroke-linejoin="round" aria-hidden="true">'
    '<rect width="14" height="14" x="8" y="8" rx="2"></rect>'
    '<path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path>'
    "</svg>"
)
REQUIRED_PORTAL_FILES: tuple[Path, ...] = (
    Path("index.html"),
    _BUILD_MANIFEST,
    Path("routes.json"),
)


@dataclass(frozen=True, slots=True)
class PortalAssets:
    """Built files, exact page routes and rendered SPA shells."""

    root: Path
    public_shell: str
    organizer_shell: str
    public_routes: frozenset[str]
    organizer_routes: frozenset[str]
    logo_url: str | None = None


def is_complete_portal(root: Path) -> bool:
    """Return whether a candidate has every file the offline launcher serves."""
    return (
        all((root / relative).is_file() for relative in REQUIRED_PORTAL_FILES)
        and (root / "assets").is_dir()
    )


def discover_portal_root(*, packaged: Path | None = None, developer: Path | None = None) -> Path:
    """Prefer bundled release assets, then use a developer build beside the package."""
    demo_root = Path(__file__).resolve().parent
    project_root = demo_root.parent
    packaged_root = packaged or demo_root / "_portal"
    developer_root = developer or project_root / "frontend" / "dist"
    for candidate in (packaged_root, developer_root):
        if is_complete_portal(candidate):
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


def render_control_page(session: DemoSession, payload: SessionPayload) -> str:
    """Render the local control page from one prepared helper payload."""
    page = _CONTROL_TEMPLATE_TEXT
    for marker, value in _control_replacements(session, payload).items():
        page = page.replace(marker, value)
    favicon = (
        f'<link rel="icon" type="image/svg+xml" '
        f'href="{html.escape(session.portal.logo_url, quote=True)}">'
        if session.portal.logo_url
        else ""
    )
    return inject_demo_shell_extras(page, extra_head=favicon)


def _render_brand_mark(session: DemoSession) -> str:
    """Render the control-room header emblem from the built portal asset when present."""
    if session.portal.logo_url is None:
        return '<span class="brand-mark" aria-hidden="true">SS</span>'
    escaped = html.escape(session.portal.logo_url, quote=True)
    return f'<img class="brand-mark-logo" src="{escaped}" alt="">'


def _control_replacements(session: DemoSession, payload: SessionPayload) -> dict[str, str]:
    """Build escaped replacement values for every control-page template slot."""
    organizer = payload["organizer"]
    return {
        "__BRAND_MARK__": _render_brand_mark(session),
        "__SCENARIO_TITLE__": html.escape(session.scenario.title),
        "__SCENARIO_GROUP__": html.escape(session.scenario.group),
        "__SCENARIO_SUMMARY__": html.escape(session.scenario.summary),
        "__SCENARIO_TRY_TEXT__": html.escape(session.scenario.try_text),
        "__SCENARIO_ACTION_LABEL__": html.escape(session.scenario.action.label),
        "__SCENARIO_ACTION_PATH__": html.escape(payload["scenario_action_path"], quote=True),
        "__SCENARIO_OPTIONS__": _render_scenario_options(session),
        "__DEMO_RESET_PATH__": html.escape(DEMO_RESET_PATH, quote=True),
        "__DEMO_SESSION_API_PATH__": html.escape(DEMO_SESSION_API_PATH, quote=True),
        "__PARTICIPANT_PORTAL_ACTION__": _render_secondary_action(
            payload,
            destination="/",
            label="Participant portal",
            action_id="participant-portal-action",
        ),
        "__ORGANIZER_PORTAL_ACTION__": _render_secondary_action(
            payload,
            destination=session.settings.admin_secret_path,
            label="Organizer portal",
            action_id="organizer-portal-action",
        ),
        "__DEMO_INBOX_ACTION__": _render_demo_inbox_action(payload),
        "__SAMPLE_DOWNLOAD__": _render_sample_download(session),
        "__ORGANIZER_PATH__": html.escape(session.settings.admin_secret_path, quote=True),
        "__CSRF_TOKEN__": html.escape(session.csrf_token, quote=True),
        "__PASS_ROWS__": _render_participant_passes(payload),
        "__COPY_ICON__": _COPY_ICON_HTML,
        "__EMAIL_COUNT__": str(payload["email_count"]),
        "__EXTENSION_CARDS__": "".join(_render_card(card) for card in session.hooks.cards),
        "__ORGANIZER_USERNAME__": html.escape(organizer["username"]),
        "__ORGANIZER_PIN__": html.escape(organizer["pin"]),
        "__ORGANIZER_TOTP__": html.escape(organizer["totp"]),
        "__TOTP_SECONDS__": str(organizer["seconds_remaining"]),
        "__LIVE_PAYLOAD__": json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c"),
    }


def _render_participant_passes(payload: SessionPayload) -> str:
    """Render fictional identities and PIN-only passes as compact escaped rows."""
    highlighted = set(payload["scenario"]["highlighted_giver_ids"])
    rows = "".join(
        '<li data-giver-id="{giver_id}"'
        '{row_class}><span class="pass-identity"><strong>{name}</strong>'
        "<small>{email}</small>{badge}</span>"
        '<code>{pin}</code><button class="copy" type="button" data-value="{pin}" '
        'aria-label="Copy PIN for {name}" title="Copy PIN">'
        "{icon}</button></li>".format(
            giver_id=html.escape(item["giver_id"], quote=True),
            row_class=' class="pass-highlighted"' if item["giver_id"] in highlighted else "",
            badge=(
                '<span class="pass-highlight">Ready to try</span>'
                if item["giver_id"] in highlighted
                else ""
            ),
            name=html.escape(item["name"]),
            email=html.escape(item["email"]),
            pin=html.escape(item["pin"], quote=True),
            icon=_COPY_ICON_HTML,
        )
        for item in payload["participant_passes"]
    )
    return rows or "<li>No participant passes until a draw exists.</li>"


def _render_scenario_options(session: DemoSession) -> str:
    """Render the registered scenarios in their workflow groups."""
    groups: dict[str, list[str]] = {}
    for scenario in list_scenarios(session.scenario_catalog):
        selected = " selected" if scenario.scenario_id == session.scenario.scenario_id else ""
        option = (
            f'<option value="{html.escape(scenario.scenario_id, quote=True)}"{selected}>'
            f"{html.escape(scenario.title)}</option>"
        )
        groups.setdefault(scenario.group, []).append(option)
    return "".join(
        f'<optgroup label="{html.escape(group)}">{"".join(options)}</optgroup>'
        for group, options in groups.items()
    )


def _render_secondary_action(
    payload: SessionPayload,
    *,
    destination: str,
    label: str,
    action_id: str,
) -> str:
    """Render one secondary shortcut only outside the primary route family."""
    primary = payload["scenario_action_path"]
    in_route_family = primary == destination or (
        destination != "/" and primary.startswith(f"{destination.rstrip('/')}/")
    )
    if in_route_family:
        return ""
    return (
        f'<a id="{action_id}" class="action" href="{html.escape(destination, quote=True)}" '
        f'target="_blank" rel="noopener noreferrer">{html.escape(label)}</a>'
    )


def _render_demo_inbox_action(payload: SessionPayload) -> str:
    """Render the inbox shortcut with its live count when not already primary."""
    if payload["scenario_action_path"] == DEMO_INBOX_PATH:
        return ""
    return (
        f'<a id="demo-inbox-action" class="action" href="{DEMO_INBOX_PATH}" '
        'target="_blank" rel="noopener noreferrer"><span class="action-label">Demo inbox '
        f'<span id="email-count">({payload["email_count"]})</span></span></a>'
    )


def _render_sample_download(session: DemoSession) -> str:
    """Render the production workbook download only for scenarios that request it."""
    if not session.scenario.sample_workbook:
        return ""
    return f'<a class="action" href="{DEMO_SAMPLE_PATH}" download>Download sample workbook</a>'


def _render_card(card: DemoHelperCard) -> str:
    """Render one extension-provided plain-text helper card."""
    title = html.escape(card.title)
    body = html.escape(card.body)
    return f'<div class="panel"><h2>{title}</h2><p>{body}</p></div>'


def load_portal_assets(root: Path, *, admin_root: str) -> PortalAssets:
    """Load validated route lists and render both SPA shells in memory."""
    if not is_complete_portal(root):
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
