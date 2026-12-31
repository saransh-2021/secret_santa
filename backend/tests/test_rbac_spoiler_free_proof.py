"""End-to-end proof for spoiler-free, role-scoped organizer access."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from http import HTTPStatus
from io import BytesIO
from typing import Final
from unittest.mock import AsyncMock

import httpx
import openpyxl
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from backend.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SUBROUTE_ACTIONS_PAGE,
    ADMIN_SUBROUTE_ACTIVITY_PAGE,
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
    ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
    ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
    ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_EMAIL_PAGE,
    ADMIN_SUBROUTE_EMAIL_REVIEW,
    ADMIN_SUBROUTE_EVENTS,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_LOGOUT,
    ADMIN_SUBROUTE_PAIRING_EDITOR,
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_SETTINGS,
    ADMIN_SUBROUTE_SETUP_PAGE,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    ADMIN_SUBROUTE_USERS,
    API_PREFIX,
    EXPECTED_INPUT_HEADERS,
    AppEnv,
    CheckInPurpose,
    EmailCampaignKind,
    EmailDeliveryMode,
    OrganizerRole,
    OrganizerTabKey,
    RegistrationAction,
    ResetScope,
)
from backend.database.repository import RelationalManifestRepository
from backend.main import create_app
from backend.models.domain import EnvironmentSettings, ParticipantInput
from backend.security.mfa import AdminAuthenticator
from backend.security.rbac import (
    SUBMISSION_SUBROUTE_PERMISSIONS,
    TAB_PERMISSIONS,
    allowed_organizer_tabs,
    build_admin_route_permission_matrix,
    filter_tab_revisions_for_role,
)
from backend.services.matcher import DrawGenerationBundle, generate_verified_draw
from backend.services.organizer_users import OrganizerOnboardingBundle, create_organizer_user
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin, InMemoryDriver
from backend.tests.test_organizer_sse import open_sse_stream

PBKDF2_TEST_ITERATIONS: Final = 1_000
TEST_SECRET_PATH: Final = "/reveal_yourself/admin/rbac-proof"
ADMIN_API: Final = f"{TEST_SECRET_PATH}{API_PREFIX}"
BASE_URL: Final = "http://testserver"
API_HEADERS: Final = {"Origin": BASE_URL, "X-Requested-With": "XMLHttpRequest"}
TEST_PIN: Final = "org-proof-pin-27"


@dataclass(frozen=True, slots=True)
class RbacEnvironment:
    """One isolated app, draw, user store, and bound role sessions."""

    settings: AppSettings
    repository: RelationalManifestRepository
    bundle: DrawGenerationBundle
    database: InMemoryDatabasePlugin
    authenticator: AdminAuthenticator
    app: FastAPI
    users: dict[OrganizerRole, OrganizerOnboardingBundle]


@dataclass(frozen=True, slots=True)
class ProtectedRequest:
    """One organizer operation and its intentionally bounded request payload."""

    method: str
    path: str
    data: dict[str, str] | None = None


def _participants() -> list[ParticipantInput]:
    """Return a privacy-safe roster used by all RBAC proof cases."""
    return [
        ParticipantInput(
            giver_id="org_001",
            name="johndoe",
            email="org_001@example.test",
            address="Secret Address One",
            phone="+91 9876543210",
            interests="Secret Chess Interest",
            please_avoid="",
        ),
        ParticipantInput(
            giver_id="org_002",
            name="org_recipient_two",
            email="org_002@example.test",
            address="Secret Address Two",
            phone="+91 9876543211",
            interests="Secret Music Interest",
            please_avoid="Secret Avoidance One",
        ),
        ParticipantInput(
            giver_id="org_003",
            name="org_recipient_three",
            email="org_003@example.test",
            address="Secret Address Three",
            phone="+91 9876543212",
            interests="Secret Books Interest",
            please_avoid="",
        ),
    ]


def _settings(*, reveal_date: date) -> AppSettings:
    """Return isolated queue-mode settings with deterministic test-only secrets."""
    return AppSettings(
        _env_file=None,
        app_env=AppEnv.TEST,
        admin_secret_path=TEST_SECRET_PATH,
        admin_username="org_bootstrap",
        admin_pin=SecretStr(TEST_PIN),
        admin_mfa_secret=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr("m" * 48),
        google_script_webhook_url="https://script.google.com/macros/s/rbac/exec",
        google_script_secret=SecretStr("rbac-test-webhook-secret"),
        reveal_date=reveal_date,
        event_timezone="UTC",
        deterministic_seed=2026,
    )


def _participant_workbook() -> bytes:
    """Build one valid roster workbook for draw initialization requests."""
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    assert worksheet is not None
    worksheet.title = "Participants"
    worksheet.append(list(EXPECTED_INPUT_HEADERS))
    for participant in _participants():
        worksheet.append(
            [
                participant.name,
                participant.interests,
                participant.address,
                participant.phone,
                participant.email,
                participant.please_avoid,
            ]
        )
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    return buffer.getvalue()


async def _build_environment(*, reveal_date: date, with_draw: bool = True) -> RbacEnvironment:
    """Create one app with an optional draw and every database organizer role."""
    settings = _settings(reveal_date=reveal_date)
    bundle = generate_verified_draw(
        _participants(), settings, pbkdf2_iterations=PBKDF2_TEST_ITERATIONS
    )
    driver = InMemoryDriver()
    repository = driver.fresh_repository()
    if with_draw:
        await repository.initialize_manifest(bundle.manifest)
    database = InMemoryDatabasePlugin(driver=driver, manifests=repository)
    stored_env = await database.environment_settings.read_environment_settings()
    base_env = EnvironmentSettings.from_app_settings(settings).model_copy(
        update={
            "active_draw_id": bundle.manifest.draw_id if with_draw else None,
            "registration_open": stored_env.registration_open if stored_env is not None else True,
        }
    )
    await database.environment_settings.write_environment_settings(
        base_env,
        expected_updated_at=stored_env.updated_at if stored_env is not None else None,
    )
    users = {
        role: await create_organizer_user(
            settings,
            database,
            username=f"org_{role.value}",
            role=role,
            pin=TEST_PIN,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        )
        for role in OrganizerRole
    }
    authenticator = AdminAuthenticator(
        settings=settings,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=authenticator,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    return RbacEnvironment(
        settings=settings,
        repository=repository,
        bundle=bundle,
        database=database,
        authenticator=authenticator,
        app=app,
        users=users,
    )


def _client(app: FastAPI) -> httpx.AsyncClient:
    """Return a same-origin ASGI client for organizer browser requests."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    )


