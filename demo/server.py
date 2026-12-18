"""One loopback ASGI app for demo controls, built assets and the real backend."""

from __future__ import annotations

import html
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.constants import HEADER_CACHE_CONTROL, PBKDF2_ITERATIONS, SECURITY_RESPONSE_HEADERS
from demo.scenarios import DEFAULT_SCENARIO, list_scenarios
from demo.session import DemoSession, SessionHooks, build_demo_session

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DEMO_PATH_PREFIX = "/__demo"
_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
_CONTROL_TEMPLATE = Path(__file__).with_name("web") / "control.html"


def create_demo_app(
    *,
    portal_root: Path | None = None,
    port: int = 0,
    scenario_id: str = DEFAULT_SCENARIO,
    pbkdf2_iterations: int | None = None,
    hooks: SessionHooks | None = None,
) -> FastAPI:
    """Compose the offline demo controls and static portal around the real backend app."""
    if port <= 0:
        raise ValueError("The demo server requires an allocated loopback port.")
    session = build_demo_session(
        port=port,
        portal_root=portal_root,
        scenario_id=scenario_id,
        pbkdf2_iterations=pbkdf2_iterations or PBKDF2_ITERATIONS,
        hooks=hooks,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with session.run():
            yield

    app = FastAPI(
        title="Secret Santa Local Demo",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.demo_session = session

    @app.middleware("http")
    async def security_and_demo_origin(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        path = request.url.path
        if path == _DEMO_PATH_PREFIX or path.startswith(_DEMO_PATH_PREFIX + "/"):
            if request.url.hostname != "127.0.0.1":
                return JSONResponse(
                    {"detail": "Demo controls require the loopback host."},
                    status_code=HTTPStatus.FORBIDDEN,
                )
            if request.method not in _SAFE_METHODS and (
                request.headers.get("origin") != session.settings.portal_base_url
                or request.headers.get("x-requested-with") != "XMLHttpRequest"
            ):
                return JSONResponse(
                    {"detail": "Same-origin demo request required."},
                    status_code=HTTPStatus.FORBIDDEN,
                )
        response = await call_next(request)
        for header, value in SECURITY_RESPONSE_HEADERS.items():
            response.headers[header] = value
        if path.startswith("/assets/"):
            response.headers[HEADER_CACHE_CONTROL] = _ASSET_CACHE_CONTROL
        return response

    @app.get("/__demo/", response_class=HTMLResponse, include_in_schema=False)
    async def demo_controls() -> HTMLResponse:
        """Render the current participant passes and organizer helper."""
        return HTMLResponse(await _control_page(session))

    @app.get("/__demo/api/session", include_in_schema=False)
    async def demo_helper_payload() -> Response:
        """Return fresh helper values without pairings or recipient data."""
        return JSONResponse(await session.helper_payload())

    @app.get("/__demo/api/scenarios", include_in_schema=False)
    async def demo_scenario_catalog() -> Response:
        """Return all built-in and feature-registered starting points."""
        return JSONResponse([scenario.to_payload() for scenario in list_scenarios()])

    for router in session.hooks.routers:
        app.include_router(router)

    app.mount("/assets", StaticFiles(directory=session.portal.root / "assets"), name="assets")

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def public_spa_index() -> HTMLResponse:
        """Serve the exact public portal shell at an allowed page route."""
        return HTMLResponse(session.portal.public_shell)

    for path in session.portal.public_routes - {"/"}:
        app.add_api_route(
            path,
            public_spa_index,
            methods=["GET", "HEAD"],
            include_in_schema=False,
        )
    for path in session.portal.organizer_routes:
        app.add_api_route(
            path,
            _organizer_shell_response(session),
            methods=["GET", "HEAD"],
            include_in_schema=False,
        )

    app.mount("/", session.backend_app, name="production-backend")
    return app


def _organizer_shell_response(session: DemoSession) -> Callable[[], Awaitable[HTMLResponse]]:
    """Bind one exact organizer shell handler without capturing a loop variable."""

    async def organizer_page() -> HTMLResponse:
        return HTMLResponse(session.portal.organizer_shell)

    return organizer_page


async def _control_page(session: DemoSession) -> str:
    """Render the local control page from fresh zero-spoiler session values."""
    payload = await session.helper_payload()
    organizer = payload["organizer"]
    pass_rows = "".join(
        '<li><span>{name}</span><button class="copy" data-value="{pin}">Copy PIN</button>'
        "<code>{pin}</code></li>".format(
            name=html.escape(item["name"]),
            pin=html.escape(item["pin"], quote=True),
        )
        for item in payload["participant_passes"]
    )
    live_payload = json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")
    replacements = {
        "__ORGANIZER_PATH__": html.escape(session.settings.admin_secret_path, quote=True),
        "__PASS_ROWS__": pass_rows,
        "__ORGANIZER_PIN__": html.escape(organizer["pin"]),
        "__ORGANIZER_TOTP__": html.escape(organizer["totp"]),
        "__TOTP_SECONDS__": str(organizer["seconds_remaining"]),
        "__LIVE_PAYLOAD__": live_payload,
    }
    page = _CONTROL_TEMPLATE.read_text(encoding="utf-8")
    for marker, value in replacements.items():
        page = page.replace(marker, value)
    return page
