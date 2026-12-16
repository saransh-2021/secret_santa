"""Exercise the JSON interface against the same synthetic draw as the HTML routes."""

from collections.abc import AsyncIterator
from http import HTTPStatus
from pathlib import Path

import httpx
import pyotp
import pytest

from app.main import create_app
from tests.test_admin_routes import (
    TEST_ADMIN_PIN,
    TEST_MFA_SECRET,
    TEST_SECRET_PATH,
    _build_admin_env,
)

ADMIN = TEST_SECRET_PATH + "/api"
ORIGIN = "https://testserver"
HEADERS = {"Origin": ORIGIN, "X-Requested-With": "XMLHttpRequest"}


@pytest.fixture
async def browser(tmp_path: Path) -> AsyncIterator[tuple[httpx.AsyncClient, str]]:
    settings, repo, bundle = await _build_admin_env(tmp_path)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers=HEADERS
    ) as client:
        yield client, bundle.pins_by_giver_id["p_001"]


async def test_portal(browser: tuple[httpx.AsyncClient, str]) -> None:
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


async def test_origin_and_session(browser: tuple[httpx.AsyncClient, str]) -> None:
    client, _ = browser
    assert (await client.get("/api/admin")).status_code == HTTPStatus.NOT_FOUND
    assert (await client.get(ADMIN + "/actions")).status_code == HTTPStatus.UNAUTHORIZED
    rejected = await client.post(ADMIN, headers={"Origin": "https://other.invalid"})
    assert rejected.status_code == HTTPStatus.FORBIDDEN
    login = await client.post(
        ADMIN, data={"admin_pin": TEST_ADMIN_PIN, "totp_code": pyotp.TOTP(TEST_MFA_SECRET).now()}
    )
    assert login.status_code == HTTPStatus.OK
    page = await client.get(ADMIN + "/actions")
    assert page.status_code == HTTPStatus.OK
    reset = "/reset-status"
    form = {"submission_id": page.json()["submissions"][reset], "reset_scope": "single"}
    assert (await client.post(ADMIN + reset, data=form)).status_code == HTTPStatus.BAD_REQUEST
    assert (await client.post(ADMIN + reset, data=form)).status_code == HTTPStatus.CONFLICT
    assert (await client.post(ADMIN + "/logout")).status_code == HTTPStatus.OK
    assert (await client.get(ADMIN + "/actions")).status_code == HTTPStatus.UNAUTHORIZED