def _session_token(environment: RbacEnvironment, role: OrganizerRole) -> str:
    """Mint one signed session bound to a created database organizer user."""
    user = environment.users[role].user
    return environment.authenticator.sessions.create_session_token(
        user_id=user.user_id,
        username=user.username,
        role=user.role,
        is_bootstrap=False,
        credential_revision=user.credential_revision,
    )


def _set_role_cookie(
    client: httpx.AsyncClient,
    environment: RbacEnvironment,
    role: OrganizerRole,
) -> str:
    """Install one role-bound cookie and return its backing session token."""
    token = _session_token(environment, role)
    client.cookies.set(ADMIN_SESSION_COOKIE_NAME, token)
    return token


def _submission_id(
    environment: RbacEnvironment,
    token: str,
    subroute: str,
) -> str:
    """Issue the same scoped one-time identifier exposed by organizer pages."""
    session = environment.authenticator.sessions.active_session(token, touch=False)
    assert session is not None
    return session.issue(TEST_SECRET_PATH + subroute)


async def _post(
    client: httpx.AsyncClient,
    environment: RbacEnvironment,
    role: OrganizerRole,
    subroute: str,
    *,
    data: Mapping[str, str] | None = None,
    files: Mapping[str, tuple[str, bytes, str]] | None = None,
) -> httpx.Response:
    """POST one form with a valid fresh submission identifier."""
    token = _set_role_cookie(client, environment, role)
    payload = dict(data or {})
    payload.setdefault(
        "submission_id",
        _submission_id(environment, token, subroute),
    )
    return await client.post(
        f"{ADMIN_API}{subroute}",
        data=payload,
        files=files,
    )


