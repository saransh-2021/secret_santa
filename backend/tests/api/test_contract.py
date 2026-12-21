"""Exercise the JSON interface against the same synthetic draw as the HTML routes."""

from collections.abc import AsyncIterator
from datetime import date
from http import HTTPMethod, HTTPStatus
from pathlib import Path

import httpx
import pyotp
import pytest
from pydantic import ValidationError

from backend.constants import ADMIN_SUBROUTE_EMAIL_PAGE, API_PREFIX, DispatchAnswer
from backend.main import create_app
from backend.models.domain import EnvironmentSettings
from backend.settings import AppSettings
from backend.tests import (
    API_CLIENT_JS,
    ORGANIZER_ROUTES_JS,
    PUBLIC_ROUTES_JS,
    browser_route_table,
)
from backend.tests.test_admin_routes import (
    TEST_ADMIN_PIN,
    TEST_MFA_SECRET,
    TEST_SECRET_PATH,
    _build_admin_env,
    _database,
)
from backend.tests.test_public_routes import _email_token

ADMIN = TEST_SECRET_PATH + API_PREFIX
ORIGIN = "https://testserver"
HEADERS = {"Origin": ORIGIN, "X-Requested-With": "XMLHttpRequest"}


@pytest.mark.parametrize("path", ["/api", "/api/register"])
def test_reserved_api(path: str) -> None:
    """Admin paths that clash with the public API prefix are rejected."""
    with pytest.raises(ValidationError, match="reserved"):
        AppSettings(admin_secret_path=path)


@pytest.fixture
async def browser(tmp_path: Path) -> AsyncIterator[tuple[httpx.AsyncClient, str]]:
    """Yield a browser-like client and the PIN of the first giver."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers=HEADERS
    ) as client:
        try:
            yield client, bundle.pins_by_giver_id["p_001"]
        finally:
            await repo.close()


async def test_portal(browser: tuple[httpx.AsyncClient, str]) -> None:
    """The public portal and reveal replies are private and hide secrets and emails."""
    client, pin = browser
    response = await client.get("/api/")
    assert response.status_code == HTTPStatus.OK
    assert "no-store" in response.headers["cache-control"]
    assert len(response.json()["participants"]) == 3
    assert TEST_SECRET_PATH not in response.text
    assert pin not in response.text
    assert "@example.com" not in response.text
    revealed = await client.post("/api/reveal", data={"giver_id": "p_001", "pin": pin})
    assert revealed.status_code == HTTPStatus.OK
    assert revealed.json()["recipient"]["name"]
    assert not revealed.json()["dispatch_visible"]
    assert pin not in revealed.text
    register_state = await client.get("/api/register")
    assert register_state.status_code == HTTPStatus.OK
    assert register_state.json() == {
        "event": response.json()["event"],
        "message": None,
        "participants": [],
        "registration_open": False,
        "draw_ready": True,
        "registered_count": 3,
        "event_timezone": "UTC",
        "registration_closes_at_utc": None,
        "registration_closes_label": None,
        "timeline": [],
    }


async def test_origin_and_session(browser: tuple[httpx.AsyncClient, str]) -> None:
    """Admin calls need a trusted origin and a login session, and logout ends it."""
    client, _ = browser
    assert (await client.get("/api/admin")).status_code == HTTPStatus.NOT_FOUND
    assert (await client.get(ADMIN + "/actions")).status_code == HTTPStatus.UNAUTHORIZED
    assert (
        await client.get(ADMIN + ADMIN_SUBROUTE_EMAIL_PAGE)
    ).status_code == HTTPStatus.UNAUTHORIZED
    rejected = await client.post(ADMIN, headers={"Origin": "https://other.invalid"})
    assert rejected.status_code == HTTPStatus.FORBIDDEN
    login = await client.post(
        ADMIN, data={"admin_pin": TEST_ADMIN_PIN, "totp_code": pyotp.TOTP(TEST_MFA_SECRET).now()}
    )
    assert login.status_code == HTTPStatus.OK
    overview = await client.get(ADMIN)
    assert overview.json()["proof"]["cycle_length"] == 3
    assert overview.json()["entries"][0]["giver_email"].endswith("@example.com")
    assert int(overview.headers["X-Session-Seconds"]) > 0
    assert "encrypted_blob" not in overview.text
    email_page = await client.get(ADMIN + ADMIN_SUBROUTE_EMAIL_PAGE)
    assert email_page.status_code == HTTPStatus.OK
    assert "deliveries" in email_page.json()
    page = await client.get(ADMIN + "/actions")
    assert page.status_code == HTTPStatus.OK
    reset = "/reset-status"
    form = {"submission_id": page.json()["submissions"][reset], "reset_scope": "single"}
    assert (await client.post(ADMIN + reset, data=form)).status_code == HTTPStatus.BAD_REQUEST
    assert (await client.post(ADMIN + reset, data=form)).status_code == HTTPStatus.CONFLICT
    assert (await client.post(ADMIN + "/logout")).status_code == HTTPStatus.OK
    assert (await client.get(ADMIN + "/actions")).status_code == HTTPStatus.UNAUTHORIZED
    assert (
        await client.get(ADMIN + ADMIN_SUBROUTE_EMAIL_PAGE)
    ).status_code == HTTPStatus.UNAUTHORIZED


async def test_link_preview(tmp_path: Path) -> None:
    """Opening a dispatch link only previews it, and saving needs a confirmation."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    token = _email_token(settings, bundle.manifest, DispatchAnswer.YES)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    route = "/api/dispatch-confirm"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers=HEADERS
    ) as client:
        preview = await client.post(route, data={"dispatch_token": token})
        assert preview.json()["choice"] is True
        assert token not in preview.text
        assert await repo.fetch_manifest() == bundle.manifest
        result = await client.post(route, data={"dispatch_token": token, "confirm": "1"})
        assert result.json()["message"]
        used = await client.post("/api/recover-pin", data={"token": "invalid"})
        assert used.status_code in (HTTPStatus.FORBIDDEN, HTTPStatus.SERVICE_UNAVAILABLE)
        assert used.json()["detail"]
    await repo.close()


