"""Exercise the JSON interface against the same synthetic draw as the HTML routes."""

from collections import Counter
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import date
from http import HTTPMethod, HTTPStatus
from pathlib import Path

import httpx
import pyotp
import pytest
from fastapi.routing import APIRoute, APIRouter
from pydantic import ValidationError
from starlette.routing import BaseRoute, Mount

from backend.constants import (
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_EMAIL_PAGE,
    ADMIN_SUBROUTE_EMAIL_REVIEW,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_PAIRING_EDITOR,
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    ADMIN_SUBROUTE_REGISTRATION_ENTRY,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_SETTINGS,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    API_PREFIX,
    HEADER_ORGANIZER_SYNC,
    ORGANIZER_SYNC_BACKGROUND_VALUE,
    ROUTE_REGISTER,
    ROUTE_REGISTER_EDIT,
    ROUTE_REGISTER_LOOKUP,
    DispatchAnswer,
    EmailCampaignKind,
)
from backend.main import create_app
from backend.models.domain import EnvironmentSettings
from backend.security.mfa import AdminAuthenticator
from backend.settings import AppSettings
from backend.tests import (
    API_CLIENT_JS,
    ORGANIZER_ROUTES_JS,
    PUBLIC_ROUTES_JS,
    browser_route_table,
)
from backend.tests.fakes import InMemoryDriver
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
EVENT_KEYS = {
    "event_title",
    "budget_label",
    "dispatch_date_label",
    "arrival_date_label",
    "reveal_date_label",
}
TIMELINE_STEP_KEYS = {"milestone", "label", "scheduled_at_utc", "state"}
DELIVERY_STATUS_KEYS = {
    "recorded_at",
    "queued_count",
    "sending_count",
    "sent",
    "failed",
    "needs_review",
    "skipped_count",
    "arrival_date_label",
    "include_revealed",
}
EMAIL_REVIEW_KEYS = {"giver_id", "kind", "draw_id"}
PAIRING_ROW_KEYS = {"giver_id", "giver", "recipient", "eligible"}
PAIR_KEYS = {"giver", "recipient", "recipient_email"}
RECIPIENT_KEYS = {"name", "email", "address", "phone", "interests", "please_avoid"}
REQUEST_KEYS = {"sent_at", "arrival_date_label"}
PORTAL_KEYS = {
    "event",
    "message",
    "participants",
    "draw_ready",
    "registration_open",
    "registered_count",
    "event_timezone",
    "registration_closes_at_utc",
    "registration_closes_label",
    "timeline",
}
REGISTRATION_KEYS = {"name", "email", "address", "phone", "interests", "please_avoid"}
REGISTRATION_DRAFT_KEYS = {"event", "message", "registration"}