def _admin_operations(app: FastAPI) -> set[tuple[str, str]]:
    """Collect every organizer OpenAPI operation as method and full path."""
    operations: set[tuple[str, str]] = set()
    for path, path_item in app.openapi()["paths"].items():
        if not path.startswith(TEST_SECRET_PATH):
            continue
        for method in path_item:
            normalized = method.upper()
            if normalized in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                operations.add((normalized, path))
    return operations


def _protected_requests(environment: RbacEnvironment) -> list[ProtectedRequest]:
    """Build one concrete request for every protected organizer OpenAPI operation."""
    public_auth = {("POST", ADMIN_API), ("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_LOGOUT}")}
    path_payloads: dict[str, dict[str, str]] = {
        ADMIN_SUBROUTE_SETTINGS: {},
        ADMIN_SUBROUTE_USERS: {},
        ADMIN_SUBROUTE_PAIRING_EDITOR: {
            "giver_id": environment.bundle.manifest.entries[0].giver_id,
            "preference": "any",
        },
        ADMIN_SUBROUTE_TOGGLE_REGISTRATION: {"action": RegistrationAction.OPEN},
        ADMIN_SUBROUTE_INIT_DRAW: {"force_reinitialize": ""},
        ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS: {"force_reinitialize": ""},
        ADMIN_SUBROUTE_EMAIL_ACTION: {
            "email_kind": EmailCampaignKind.REMINDERS,
            "delivery_mode": EmailDeliveryMode.QUEUE,
        },
        ADMIN_SUBROUTE_EMAIL_REVIEW: {},
        ADMIN_SUBROUTE_CHECK_IN_STATUS: {
            "draw_id": environment.bundle.manifest.draw_id,
            "giver_id": environment.bundle.manifest.entries[0].giver_id,
            "purpose": CheckInPurpose.DISPATCH,
            "status_value": "yes",
            "return_to": "actions",
        },
        ADMIN_SUBROUTE_CONFIRM_FALLBACK: {
            "draw_id": environment.bundle.manifest.draw_id,
            "giver_id": environment.bundle.manifest.entries[0].giver_id,
            "confirmed": "true",
        },
        ADMIN_SUBROUTE_RESET_STATUS: {"reset_scope": ResetScope.ALL},
    }
    requests: list[ProtectedRequest] = []
    for method, path in sorted(_admin_operations(environment.app)):
        if (method, path) in public_auth:
            continue
        subroute = path.removeprefix(ADMIN_API).removeprefix(TEST_SECRET_PATH)
        data = path_payloads.get(subroute) if method == "POST" else None
        requests.append(ProtectedRequest(method=method, path=path, data=data))
    return requests


async def _request_with_role(
    client: httpx.AsyncClient,
    environment: RbacEnvironment,
    role: OrganizerRole,
    request: ProtectedRequest,
) -> httpx.Response:
    """Execute one operation with a fresh role-bound token and form identifier."""
    token = _set_role_cookie(client, environment, role)
    if request.method == "GET":
        return await client.get(request.path)
    data = dict(request.data or {})
    subroute = request.path.removeprefix(ADMIN_API)
    if subroute:
        data.setdefault("submission_id", _submission_id(environment, token, subroute))
    return await client.request(request.method, request.path, data=data)


def _known_secrets(environment: RbacEnvironment) -> tuple[str, ...]:
    """Return recipient PIN and private profile values that organizer proof must not expose."""
    profile_values = tuple(
        value
        for participant in _participants()
        for value in (
            participant.address,
            participant.interests,
            participant.please_avoid,
        )
        if value
    )
    return (*environment.bundle.pins_by_giver_id.values(), *profile_values)


def _assert_no_secrets(response: httpx.Response, environment: RbacEnvironment) -> None:
    """Assert no known recipient secret appears in a body or response header."""
    public_projection = response.text + repr(dict(response.headers))
    for secret in _known_secrets(environment):
        assert secret not in public_projection


