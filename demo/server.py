"""One loopback ASGI app for demo controls, built assets and the real backend."""

from __future__ import annotations

import asyncio
import hmac
import html
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path

from fastapi import FastAPI, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from backend.constants import (
    HEADER_CACHE_CONTROL,
    PBKDF2_ITERATIONS,
    SECURITY_RESPONSE_HEADERS,
)
from backend.services.excel_io import generate_sample_template_bytes
from demo.constants import (
    DEMO_INBOX_PATH,
    DEMO_PATH_PREFIX,
    DEMO_RESET_PATH,
    DEMO_SAMPLE_PATH,
    DEMO_SCENARIOS_API_PATH,
    DEMO_SESSION_API_PATH,
    LOOPBACK_HOST,
)
from demo.portal import inject_demo_shell_extras
from demo.scenarios import DEFAULT_SCENARIO, ScenarioCatalog, list_scenarios
from demo.session import (
    DemoHelperCard,
    DemoSession,
    DemoSessionPreparationError,
    SessionHooks,
    SessionPayload,
    build_demo_session,
)
from demo.session_controller import SessionController

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
_MAX_SCENARIO_ID_LENGTH = 100
_CONTROL_TEMPLATE = Path(__file__).with_name("web") / "control.html"
_CONTROL_TEMPLATE_TEXT = _CONTROL_TEMPLATE.read_text(encoding="utf-8")
_DEMO_SECURITY_RESPONSE_HEADERS = SECURITY_RESPONSE_HEADERS
_COPY_ICON_HTML = (
    '<svg class="copy-icon" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
    'stroke-linejoin="round" aria-hidden="true">'
    '<rect width="14" height="14" x="8" y="8" rx="2"></rect>'
    '<path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path>'
    "</svg>"
)

HookFactory = Callable[[], SessionHooks]


