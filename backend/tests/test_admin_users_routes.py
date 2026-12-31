"""Focused contracts for organizer user administration routes."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any, cast

import httpx
import pyotp
import pytest
from fastapi import FastAPI

import backend.main as main_module
from backend.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SUBROUTE_USERS,
    API_PREFIX,
    BOOTSTRAP_ORGANIZER_USER_ID,
    HEADER_ORGANIZER_SYNC,
    MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION,
    ORGANIZER_SYNC_BACKGROUND_VALUE,
    AppEnv,
    OrganizerRole,
    OrganizerUserAction,
)
from backend.database import DatabasePlugin, ManifestRepository
from backend.security.mfa import AdminAuthenticator
from backend.services.organizer_live import OrganizerLiveHub, SessionEndedSignal
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin
from backend.tests.test_admin_routes import (
    TEST_ADMIN_PIN,
    TEST_MFA_SECRET,
    TEST_SECRET_PATH,
    _build_admin_env,
    _database,
)

ADMIN = TEST_SECRET_PATH + API_PREFIX
USERS_PATH = ADMIN + ADMIN_SUBROUTE_USERS
TEST_ADMIN_USERNAME = "event_admin"
TEST_REVEALER_USERNAME = "party_host"
TEST_DB_SUPERADMIN_USERNAME = "org_super_owner"
TEST_ADMIN_PIN_VALUE = "EventAdmin#26"
TEST_REVEALER_PIN_VALUE = "PartyHost#26"
TEST_REPLACEMENT_PIN = "EventAdmin#27"
ORIGIN_TEST = "http://testserver"
ORIGIN_LIVE = "https://testserver"
BROWSER_HEADERS = {"X-Requested-With": "XMLHttpRequest"}
ONBOARDING_KEYS = {
    "user_id",
    "username",
    "role",
    "role_label",
    "portal_path",
    "pin",
    "mfa_secret",
    "provisioning_uri",
}


@dataclass(frozen=True)
class UsersRouteEnvironment:
    """One isolated app and the state needed to assert route behavior."""

    settings: AppSettings
    repository: ManifestRepository
    database: InMemoryDatabasePlugin
    app: FastAPI
    authenticator: AdminAuthenticator
    live_hubs: list[OrganizerLiveHub]


async def _build_users_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    live: bool = False,
    trust_proxy_headers: bool = False,
) -> UsersRouteEnvironment:
    settings, repository, _ = await _build_admin_env(tmp_path)
    settings = settings.model_copy(
        update={
            "app_env": AppEnv.LIVE if live else AppEnv.TEST,
            "trust_proxy_headers": trust_proxy_headers,
        }
    )
    database = _database(repository)
    authenticator = AdminAuthenticator(settings=settings, pbkdf2_iterations=1_000)
    captured_hubs: list[OrganizerLiveHub] = []

    class CapturingOrganizerLiveHub(OrganizerLiveHub):
        def __init__(
            self,
            *,
            database: DatabasePlugin,
            settings: AppSettings,
            max_connections_per_session: int = MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION,
        ) -> None:
            super().__init__(
                database=database,
                settings=settings,
                max_connections_per_session=max_connections_per_session,
            )
            captured_hubs.append(self)

    monkeypatch.setattr(main_module, "OrganizerLiveHub", CapturingOrganizerLiveHub)
    app = main_module.create_app(
        settings=settings,
        database=database,
        admin_authenticator=authenticator,
        pbkdf2_iterations=1_000,
    )
    return UsersRouteEnvironment(
        settings=settings,
        repository=repository,
        database=database,
        app=app,
        authenticator=authenticator,
        live_hubs=captured_hubs,
    )


def _client(app: FastAPI, *, live: bool = False) -> httpx.AsyncClient:
    origin = ORIGIN_LIVE if live else ORIGIN_TEST
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=origin,
        headers={**BROWSER_HEADERS, "Origin": origin},
    )


async def _close(environment: UsersRouteEnvironment) -> None:
    await environment.repository.close()


async def _read_users_page(
    client: httpx.AsyncClient,
    *,
    background: bool = False,
) -> dict[str, Any]:
    headers = {HEADER_ORGANIZER_SYNC: ORGANIZER_SYNC_BACKGROUND_VALUE} if background else None
    response = await client.get(USERS_PATH, headers=headers)
    assert response.status_code == HTTPStatus.OK, response.text
    return cast(dict[str, Any], response.json())


async def _login(
    client: httpx.AsyncClient,
    *,
    username: str,
    pin: str,
    totp_code: str,
) -> httpx.Response:
    return await client.post(
        ADMIN,
        data={"username": username, "admin_pin": pin, "totp_code": totp_code},
    )


async def _login_bootstrap(client: httpx.AsyncClient) -> None:
    response = await _login(
        client,
        username="superadmin",
        pin=TEST_ADMIN_PIN,
        totp_code=pyotp.TOTP(TEST_MFA_SECRET).now(),
    )
    assert response.status_code == HTTPStatus.OK, response.text


async def _create_user(
    client: httpx.AsyncClient,
    *,
    username: str,
    role: OrganizerRole,
    pin: str,
    confirm_environment: str | None = None,
) -> dict[str, Any]:
    page = await _read_users_page(client)
    submission = cast(dict[str, str], page["submissions"])[ADMIN_SUBROUTE_USERS]
    data = {
        "user_action": OrganizerUserAction.CREATE.value,
        "username": username,
        "role": role.value,
        "pin": pin,
        "submission_id": submission,
    }
    if confirm_environment is not None:
        data["confirm_environment"] = confirm_environment
    response = await client.post(USERS_PATH, data=data)
    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json() == {"destination": TEST_SECRET_PATH + ADMIN_SUBROUTE_USERS}
    onboarding_page = await _read_users_page(client)
    onboarding = onboarding_page["onboarding"]
    assert onboarding is not None
    return cast(dict[str, Any], onboarding)


def _user_row(payload: dict[str, Any], username: str) -> dict[str, Any]:
    rows = cast(list[dict[str, Any]], payload["users"])
    for row in rows:
        if row["username"] == username:
            return row
    raise AssertionError(f"No organizer row for {username!r}")


def _mutation_form(
    payload: dict[str, Any],
    row: dict[str, Any],
    action: OrganizerUserAction,
    *,
    role: OrganizerRole | None = None,
    pin: str | None = None,
) -> dict[str, str]:
    updated_at = row["updated_at"]
    assert isinstance(updated_at, str)
    submission = cast(dict[str, str], payload["submissions"])[ADMIN_SUBROUTE_USERS]
    form = {
        "user_action": action.value,
        "user_id": str(row["user_id"]),
        "expected_updated_at": updated_at,
        "submission_id": submission,
    }
    if role is not None:
        form["role"] = role.value
    if pin is not None:
        form["pin"] = pin
    return form


def test_organizer_user_action_values_are_stable() -> None:
    assert tuple(action.value for action in OrganizerUserAction) == (
        "create",
        "set_role",
        "reset_pin",
        "rotate_mfa",
        "enable",
        "disable",
        "delete",
    )


async def test_admin_users_route_supports_lifecycle_onboarding_and_web_login(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = await _build_users_environment(tmp_path, monkeypatch)
    try:
        async with _client(environment.app) as bootstrap_client:
            await _login_bootstrap(bootstrap_client)
            page = await _read_users_page(bootstrap_client)
            create_form = {
                "user_action": OrganizerUserAction.CREATE.value,
                "username": TEST_ADMIN_USERNAME,
                "role": OrganizerRole.ADMIN.value,
                "pin": TEST_ADMIN_PIN_VALUE,
                "submission_id": cast(dict[str, str], page["submissions"])[ADMIN_SUBROUTE_USERS],
            }
            created = await bootstrap_client.post(USERS_PATH, data=create_form)
            assert created.status_code == HTTPStatus.OK
            assert created.json() == {"destination": TEST_SECRET_PATH + ADMIN_SUBROUTE_USERS}

            background = await _read_users_page(bootstrap_client, background=True)
            assert background["onboarding"] is None
            assert background["submissions"] == {}

            foreground = await _read_users_page(bootstrap_client)
            onboarding = cast(dict[str, Any], foreground["onboarding"])
            assert set(onboarding) == ONBOARDING_KEYS
            assert onboarding["username"] == TEST_ADMIN_USERNAME
            assert onboarding["role"] == OrganizerRole.ADMIN.value
            assert onboarding["portal_path"] == TEST_SECRET_PATH
            assert onboarding["pin"] == TEST_ADMIN_PIN_VALUE
            assert onboarding["mfa_secret"]
            assert cast(str, onboarding["provisioning_uri"]).startswith("otpauth://")
            assert (await _read_users_page(bootstrap_client))["onboarding"] is None

            revealer_onboarding = await _create_user(
                bootstrap_client,
                username=TEST_REVEALER_USERNAME,
                role=OrganizerRole.REVEALER,
                pin=TEST_REVEALER_PIN_VALUE,
            )
            assert set(revealer_onboarding) == ONBOARDING_KEYS
            assert revealer_onboarding["pin"] == TEST_REVEALER_PIN_VALUE
            assert revealer_onboarding["mfa_secret"] is None
            assert revealer_onboarding["provisioning_uri"] is None

            async with _client(environment.app) as revealer_client:
                revealer_login = await _login(
                    revealer_client,
                    username=TEST_REVEALER_USERNAME,
                    pin=TEST_REVEALER_PIN_VALUE,
                    totp_code="",
                )
                assert revealer_login.status_code == HTTPStatus.OK
                assert revealer_login.json() == {"destination": TEST_SECRET_PATH + "/pairings"}

            async with _client(environment.app) as admin_client:
                admin_login = await _login(
                    admin_client,
                    username=TEST_ADMIN_USERNAME,
                    pin=TEST_ADMIN_PIN_VALUE,
                    totp_code=pyotp.TOTP(cast(str, onboarding["mfa_secret"])).now(),
                )
                assert admin_login.status_code == HTTPStatus.OK
                assert admin_login.json() == {"destination": TEST_SECRET_PATH}

                empty_username = await _login(
                    admin_client,
                    username="",
                    pin=TEST_ADMIN_PIN_VALUE,
                    totp_code="",
                )
                assert empty_username.status_code == HTTPStatus.UNAUTHORIZED
    finally:
        await _close(environment)


async def test_admin_login_limits_username_and_ip_failures_independently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = await _build_users_environment(
        tmp_path,
        monkeypatch,
        trust_proxy_headers=True,
    )
    try:
        async with _client(environment.app) as bootstrap_client:
            await _login_bootstrap(bootstrap_client)
            await _create_user(
                bootstrap_client,
                username=TEST_ADMIN_USERNAME,
                role=OrganizerRole.ADMIN,
                pin=TEST_ADMIN_PIN_VALUE,
            )

        async with _client(environment.app) as login_client:
            for index in range(5):
                failed = await login_client.post(
                    ADMIN,
                    headers={"X-Forwarded-For": f"198.51.100.{index + 1}"},
                    data={
                        "username": TEST_ADMIN_USERNAME,
                        "admin_pin": "WrongPassword#26",
                        "totp_code": "000000",
                    },
                )
                assert failed.status_code == HTTPStatus.UNAUTHORIZED

            limited_ip = "198.51.100.6"
            limited = await login_client.post(
                ADMIN,
                headers={"X-Forwarded-For": limited_ip},
                data={
                    "username": TEST_ADMIN_USERNAME,
                    "admin_pin": "WrongPassword#26",
                    "totp_code": "000000",
                },
            )
            assert limited.status_code == HTTPStatus.TOO_MANY_REQUESTS

            bootstrap = await login_client.post(
                ADMIN,
                headers={"X-Forwarded-For": limited_ip},
                data={
                    "username": environment.settings.admin_username,
                    "admin_pin": TEST_ADMIN_PIN,
                    "totp_code": pyotp.TOTP(TEST_MFA_SECRET).at(int(time.time()) + 30),
                },
            )
            assert bootstrap.status_code == HTTPStatus.OK
            assert bootstrap.json() == {"destination": TEST_SECRET_PATH}
    finally:
        await _close(environment)


@pytest.mark.parametrize(
    "action",
    [
        OrganizerUserAction.DISABLE,
        OrganizerUserAction.RESET_PIN,
        OrganizerUserAction.ROTATE_MFA,
        OrganizerUserAction.SET_ROLE,
        OrganizerUserAction.DELETE,
    ],
)
async def test_admin_user_mutations_immediately_revoke_session_and_live_subscription(
    action: OrganizerUserAction,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = await _build_users_environment(tmp_path, monkeypatch)
    try:
        async with _client(environment.app) as bootstrap_client:
            await _login_bootstrap(bootstrap_client)
            onboarding = await _create_user(
                bootstrap_client,
                username=TEST_ADMIN_USERNAME,
                role=OrganizerRole.ADMIN,
                pin=TEST_ADMIN_PIN_VALUE,
            )

            async with _client(environment.app) as admin_client:
                login = await _login(
                    admin_client,
                    username=TEST_ADMIN_USERNAME,
                    pin=TEST_ADMIN_PIN_VALUE,
                    totp_code=pyotp.TOTP(cast(str, onboarding["mfa_secret"])).now(),
                )
                assert login.status_code == HTTPStatus.OK
                token = admin_client.cookies.get(ADMIN_SESSION_COOKIE_NAME)
                assert token is not None
                page = await _read_users_page(bootstrap_client)
                row = _user_row(page, TEST_ADMIN_USERNAME)
                form = _mutation_form(
                    page,
                    row,
                    action,
                    role=OrganizerRole.COORDINATOR
                    if action is OrganizerUserAction.SET_ROLE
                    else None,
                    pin=TEST_REPLACEMENT_PIN if action is OrganizerUserAction.RESET_PIN else None,
                )
                assert len(environment.live_hubs) == 1
                async with environment.live_hubs[0].subscribe(token) as subscription:
                    mutated = await bootstrap_client.post(USERS_PATH, data=form)
                    assert mutated.status_code == HTTPStatus.OK, mutated.text
                    ended = await asyncio.wait_for(subscription.queue.get(), timeout=2.0)
                    assert isinstance(ended, SessionEndedSignal)

                rejected = await admin_client.get(ADMIN)
                assert rejected.status_code == HTTPStatus.UNAUTHORIZED
    finally:
        await _close(environment)


async def test_admin_users_route_rejects_replay_duplicate_and_stale_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = await _build_users_environment(tmp_path, monkeypatch)
    try:
        async with _client(environment.app) as client:
            await _login_bootstrap(client)
            missing = await client.post(
                USERS_PATH,
                data={
                    "user_action": OrganizerUserAction.CREATE.value,
                    "username": TEST_ADMIN_USERNAME,
                    "role": OrganizerRole.ADMIN.value,
                    "pin": TEST_ADMIN_PIN_VALUE,
                },
            )
            assert missing.status_code == HTTPStatus.CONFLICT

            page = await _read_users_page(client)
            create_form = {
                "user_action": OrganizerUserAction.CREATE.value,
                "username": TEST_ADMIN_USERNAME,
                "role": OrganizerRole.ADMIN.value,
                "pin": TEST_ADMIN_PIN_VALUE,
                "submission_id": cast(dict[str, str], page["submissions"])[ADMIN_SUBROUTE_USERS],
            }
            created = await client.post(USERS_PATH, data=create_form)
            assert created.status_code == HTTPStatus.OK
            replayed = await client.post(USERS_PATH, data=create_form)
            assert replayed.status_code == HTTPStatus.CONFLICT

            page = await _read_users_page(client)
            duplicate_form = {
                **create_form,
                "submission_id": cast(dict[str, str], page["submissions"])[ADMIN_SUBROUTE_USERS],
            }
            duplicate = await client.post(USERS_PATH, data=duplicate_form)
            assert duplicate.status_code == HTTPStatus.CONFLICT

            page = await _read_users_page(client)
            row = _user_row(page, TEST_ADMIN_USERNAME)
            stale_form = _mutation_form(page, row, OrganizerUserAction.DISABLE)
            stale_form["expected_updated_at"] = datetime(2000, 1, 1, tzinfo=UTC).isoformat()
            stale = await client.post(USERS_PATH, data=stale_form)
            assert stale.status_code == HTTPStatus.CONFLICT
    finally:
        await _close(environment)


async def test_admin_users_route_rejects_naive_expected_updated_at(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = await _build_users_environment(tmp_path, monkeypatch)
    try:
        async with _client(environment.app) as client:
            await _login_bootstrap(client)
            await _create_user(
                client,
                username=TEST_ADMIN_USERNAME,
                role=OrganizerRole.ADMIN,
                pin=TEST_ADMIN_PIN_VALUE,
            )
            page = await _read_users_page(client)
            row = _user_row(page, TEST_ADMIN_USERNAME)
            form = _mutation_form(page, row, OrganizerUserAction.DISABLE)
            updated_at = datetime.fromisoformat(str(form["expected_updated_at"]))
            form["expected_updated_at"] = updated_at.replace(tzinfo=None).isoformat()

            response = await client.post(USERS_PATH, data=form)

            assert response.status_code == HTTPStatus.BAD_REQUEST, response.text
            current_page = await _read_users_page(client)
            assert _user_row(current_page, TEST_ADMIN_USERNAME)["enabled"] is True
    finally:
        await _close(environment)


@pytest.mark.parametrize(
    "action",
    [
        OrganizerUserAction.DISABLE,
        OrganizerUserAction.RESET_PIN,
        OrganizerUserAction.ROTATE_MFA,
        OrganizerUserAction.SET_ROLE,
        OrganizerUserAction.DELETE,
    ],
)
async def test_bootstrap_organizer_cannot_be_mutated(
    action: OrganizerUserAction,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = await _build_users_environment(tmp_path, monkeypatch)
    try:
        async with _client(environment.app) as client:
            await _login_bootstrap(client)
            page = await _read_users_page(client)
            assert any(
                item["user_id"] == BOOTSTRAP_ORGANIZER_USER_ID
                for item in cast(list[dict[str, Any]], page["users"])
            )
            response = await client.post(
                USERS_PATH,
                data={
                    "user_action": action.value,
                    "user_id": BOOTSTRAP_ORGANIZER_USER_ID,
                    "role": OrganizerRole.ADMIN.value,
                    "pin": TEST_REPLACEMENT_PIN,
                    "expected_updated_at": datetime.now(UTC).isoformat(),
                    "submission_id": cast(dict[str, str], page["submissions"])[
                        ADMIN_SUBROUTE_USERS
                    ],
                },
            )
            assert response.status_code == HTTPStatus.CONFLICT
    finally:
        await _close(environment)


@pytest.mark.parametrize(
    "action",
    [OrganizerUserAction.DISABLE, OrganizerUserAction.SET_ROLE, OrganizerUserAction.DELETE],
)
async def test_database_superadmin_cannot_disable_demote_or_delete_self(
    action: OrganizerUserAction,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = await _build_users_environment(tmp_path, monkeypatch)
    try:
        async with _client(environment.app) as bootstrap_client:
            await _login_bootstrap(bootstrap_client)
            onboarding = await _create_user(
                bootstrap_client,
                username=TEST_DB_SUPERADMIN_USERNAME,
                role=OrganizerRole.SUPERADMIN,
                pin=TEST_ADMIN_PIN_VALUE,
            )

            async with _client(environment.app) as owner_client:
                login = await _login(
                    owner_client,
                    username=TEST_DB_SUPERADMIN_USERNAME,
                    pin=TEST_ADMIN_PIN_VALUE,
                    totp_code=pyotp.TOTP(cast(str, onboarding["mfa_secret"])).now(),
                )
                assert login.status_code == HTTPStatus.OK
                page = await _read_users_page(owner_client)
                row = _user_row(page, TEST_DB_SUPERADMIN_USERNAME)
                form = _mutation_form(
                    page,
                    row,
                    action,
                    role=OrganizerRole.ADMIN if action is OrganizerUserAction.SET_ROLE else None,
                )
                response = await owner_client.post(USERS_PATH, data=form)
                assert response.status_code == HTTPStatus.CONFLICT
    finally:
        await _close(environment)


@pytest.mark.parametrize(
    ("username", "role", "pin"),
    [
        ("superadmin", OrganizerRole.ADMIN, TEST_ADMIN_PIN_VALUE),
        ("invalid username", OrganizerRole.ADMIN, TEST_ADMIN_PIN_VALUE),
        (TEST_ADMIN_USERNAME, OrganizerRole.ADMIN, "short"),
    ],
)
async def test_admin_users_route_rejects_invalid_create_fields(
    username: str,
    role: OrganizerRole,
    pin: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = await _build_users_environment(tmp_path, monkeypatch)
    try:
        async with _client(environment.app) as client:
            await _login_bootstrap(client)
            page = await _read_users_page(client)
            response = await client.post(
                USERS_PATH,
                data={
                    "user_action": OrganizerUserAction.CREATE.value,
                    "username": username,
                    "role": role.value,
                    "pin": pin,
                    "submission_id": cast(dict[str, str], page["submissions"])[
                        ADMIN_SUBROUTE_USERS
                    ],
                },
            )
            assert response.status_code == HTTPStatus.BAD_REQUEST
    finally:
        await _close(environment)


async def test_live_admin_user_mutation_requires_matching_environment_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = await _build_users_environment(tmp_path, monkeypatch, live=True)
    try:
        async with _client(environment.app, live=True) as client:
            await _login_bootstrap(client)
            page = await _read_users_page(client)
            response = await client.post(
                USERS_PATH,
                data={
                    "user_action": OrganizerUserAction.CREATE.value,
                    "username": TEST_ADMIN_USERNAME,
                    "role": OrganizerRole.ADMIN.value,
                    "pin": TEST_ADMIN_PIN_VALUE,
                    "submission_id": cast(dict[str, str], page["submissions"])[
                        ADMIN_SUBROUTE_USERS
                    ],
                },
            )
            assert response.status_code == HTTPStatus.BAD_REQUEST
    finally:
        await _close(environment)