def _admin_forbidden_operations(environment: RbacEnvironment) -> list[ProtectedRequest]:
    """Return all operations explicitly unavailable to the Event Admin role."""
    requests = [
        ProtectedRequest("GET", f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRINGS_PAGE}"),
        ProtectedRequest("GET", f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}"),
        ProtectedRequest("GET", f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRING_EDITOR}"),
        ProtectedRequest("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRING_EDITOR}"),
        ProtectedRequest("GET", f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}"),
        ProtectedRequest("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_SETTINGS}"),
        ProtectedRequest("GET", f"{ADMIN_API}{ADMIN_SUBROUTE_USERS}"),
        ProtectedRequest("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_USERS}"),
        ProtectedRequest("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_CONFIRM_FALLBACK}"),
        ProtectedRequest(
            "POST",
            f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW}",
            {"force_reinitialize": "true"},
        ),
        ProtectedRequest(
            "POST",
            f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}",
            {"force_reinitialize": "true"},
        ),
    ]
    requests.extend(
        ProtectedRequest(
            "POST",
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            {"email_kind": kind, "delivery_mode": EmailDeliveryMode.ZIP},
        )
        for kind in EmailCampaignKind
    )
    return requests


def _coordinator_forbidden_operations(
    environment: RbacEnvironment,
) -> list[ProtectedRequest]:
    """Return every Event Admin exclusion plus Coordinator-only exclusions."""
    requests = _admin_forbidden_operations(environment)
    requests.extend(
        [
            ProtectedRequest("GET", f"{ADMIN_API}{ADMIN_SUBROUTE_SETUP_PAGE}"),
            ProtectedRequest("GET", f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE}"),
            ProtectedRequest("GET", f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS}"),
            ProtectedRequest("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}"),
            ProtectedRequest("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW}"),
            ProtectedRequest("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}"),
            ProtectedRequest("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_RESET_STATUS}"),
            ProtectedRequest("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_REVIEW}"),
            ProtectedRequest(
                "POST",
                f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
                {"email_kind": EmailCampaignKind.INVITES},
            ),
            ProtectedRequest(
                "POST",
                f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
                {"email_kind": EmailCampaignKind.UNREVEALED_FALLBACK},
            ),
            ProtectedRequest(
                "POST",
                f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
                {"email_kind": EmailCampaignKind.RECEIPT_REQUEST, "force_early": "true"},
            ),
        ]
    )
    return requests


async def test_exports_and_openapi_route_matrix_are_exhaustive() -> None:
    """Every organizer operation has one explicit route-permission matrix entry."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2))

    assert ADMIN_SUBROUTE_USERS == "/users"
    assert SUBMISSION_SUBROUTE_PERMISSIONS
    assert TAB_PERMISSIONS
    assert callable(allowed_organizer_tabs)
    assert callable(filter_tab_revisions_for_role)
    matrix = build_admin_route_permission_matrix(TEST_SECRET_PATH)
    assert set(matrix) == _admin_operations(environment.app)


async def test_unauthenticated_admin_operations_are_all_unauthorized() -> None:
    """Authentication precedes every protected organizer operation."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2))
    async with _client(environment.app) as client:
        for request in _protected_requests(environment):
            response = await client.request(
                request.method,
                request.path,
                data=request.data,
            )
            assert response.status_code == HTTPStatus.UNAUTHORIZED, (
                request.method,
                request.path,
                response.text,
            )