class _SessionAppProxy:
    """Dispatch ASGI requests to the current session's selected nested app."""

    def __init__(self, controller: SessionController, app_name: str) -> None:
        """Bind one controller and the DemoSession app attribute to proxy."""
        self._controller = controller
        self._app_name = app_name

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Forward one request to the active production or hook app."""
        target = getattr(self._controller.current, self._app_name)
        await target(scope, receive, send)


def create_demo_app(
    *,
    portal_root: Path | None = None,
    port: int = 0,
    scenario_id: str = DEFAULT_SCENARIO,
    scenario_catalog: ScenarioCatalog = ScenarioCatalog.CLIENT,
    pbkdf2_iterations: int | None = None,
    hooks: SessionHooks | None = None,
    hooks_factory: HookFactory | None = None,
) -> FastAPI:
    """Compose controls and dynamically route portal pages to one active session."""
    if port <= 0:
        raise ValueError("The demo server requires an allocated loopback port.")
    base_hooks = hooks or SessionHooks()
    make_hooks = hooks_factory or (lambda: base_hooks)
    iterations = pbkdf2_iterations or PBKDF2_ITERATIONS

    def make_session(selected_id: str) -> DemoSession:
        """Build one demo session for the selected scenario."""
        return build_demo_session(
            port=port,
            portal_root=portal_root,
            scenario_id=selected_id,
            scenario_catalog=scenario_catalog,
            pbkdf2_iterations=iterations,
            hooks=make_hooks(),
        )

    initial = make_session(scenario_id)
    controller = SessionController(initial=initial, factory=make_session)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """Run the session controller for the application lifetime."""
        await controller.start()
        try:
            yield
        finally:
            await controller.close()

    app = FastAPI(
        title="Secret Santa Local Demo",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.demo_session = initial
    app.state.session_controller = controller

    @app.middleware("http")
    async def security_and_demo_origin(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Protect demo controls and serve portal shells from the active session."""
        current = controller.current
        path = request.url.path
        if path == DEMO_PATH_PREFIX or path.startswith(DEMO_PATH_PREFIX + "/"):
            if request.url.hostname != LOOPBACK_HOST:
                return JSONResponse(
                    {"detail": "Demo controls require the loopback host."},
                    status_code=HTTPStatus.FORBIDDEN,
                )
            if request.method not in _SAFE_METHODS and (
                request.headers.get("origin") != current.settings.portal_base_url
                or request.headers.get("x-requested-with") != "XMLHttpRequest"
            ):
                return JSONResponse(
                    {"detail": "Same-origin demo request required."},
                    status_code=HTTPStatus.FORBIDDEN,
                )

        if request.method in {"GET", "HEAD"}:
            if path in current.portal.public_routes:
                content = current.portal.public_shell if request.method == "GET" else ""
                response: Response = HTMLResponse(content)
            elif path in current.portal.organizer_routes:
                content = current.portal.organizer_shell if request.method == "GET" else ""
                response = HTMLResponse(content)
            else:
                response = await call_next(request)
        else:
            response = await call_next(request)
        for header, value in _DEMO_SECURITY_RESPONSE_HEADERS.items():
            response.headers[header] = value
        if path.startswith("/assets/"):
            response.headers[HEADER_CACHE_CONTROL] = _ASSET_CACHE_CONTROL
        return response

    @app.get(DEMO_PATH_PREFIX, response_class=HTMLResponse, include_in_schema=False)
    async def demo_controls() -> HTMLResponse:
        """Render the active scenario, passes, organizer helper and reset controls."""
        return HTMLResponse(await _control_page(controller.current))

    @app.get(DEMO_SESSION_API_PATH, include_in_schema=False)
    async def demo_helper_payload() -> Response:
        """Return participant passes and organizer sign-in material without pairings."""
        return JSONResponse(await controller.current.helper_payload())

    @app.get(DEMO_SCENARIOS_API_PATH, include_in_schema=False)
    async def demo_scenario_catalog() -> Response:
        """Return starting points available in this process catalog."""
        return JSONResponse(
            [scenario.to_payload() for scenario in list_scenarios(scenario_catalog)]
        )

    @app.get(DEMO_SAMPLE_PATH, include_in_schema=False)
    async def sample_workbook() -> Response:
        """Download the same fictional participant workbook used by organizer setup."""
        content = await asyncio.to_thread(generate_sample_template_bytes)
        return Response(
            content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="sample_participants.xlsx"'},
        )

    @app.post(DEMO_RESET_PATH, include_in_schema=False)
    async def reset_demo(
        csrf_token: str = Form(default=""),
        scenario_id: str = Form(default=""),
    ) -> Response:
        """Replace the active session only after a CSRF-bound replacement is ready."""
        active = controller.current
        if not csrf_token or not hmac.compare_digest(
            csrf_token.encode(), active.csrf_token.encode()
        ):
            return JSONResponse(
                {"detail": "The demo session changed. Reload before resetting."},
                status_code=HTTPStatus.FORBIDDEN,
            )
        if len(scenario_id) > _MAX_SCENARIO_ID_LENGTH:
            return JSONResponse(
                {"detail": "The selected demo starting point is invalid."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        try:
            replacement = await controller.reset(scenario_id)
        except KeyError:
            return JSONResponse(
                {"detail": "The selected demo starting point is unavailable."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except DemoSessionPreparationError:
            return JSONResponse(
                {"detail": "The demo could not be reset. The active session was kept."},
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        app.state.demo_session = replacement
        return JSONResponse(
            {"destination": DEMO_PATH_PREFIX, "scenario": replacement.scenario.to_payload()}
        )

    app.mount("/assets", StaticFiles(directory=initial.portal.root / "assets"), name="assets")
    app.mount(DEMO_PATH_PREFIX, _SessionAppProxy(controller, "hook_app"), name="demo-hooks")
    app.mount("/", _SessionAppProxy(controller, "backend_app"), name="production-backend")
    return app


async def _control_page(session: DemoSession) -> str:
    """Render the local control page from fresh zero-spoiler session values."""
    payload = await session.helper_payload()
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
