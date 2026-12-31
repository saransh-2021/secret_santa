"""One loopback ASGI app for demo controls, built assets and the real backend."""

from __future__ import annotations

import asyncio
import hmac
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
    DEMO_PATH_PREFIX,
    DEMO_RESET_PATH,
    DEMO_SAMPLE_PATH,
    DEMO_SCENARIOS_API_PATH,
    DEMO_SESSION_API_PATH,
    LOOPBACK_HOST,
)
from demo.portal import render_control_page
from demo.scenarios import DEFAULT_SCENARIO, ScenarioCatalog, list_scenarios
from demo.session import (
    DemoSession,
    DemoSessionPreparationError,
    SessionHooks,
    build_demo_session,
)
from demo.session_controller import SessionController

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
_MAX_SCENARIO_ID_LENGTH = 100
_DEMO_SECURITY_RESPONSE_HEADERS = SECURITY_RESPONSE_HEADERS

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
    return render_control_page(session, payload)