async def test_admin_and_coordinator_forbidden_operations_are_exhaustive() -> None:
    """Role denials are consistent across pages, forms, downloads, and malicious flags."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2))
    original_hash = environment.bundle.manifest.manifest_hash
    async with _client(environment.app) as client:
        for role, requests in (
            (OrganizerRole.ADMIN, _admin_forbidden_operations(environment)),
            (OrganizerRole.COORDINATOR, _coordinator_forbidden_operations(environment)),
        ):
            for request in requests:
                response = await _request_with_role(client, environment, role, request)
                assert response.status_code == HTTPStatus.FORBIDDEN, (
                    role,
                    request.method,
                    request.path,
                    request.data,
                    response.text,
                )

        await environment.repository.set_registration_open(True)
        for participant in _participants():
            await environment.repository.add_registration(
                name=participant.name,
                email=participant.email,
                address=participant.address,
                phone=participant.phone,
                interests=participant.interests,
                please_avoid=participant.please_avoid,
            )
        workbook_files = {
            "excel_file": (
                "participants.xlsx",
                _participant_workbook(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        }
        for subroute, files in (
            (ADMIN_SUBROUTE_INIT_DRAW, workbook_files),
            (ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS, None),
        ):
            response = await _post(
                client,
                environment,
                OrganizerRole.ADMIN,
                subroute,
                data={"force_reinitialize": ""},
                files=files,
            )
            assert response.status_code == HTTPStatus.CONFLICT

    current = await environment.repository.fetch_manifest()
    assert current is not None
    assert current.manifest_hash == original_hash


async def test_admin_and_coordinator_allowed_operations_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permitted pages, exports, status writes, reviews, and queue campaigns remain usable."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2))
    admin_gets = (
        f"{ADMIN_API}",
        f"{ADMIN_API}{ADMIN_SUBROUTE_ACTIVITY_PAGE}",
        f"{ADMIN_API}{ADMIN_SUBROUTE_SETUP_PAGE}",
        f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}",
        f"{ADMIN_API}{ADMIN_SUBROUTE_ACTIONS_PAGE}",
        f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}",
        f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED}",
        f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED}",
        f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS}",
        f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE}",
    )
    coordinator_gets = (
        f"{ADMIN_API}",
        f"{ADMIN_API}{ADMIN_SUBROUTE_ACTIVITY_PAGE}",
        f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_PAGE}",
        f"{ADMIN_API}{ADMIN_SUBROUTE_ACTIONS_PAGE}",
        f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}",
        f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED}",
        f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED}",
    )
    async with _client(environment.app) as client:
        for role, paths in (
            (OrganizerRole.ADMIN, admin_gets),
            (OrganizerRole.COORDINATOR, coordinator_gets),
        ):
            _set_role_cookie(client, environment, role)
            for path in paths:
                response = await client.get(path)
                assert response.status_code == HTTPStatus.OK, (role, path, response.text)

        for role in (OrganizerRole.ADMIN, OrganizerRole.COORDINATOR):
            check_in = await _post(
                client,
                environment,
                role,
                ADMIN_SUBROUTE_CHECK_IN_STATUS,
                data={
                    "draw_id": environment.bundle.manifest.draw_id,
                    "giver_id": environment.bundle.manifest.entries[0].giver_id,
                    "purpose": CheckInPurpose.DISPATCH,
                    "status_value": "yes",
                    "return_to": "actions",
                },
            )
            assert check_in.status_code == HTTPStatus.OK

        toggled = await _post(
            client,
            environment,
            OrganizerRole.ADMIN,
            ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
            data={"action": RegistrationAction.OPEN},
        )
        assert toggled.status_code == HTTPStatus.OK
        reset = await _post(
            client,
            environment,
            OrganizerRole.ADMIN,
            ADMIN_SUBROUTE_RESET_STATUS,
            data={"reset_scope": ResetScope.ALL},
        )
        assert reset.status_code == HTTPStatus.OK

        for role, kind in (
            (OrganizerRole.ADMIN, EmailCampaignKind.INVITES),
            (OrganizerRole.COORDINATOR, EmailCampaignKind.REMINDERS),
            (OrganizerRole.COORDINATOR, EmailCampaignKind.DISPATCH_REQUEST),
            (OrganizerRole.COORDINATOR, EmailCampaignKind.DISPATCH_REMINDERS),
            (OrganizerRole.COORDINATOR, EmailCampaignKind.REVEAL_DAY),
        ):
            queued = await _post(
                client,
                environment,
                role,
                ADMIN_SUBROUTE_EMAIL_ACTION,
                data={
                    "email_kind": kind,
                    "delivery_mode": EmailDeliveryMode.QUEUE,
                },
            )
            assert queued.status_code == HTTPStatus.OK, (role, kind, queued.text)

    now = [100.0]
    monkeypatch.setattr("backend.tests.fakes.time.time", lambda: now[0])
    review_environment = await _build_environment(reveal_date=date(2099, 1, 2))
    giver = review_environment.bundle.manifest.entries[0]
    await review_environment.database.recovery_queue.enqueue_campaign(
        review_environment.bundle.manifest,
        giver_ids=(giver.giver_id,),
        kind=EmailCampaignKind.DISPATCH_REQUEST,
    )
    job = (
        await review_environment.database.recovery_queue.ready_jobs(
            review_environment.bundle.manifest,
            retry_failed=False,
        )
    )[0]
    assert (
        await review_environment.database.recovery_queue.claim(job, retry_failed=False) is not None
    )
    now[0] += 301.0
    async with _client(review_environment.app) as review_client:
        reviewed = await _post(
            review_client,
            review_environment,
            OrganizerRole.ADMIN,
            ADMIN_SUBROUTE_EMAIL_REVIEW,
            data={
                "giver_id": giver.giver_id,
                "email_kind": EmailCampaignKind.DISPATCH_REQUEST,
                "draw_id": review_environment.bundle.manifest.draw_id,
                "review_action": "mark_sent",
            },
        )
        assert reviewed.status_code == HTTPStatus.OK


@pytest.mark.parametrize(
    ("subroute", "from_registrations"),
    [
        (ADMIN_SUBROUTE_INIT_DRAW, False),
        (ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS, True),
    ],
)
async def test_admin_can_initialize_one_draw_without_force(
    subroute: str,
    from_registrations: bool,
) -> None:
    """Event Admin may create the first draw, but not replace an existing one."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2), with_draw=False)
    if from_registrations:
        for participant in _participants():
            await environment.repository.add_registration(
                name=participant.name,
                email=participant.email,
                address=participant.address,
                phone=participant.phone,
                interests=participant.interests,
                please_avoid=participant.please_avoid,
            )
    files = None
    if not from_registrations:
        files = {
            "excel_file": (
                "participants.xlsx",
                _participant_workbook(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        }
    async with _client(environment.app) as client:
        response = await _post(
            client,
            environment,
            OrganizerRole.ADMIN,
            subroute,
            data={"force_reinitialize": ""},
            files=files,
        )
        assert response.status_code == HTTPStatus.OK
    assert await environment.repository.fetch_manifest() is not None


async def test_revealer_is_denied_every_operation_except_explicit_board_contract() -> None:
    """Reveal Host can enter, exit, stream, and read the board, but nothing else."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2))
    allowed = {
        ("GET", f"{ADMIN_API}{ADMIN_SUBROUTE_EVENTS}"),
        ("GET", f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRINGS_PAGE}"),
        ("POST", ADMIN_API),
        ("POST", f"{ADMIN_API}{ADMIN_SUBROUTE_LOGOUT}"),
    }
    async with _client(environment.app) as client:
        for method, path in sorted(_admin_operations(environment.app)):
            if (method, path) in allowed:
                continue
            token = _set_role_cookie(client, environment, OrganizerRole.REVEALER)
            data = {}
            if method == "POST":
                subroute = path.removeprefix(ADMIN_API)
                data["submission_id"] = _submission_id(environment, token, subroute)
            response = await client.request(method, path, data=data)
            assert response.status_code == HTTPStatus.FORBIDDEN, (method, path, response.text)

        token = _set_role_cookie(client, environment, OrganizerRole.REVEALER)
        board = await client.get(f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRINGS_PAGE}")
        assert board.status_code == HTTPStatus.OK
        assert board.json()["locked"] is True
        assert board.json()["pairs"] == []
        assert board.json()["can_export_pairings"] is False
        logout = await client.post(f"{ADMIN_API}{ADMIN_SUBROUTE_LOGOUT}")
        assert logout.status_code == HTTPStatus.OK
        assert token


@pytest.mark.parametrize("reveal_date", [date(2099, 1, 2), date(2000, 1, 2)])
@pytest.mark.parametrize("role", [OrganizerRole.ADMIN, OrganizerRole.COORDINATOR])
async def test_blocked_roles_never_decrypt_or_leak_private_pairing_data(
    reveal_date: date,
    role: OrganizerRole,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past and future payloads cannot make a blocked role enter any decryption path."""
    environment = await _build_environment(reveal_date=reveal_date)
    spies = [
        AsyncMock(side_effect=AssertionError("spoiler decryption was attempted")) for _ in range(5)
    ]
    monkeypatch.setattr("backend.routes.admin.decrypt_pairings_map", spies[0])
    monkeypatch.setattr("backend.routes.pairing_editor.pairing_rows", spies[1])
    monkeypatch.setattr("backend.routes.pairing_editor.plan_reroll", spies[2])
    monkeypatch.setattr("backend.security.crypto.decrypt_recipient_payload", spies[3])
    monkeypatch.setattr("backend.security.crypto.decrypt_participant_pin", spies[4])

    requests = [
        *_protected_requests(environment),
        ProtectedRequest(
            "POST",
            f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW}",
            {"force_reinitialize": "true"},
        ),
        ProtectedRequest(
            "POST",
            f"{ADMIN_API}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}",
            {"force_reinitialize": "true"},
        ),
        ProtectedRequest(
            "POST",
            f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRING_EDITOR}",
            {
                "giver_id": environment.bundle.manifest.entries[0].giver_id,
                "preference": "any",
                "confirmation": "malicious-confirmation",
            },
        ),
    ]
    requests.extend(
        ProtectedRequest(
            "POST",
            f"{ADMIN_API}{ADMIN_SUBROUTE_EMAIL_ACTION}",
            {"email_kind": kind, "delivery_mode": EmailDeliveryMode.ZIP},
        )
        for kind in EmailCampaignKind
    )

    async with _client(environment.app) as client:
        for request in requests:
            if request.path == f"{ADMIN_API}{ADMIN_SUBROUTE_EVENTS}":
                token = _set_role_cookie(client, environment, role)
                async with open_sse_stream(
                    environment.app, request.path, cookie_token=token
                ) as stream:
                    assert stream.status_code == HTTPStatus.OK
                    assert (await stream.next_frame()) is not None
                    public_projection = stream.body_text + repr(stream.headers)
                    for secret in _known_secrets(environment):
                        assert secret not in public_projection
                continue
            response = await _request_with_role(client, environment, role, request)
            _assert_no_secrets(response, environment)

    for spy in spies:
        spy.assert_not_awaited()