async def test_private_views(tmp_path: Path) -> None:
    """Admin pairing views expose emails, not delivery data, and preview before writing."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.reveal_date = date(2000, 1, 1)
    database = _database(repo)
    await database.environment_settings.write_environment_settings(
        EnvironmentSettings.from_app_settings(settings)
    )
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers=HEADERS
    ) as client:
        await client.post(
            ADMIN,
            data={"admin_pin": TEST_ADMIN_PIN, "totp_code": pyotp.TOTP(TEST_MFA_SECRET).now()},
        )
        board = await client.get(ADMIN + "/pairings")
        assert len(board.json()["pairs"]) == len(bundle.manifest.entries)
        assert all("@example.com" in pair["recipient_email"] for pair in board.json()["pairs"])
        assert "Secret Recipient Lane" not in board.text
        assert "9876543210" not in board.text
        editor = ADMIN + "/pairing-editor"
        form = {"giver_id": "p_001", "preference": "any"}
        preview = await client.post(editor, data=form)
        assert len(preview.json()["changes"]) == 3
        assert await repo.refresh_if_clean() == bundle.manifest
        form["confirmation"] = preview.json()["confirmation"]
        assert (await client.post(editor, data=form)).status_code == HTTPStatus.OK
        assert (await client.post(editor, data=form)).status_code == HTTPStatus.CONFLICT
    await repo.close()


async def test_browser_route_tables_have_handlers(tmp_path: Path) -> None:
    """Every page, action and download the browser calls has a backend handler."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    await repo.close()
    handlers = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }
    tables = (
        (HTTPMethod.GET, API_PREFIX, PUBLIC_ROUTES_JS, "routes"),
        (HTTPMethod.GET, API_PREFIX, PUBLIC_ROUTES_JS, "reads"),
        (HTTPMethod.POST, API_PREFIX, PUBLIC_ROUTES_JS, "actions"),
        (HTTPMethod.GET, ADMIN, ORGANIZER_ROUTES_JS, "pages"),
        (HTTPMethod.GET, ADMIN, ORGANIZER_ROUTES_JS, "streams"),
        (HTTPMethod.POST, ADMIN, ORGANIZER_ROUTES_JS, "actions"),
        (HTTPMethod.GET, TEST_SECRET_PATH, ORGANIZER_ROUTES_JS, "exportsByKind"),
    )
    expected = [
        (method, prefix + path)
        for method, prefix, module, name in tables
        for path in browser_route_table(module, name).values()
    ]

    assert [call for call in expected if call not in handlers] == []
    browser_prefix = f"\nexport const API_PREFIX = '{API_PREFIX}'\n"
    assert browser_prefix in API_CLIENT_JS.read_text(encoding="utf-8")