def _included_api_routes(
    routes: Sequence[BaseRoute], prefix: str = ""
) -> Iterator[tuple[str, APIRoute]]:
    """Yield every API route below FastAPI included routers and Starlette mounts."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, route
            continue
        include_context = getattr(route, "include_context", None)
        nested_prefix = prefix + getattr(include_context, "prefix", "")
        original_router = getattr(route, "original_router", None)
        if isinstance(original_router, APIRouter):
            yield from _included_api_routes(original_router.routes, nested_prefix)
            continue
        if isinstance(route, Mount) and route.routes is not None:
            yield from _included_api_routes(route.routes, prefix + route.path)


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

    assert len(expected) == len(set(expected))
    assert [call for call in expected if call not in handlers] == []
    assert "export const paths = Object.values(routes)" in PUBLIC_ROUTES_JS.read_text(
        encoding="utf-8"
    )
    browser_prefix = f"\nexport const API_PREFIX = '{API_PREFIX}'\n"
    assert browser_prefix in API_CLIENT_JS.read_text(encoding="utf-8")


async def test_reveal_response_contract(tmp_path: Path) -> None:
    """The authorized reveal response keeps exact match and request key sets."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=("p_001",),
        arrival_date_label="December 24",
    )
    await repo.mark_receipt_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=("p_001",),
        arrival_date_label="December 24",
    )
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers=HEADERS
    ) as client:
        reveal = await client.post(
            f"{API_PREFIX}/reveal",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert reveal.status_code == HTTPStatus.OK
        reveal_payload = reveal.json()
        assert set(reveal_payload) == {
            "event",
            "message",
            "recipient",
            "reveal_count",
            "dispatched",
            "dispatch_request",
            "dispatch_visible",
            "received",
            "receipt_request",
            "receipt_visible",
            "commitment_prefix",
            "draw_id",
        }
        assert set(reveal_payload["event"]) == EVENT_KEYS
        assert set(reveal_payload["recipient"]) == RECIPIENT_KEYS
        assert set(reveal_payload["dispatch_request"]) == REQUEST_KEYS
        assert set(reveal_payload["receipt_request"]) == REQUEST_KEYS
    await repo.close()


async def test_exact_json_response_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Public, organizer, settings, pairing preview, and board keys remain stable."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    settings.draw_at = "2027-12-24T18:00"
    database = _database(repo)
    clock = [100]
    monkeypatch.setattr("backend.tests.fakes.time.time", lambda: clock[0])
    assert (
        await database.recovery_queue.enqueue_campaign(
            bundle.manifest,
            giver_ids=("p_001",),
            kind=EmailCampaignKind.DISPATCH_REQUEST,
        )
        == 1
    )
    job = (await database.recovery_queue.ready_jobs(bundle.manifest, retry_failed=False))[0]
    assert await database.recovery_queue.claim(job, retry_failed=False)
    clock[0] += 301
    authenticator = AdminAuthenticator(settings=settings, clock=lambda: clock[0])
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers=HEADERS
    ) as client:
        portal = await client.get(f"{API_PREFIX}/")
        assert portal.status_code == HTTPStatus.OK
        portal_payload = portal.json()
        assert set(portal_payload) == PORTAL_KEYS
        assert set(portal_payload["event"]) == EVENT_KEYS
        assert portal_payload["participants"]
        assert set(portal_payload["participants"][0]) == {"giver_id", "name"}
        assert portal_payload["timeline"]
        assert all(set(step) == TIMELINE_STEP_KEYS for step in portal_payload["timeline"])

        registration_repo = InMemoryDriver().fresh_repository()
        registration_app = create_app(
            settings=settings,
            database=_database(registration_repo),
            pbkdf2_iterations=1_000,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=registration_app),
            base_url=ORIGIN,
            headers=HEADERS,
        ) as registration_client:
            created = await registration_client.post(
                API_PREFIX + ROUTE_REGISTER,
                data={
                    "name": "johndoe",
                    "email": "johndoe@example.com",
                    "address": "101 Maple Street",
                    "phone": "+91 98765 43210",
                    "interests": "Chess",
                    "please_avoid": "Peanuts",
                },
            )
            assert created.status_code == HTTPStatus.OK
            assert set(created.json()) == PORTAL_KEYS | {"registration_pin"}
            registration_pin = created.json()["registration_pin"]

            lookup = await registration_client.post(
                API_PREFIX + ROUTE_REGISTER_LOOKUP,
                data={
                    "email": "johndoe@example.com",
                    "pin": registration_pin,
                },
            )
            assert lookup.status_code == HTTPStatus.OK
            assert set(lookup.json()) == REGISTRATION_DRAFT_KEYS
            assert set(lookup.json()["registration"]) == REGISTRATION_KEYS

            edit = await registration_client.post(
                API_PREFIX + ROUTE_REGISTER_EDIT,
                data={
                    "current_email": "johndoe@example.com",
                    "pin": registration_pin,
                    "name": "johndoe",
                    "email": "johndoe@example.com",
                    "address": "101 Maple Street",
                    "phone": "+91 98765 43210",
                    "interests": "Chess and books",
                    "please_avoid": "Peanuts",
                },
            )
            assert edit.status_code == HTTPStatus.OK
            assert set(edit.json()) == REGISTRATION_DRAFT_KEYS
            assert set(edit.json()["registration"]) == REGISTRATION_KEYS
        await registration_repo.close()

        login = await client.post(
            ADMIN,
            data={
                "admin_pin": TEST_ADMIN_PIN,
                "totp_code": pyotp.TOTP(TEST_MFA_SECRET).at(clock[0]),
            },
        )
        assert login.status_code == HTTPStatus.OK
        overview = await client.get(ADMIN)
        assert overview.status_code == HTTPStatus.OK
        dashboard = overview.json()
        assert set(dashboard) == {
            "event",
            "message",
            "proof",
            "arrival_label",
            "entries",
            "registrations",
            "registration_ids",
            "registration_open",
            "integrity_ok",
            "draw_id",
            "manifest_hash",
            "counts",
            "submissions",
            "deliveries",
            "email_provider",
            "delivery_mode",
            "provider_label",
            "provider_ready",
            "provider_note",
            "worker_checked_at",
            "worker_stale",
            "automation_enabled",
            "event_timezone",
            "automation_timeline",
            "campaign_labels",
            "queue_enabled",
            "queue",
            "receipt_min_dispatched_percent",
            "receipt_required_dispatched",
            "relay",
        }
        assert set(dashboard["event"]) == EVENT_KEYS
        assert set(dashboard["proof"]) == {
            "participant_count",
            "bijection_verified",
            "zero_self_matches",
            "zero_mutual_swaps",
            "single_cycle_verified",
            "cycle_length",
            "user_pin_decrypt_verified",
            "fallback_key_decrypt_verified",
            "commitment_hashes_verified",
            "verified_at",
        }
        assert dashboard["entries"]
        assert set(dashboard["entries"][0]) == {
            "giver_id",
            "giver_name",
            "giver_email",
            "status",
            "dispatched",
            "received",
            "reveal_count",
            "first_revealed_at",
            "last_revealed_at",
            "dispatched_at",
            "received_at",
        }
        assert dashboard["deliveries"]
        assert all(
            set(delivery) == DELIVERY_STATUS_KEYS for delivery in dashboard["deliveries"].values()
        )
        assert dashboard["automation_timeline"]
        assert all(set(step) == TIMELINE_STEP_KEYS for step in dashboard["automation_timeline"])
        assert set(dashboard["queue"]) == {
            "counts",
            "oldest_seconds",
            "checked_at",
            "reviews",
        }
        assert dashboard["queue"]["reviews"]
        assert all(set(review) == EMAIL_REVIEW_KEYS for review in dashboard["queue"]["reviews"])
        assert list(dashboard["submissions"]) == [
            ADMIN_SUBROUTE_INIT_DRAW,
            ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
            ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
            ADMIN_SUBROUTE_REGISTRATION_ENTRY,
            ADMIN_SUBROUTE_EMAIL_ACTION,
            ADMIN_SUBROUTE_EMAIL_REVIEW,
            ADMIN_SUBROUTE_RESET_STATUS,
            ADMIN_SUBROUTE_CONFIRM_FALLBACK,
            ADMIN_SUBROUTE_CHECK_IN_STATUS,
        ]

        settings_page = await client.get(ADMIN + ADMIN_SUBROUTE_SETTINGS)
        assert settings_page.status_code == HTTPStatus.OK
        organizer_settings = settings_page.json()
        assert set(organizer_settings) == {
            "event",
            "message",
            "environment",
            "settings",
            "expected_updated_at",
            "automation_milestone_labels",
            "submissions",
        }
        assert set(organizer_settings["event"]) == EVENT_KEYS
        assert list(organizer_settings["submissions"]) == [ADMIN_SUBROUTE_SETTINGS]
        assert all(
            set(value) == {"value", "default", "is_default"}
            for value in organizer_settings["settings"].values()
        )
        settings_sync = await client.get(
            ADMIN + ADMIN_SUBROUTE_SETTINGS,
            headers={HEADER_ORGANIZER_SYNC: ORGANIZER_SYNC_BACKGROUND_VALUE},
        )
        assert settings_sync.status_code == HTTPStatus.OK
        assert set(settings_sync.json()) == set(organizer_settings)
        assert settings_sync.json()["submissions"] == {}

        settings.reveal_date = date(2000, 1, 1)
        editor_page = await client.get(ADMIN + ADMIN_SUBROUTE_PAIRING_EDITOR)
        assert editor_page.status_code == HTTPStatus.OK
        editor_page_payload = editor_page.json()
        assert set(editor_page_payload) == {
            "event",
            "message",
            "rows",
            "changes",
            "confirmation",
            "only_option",
        }
        assert set(editor_page_payload["event"]) == EVENT_KEYS
        assert editor_page_payload["rows"]
        assert all(set(row) == PAIRING_ROW_KEYS for row in editor_page_payload["rows"])

        editor = await client.post(
            ADMIN + ADMIN_SUBROUTE_PAIRING_EDITOR,
            data={"giver_id": "p_001", "preference": "any"},
        )
        assert editor.status_code == HTTPStatus.OK, editor.text
        editor_payload = editor.json()
        assert set(editor_payload) == set(editor_page_payload)
        assert editor_payload["changes"]
        assert set(editor_payload["changes"][0][0]) == PAIRING_ROW_KEYS

        board = await client.get(ADMIN + ADMIN_SUBROUTE_PAIRINGS_PAGE)
        assert board.status_code == HTTPStatus.OK
        board_payload = board.json()
        assert set(board_payload) == {
            "event",
            "message",
            "pairs",
            "locked",
            "reveal_at_utc",
            "reveal_at_label",
            "server_now_utc",
            "draw_ready",
            "participant_count",
        }
        assert set(board_payload["event"]) == EVENT_KEYS
        assert board_payload["pairs"]
        assert all(set(pair) == PAIR_KEYS for pair in board_payload["pairs"])
    await repo.close()


async def test_route_handlers_are_unique_and_match_openapi(tmp_path: Path) -> None:
    """Nested included routes have unique method-path pairs and match OpenAPI exactly."""
    settings, repo, _ = await _build_admin_env(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    await repo.close()
    operations = [
        (method, path, route)
        for path, route in _included_api_routes(app.routes)
        for method in (route.methods or ())
    ]
    method_paths = [(method.upper(), path) for method, path, _ in operations]
    duplicates = [item for item, count in Counter(method_paths).items() if count > 1]
    openapi_calls = {
        (method.upper(), path)
        for path, path_item in app.openapi()["paths"].items()
        for method in path_item
    }

    assert duplicates == []
    assert set(method_paths) == openapi_calls