async def test_pre_unlock_revealer_never_decrypts_any_pairing_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A locked Reveal Host request returns no board rows and does not touch crypto."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2))
    spies = [AsyncMock(side_effect=AssertionError("locked request decrypted")) for _ in range(5)]
    monkeypatch.setattr("backend.routes.admin.decrypt_pairings_map", spies[0])
    monkeypatch.setattr("backend.routes.pairing_editor.pairing_rows", spies[1])
    monkeypatch.setattr("backend.routes.pairing_editor.plan_reroll", spies[2])
    monkeypatch.setattr("backend.security.crypto.decrypt_recipient_payload", spies[3])
    monkeypatch.setattr("backend.security.crypto.decrypt_participant_pin", spies[4])
    async with _client(environment.app) as client:
        _set_role_cookie(client, environment, OrganizerRole.REVEALER)
        for path in (
            f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRINGS_PAGE}",
            f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}",
            f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRING_EDITOR}",
        ):
            response = await client.get(path)
            _assert_no_secrets(response, environment)
    for spy in spies:
        spy.assert_not_awaited()


@pytest.mark.parametrize("role", [OrganizerRole.SUPERADMIN, OrganizerRole.REVEALER])
async def test_reveal_day_board_and_pairings_export_are_option_one_gated(
    role: OrganizerRole,
) -> None:
    """Reveal Host may see unlocked pairs on the board but never export the workbook."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2))
    board_path = f"{ADMIN_API}{ADMIN_SUBROUTE_PAIRINGS_PAGE}"
    export_path = f"{TEST_SECRET_PATH}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}"
    async with _client(environment.app) as client:
        _set_role_cookie(client, environment, role)
        before = await client.get(board_path)
        assert before.status_code == HTTPStatus.OK
        assert before.json()["locked"] is True
        assert before.json()["pairs"] == []
        assert before.json()["can_export_pairings"] is (role is OrganizerRole.SUPERADMIN)
        assert (await client.get(export_path)).status_code == HTTPStatus.FORBIDDEN

    current_env = await environment.database.environment_settings.read_environment_settings()
    assert current_env is not None
    await environment.database.environment_settings.write_environment_settings(
        current_env.model_copy(update={"reveal_date": date(2000, 1, 2)}),
        expected_updated_at=current_env.updated_at,
    )
    async with _client(environment.app) as client:
        _set_role_cookie(client, environment, role)
        after = await client.get(board_path)
        assert after.status_code == HTTPStatus.OK
        assert after.json()["locked"] is False
        assert after.json()["pairs"]
        assert after.json()["can_export_pairings"] is (role is OrganizerRole.SUPERADMIN)
        exported = await client.get(export_path)
        expected = HTTPStatus.OK if role is OrganizerRole.SUPERADMIN else HTTPStatus.FORBIDDEN
        assert exported.status_code == expected


async def test_submission_tokens_are_scoped_by_role() -> None:
    """Dashboard pages mint only the submissions each organizer role may execute."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2))
    expected = {
        OrganizerRole.SUPERADMIN: {
            ADMIN_SUBROUTE_INIT_DRAW,
            ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
            ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
            ADMIN_SUBROUTE_EMAIL_ACTION,
            ADMIN_SUBROUTE_EMAIL_REVIEW,
            ADMIN_SUBROUTE_RESET_STATUS,
            ADMIN_SUBROUTE_CONFIRM_FALLBACK,
            ADMIN_SUBROUTE_CHECK_IN_STATUS,
        },
        OrganizerRole.ADMIN: {
            ADMIN_SUBROUTE_INIT_DRAW,
            ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
            ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
            ADMIN_SUBROUTE_EMAIL_ACTION,
            ADMIN_SUBROUTE_EMAIL_REVIEW,
            ADMIN_SUBROUTE_RESET_STATUS,
            ADMIN_SUBROUTE_CHECK_IN_STATUS,
        },
        OrganizerRole.COORDINATOR: {
            ADMIN_SUBROUTE_EMAIL_ACTION,
            ADMIN_SUBROUTE_CHECK_IN_STATUS,
        },
    }
    async with _client(environment.app) as client:
        for role, subroutes in expected.items():
            _set_role_cookie(client, environment, role)
            response = await client.get(ADMIN_API)
            assert response.status_code == HTTPStatus.OK
            assert set(response.json()["submissions"]) == subroutes
            assert len(response.json()["submissions"]) == len(subroutes)


async def test_sse_initial_revisions_are_filtered_by_role() -> None:
    """The first live snapshot exposes only tabs available to the authenticated role."""
    environment = await _build_environment(reveal_date=date(2099, 1, 2))
    expected = {
        OrganizerRole.SUPERADMIN: {tab.value for tab in OrganizerTabKey},
        OrganizerRole.REVEALER: {"pairings"},
        OrganizerRole.ADMIN: {"overview", "activity", "setup", "email", "actions"},
        OrganizerRole.COORDINATOR: {"overview", "activity", "email", "actions"},
    }
    revisions: dict[str, str] = {
        tab.value: f"revision-{index}"
        for index, tab in enumerate(allowed_organizer_tabs(OrganizerRole.SUPERADMIN))
    }
    revisions.update(
        {
            "users": "revision-users",
            "settings": "revision-settings",
            "pairings": "revision-pairings",
            "pairing-editor": "revision-editor",
        }
    )

    for role, expected_tabs in expected.items():
        token = _session_token(environment, role)
        assert set(filter_tab_revisions_for_role(revisions, role)) == expected_tabs
        async with open_sse_stream(
            environment.app,
            f"{ADMIN_API}{ADMIN_SUBROUTE_EVENTS}",
            cookie_token=token,
        ) as stream:
            assert stream.status_code == HTTPStatus.OK
            snapshot = await stream.next_frame()
            assert snapshot is not None
            assert snapshot.event == "snapshot"
            assert set(snapshot.data["revisions"]) == expected_tabs
            if role is OrganizerRole.SUPERADMIN:
                assert len(snapshot.data["revisions"]) == 9
                assert "users" in snapshot.data["revisions"]
            else:
                assert "users" not in snapshot.data["revisions"]
