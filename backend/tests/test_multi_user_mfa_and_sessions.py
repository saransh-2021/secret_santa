"""Focused contracts for multi-user organizer authentication and sessions."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from datetime import datetime

import pyotp
import pytest
from pydantic import SecretStr

import backend.security.mfa as mfa_module
from backend.constants import (
    BOOTSTRAP_ORGANIZER_USER_ID,
    DEFAULT_ADMIN_USERNAME,
    MIN_SECRET_LENGTH,
    TOTP_INTERVAL_SECONDS,
    AppEnv,
    OrganizerRole,
)
from backend.security.mfa import (
    AdminAuthenticator,
    AdminSessionManager,
    AuthenticatedOrganizer,
)
from backend.services.organizer_users import (
    OrganizerOnboardingBundle,
    change_organizer_user_role,
    create_organizer_user,
    delete_organizer_user,
    reset_organizer_user_pin,
    rotate_organizer_user_mfa,
    set_organizer_user_enabled,
)
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin

PBKDF2_TEST_ITERATIONS = 1_000
TEST_PIN = "correct-horse-27"
TEST_REPLACEMENT_PIN = "replacement-pin-27"
TEST_MFA_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
TEST_MASTER_KEY = "m" * MIN_SECRET_LENGTH
TEST_SESSION_SECRET = "s" * MIN_SECRET_LENGTH
TEST_BOOTSTRAP_USERNAME = "org_bootstrap_admin"
FIXED_TIME = 1_765_440_000.0


def _settings(*, use_pin_hash: bool = False) -> AppSettings:
    pin_hash = hashlib.sha256(TEST_PIN.encode()).hexdigest() if use_pin_hash else ""
    return AppSettings(
        _env_file=None,
        app_env=AppEnv.TEST,
        admin_username=TEST_BOOTSTRAP_USERNAME,
        admin_pin=SecretStr("" if use_pin_hash else TEST_PIN),
        admin_pin_hash=SecretStr(pin_hash),
        admin_mfa_secret=SecretStr(TEST_MFA_SECRET),
        master_encryption_key=SecretStr(TEST_MASTER_KEY),
        admin_session_secret=SecretStr(TEST_SESSION_SECRET),
    )


async def _create_user(
    settings: AppSettings,
    database: InMemoryDatabasePlugin,
    *,
    username: str,
    role: OrganizerRole,
) -> OrganizerOnboardingBundle:
    return await create_organizer_user(
        settings,
        database,
        username=username,
        role=role,
        pin=TEST_PIN,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )


def _totp_code(secret: str) -> str:
    return pyotp.TOTP(secret).at(int(FIXED_TIME))


def test_legacy_session_and_sync_authentication_defaults_remain_compatible() -> None:
    settings = _settings()
    authenticator = AdminAuthenticator(
        settings=settings,
        clock=lambda: FIXED_TIME,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    token = authenticator.sessions.create_session_token()

    session = authenticator.sessions.active_session(token, touch=False)
    assert session is not None
    assert session.user_id == BOOTSTRAP_ORGANIZER_USER_ID
    assert session.username == DEFAULT_ADMIN_USERNAME
    assert session.role is OrganizerRole.SUPERADMIN
    assert session.is_bootstrap is True
    assert session.credential_revision == 1
    assert authenticator.authenticate(
        candidate_pin=TEST_PIN,
        candidate_totp=_totp_code(TEST_MFA_SECRET),
    )
    assert not authenticator.authenticate(
        candidate_pin=TEST_PIN,
        candidate_totp=_totp_code(TEST_MFA_SECRET),
    )


@pytest.mark.parametrize("use_pin_hash", [False, True])
async def test_authenticate_user_accepts_trimmed_case_insensitive_bootstrap_identity(
    use_pin_hash: bool,
) -> None:
    settings = _settings(use_pin_hash=use_pin_hash)
    authenticator = AdminAuthenticator(
        settings=settings,
        clock=lambda: FIXED_TIME,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    authenticated = await authenticator.authenticate_user(
        username=f"  {settings.admin_username.upper()}  ",
        candidate_pin=TEST_PIN,
        candidate_totp=_totp_code(TEST_MFA_SECRET),
    )

    assert authenticated == AuthenticatedOrganizer(
        user_id=BOOTSTRAP_ORGANIZER_USER_ID,
        username=settings.admin_username,
        role=OrganizerRole.SUPERADMIN,
        is_bootstrap=True,
        credential_revision=1,
    )
    assert (
        await authenticator.authenticate_user(
            username=settings.admin_username,
            candidate_pin=TEST_PIN,
            candidate_totp=_totp_code(TEST_MFA_SECRET),
        )
        is None
    )


@pytest.mark.parametrize("role", [OrganizerRole.ADMIN, OrganizerRole.COORDINATOR])
async def test_database_mfa_authentication_persists_anti_replay_counter(
    role: OrganizerRole,
) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    bundle = await _create_user(
        settings,
        database,
        username=f"org_{role.value}",
        role=role,
    )
    assert bundle.mfa_secret is not None
    code = _totp_code(bundle.mfa_secret)
    authenticator = AdminAuthenticator(
        settings=settings,
        clock=lambda: FIXED_TIME,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    wrong_pin = await authenticator.authenticate_user(
        username=bundle.user.username,
        candidate_pin="wrong-organizer-pin",
        candidate_totp=code,
        database=database,
    )
    assert wrong_pin is None
    before_counter = await database.organizer_users.get_by_id(bundle.user.user_id)
    assert before_counter is not None
    assert before_counter.last_totp_counter is None

    authenticated = await authenticator.authenticate_user(
        username=bundle.user.username,
        candidate_pin=TEST_PIN,
        candidate_totp=code,
        database=database,
    )
    assert authenticated == AuthenticatedOrganizer(
        user_id=bundle.user.user_id,
        username=bundle.user.username,
        role=role,
        is_bootstrap=False,
        credential_revision=1,
    )
    persisted = await database.organizer_users.get_by_id(bundle.user.user_id)
    assert persisted is not None
    assert persisted.last_totp_counter == int(FIXED_TIME) // TOTP_INTERVAL_SECONDS

    restarted_authenticator = AdminAuthenticator(
        settings=settings,
        clock=lambda: FIXED_TIME,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    assert (
        await restarted_authenticator.authenticate_user(
            username=bundle.user.username,
            candidate_pin=TEST_PIN,
            candidate_totp=code,
            database=database,
        )
        is None
    )


async def test_database_authentication_offloads_pin_and_mfa_crypto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    bundle = await _create_user(
        settings,
        database,
        username="org_thread_login",
        role=OrganizerRole.ADMIN,
    )
    assert bundle.mfa_secret is not None
    offloaded: list[str] = []

    async def record_to_thread(
        function: Callable[..., object], /, *args: object, **kwargs: object
    ) -> object:
        offloaded.append(function.__name__)
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", record_to_thread)
    authenticator = AdminAuthenticator(
        settings=settings,
        clock=lambda: FIXED_TIME,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    authenticated = await authenticator.authenticate_user(
        username=bundle.user.username,
        candidate_pin=TEST_PIN,
        candidate_totp=_totp_code(bundle.mfa_secret),
        database=database,
    )

    assert authenticated is not None
    assert offloaded == ["verify_pin_verifier", "open_organizer_mfa_secret"]


async def test_database_revealer_authenticates_with_pin_only() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    bundle = await _create_user(
        settings,
        database,
        username="org_reveal_login",
        role=OrganizerRole.REVEALER,
    )
    authenticator = AdminAuthenticator(
        settings=settings,
        clock=lambda: FIXED_TIME,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    authenticated = await authenticator.authenticate_user(
        username=bundle.user.username,
        candidate_pin=TEST_PIN,
        candidate_totp="",
        database=database,
    )
    assert authenticated == AuthenticatedOrganizer(
        user_id=bundle.user.user_id,
        username=bundle.user.username,
        role=OrganizerRole.REVEALER,
        is_bootstrap=False,
        credential_revision=1,
    )
    assert (
        await authenticator.authenticate_user(
            username=bundle.user.username,
            candidate_pin=TEST_PIN,
            candidate_totp="123456",
            database=database,
        )
        is None
    )
    assert (
        await authenticator.authenticate_user(
            username=bundle.user.username,
            candidate_pin="wrong-organizer-pin",
            candidate_totp="",
            database=database,
        )
        is None
    )


@pytest.mark.parametrize("username", ["org_unknown", "$ne", " "])
async def test_failed_lookups_run_dummy_pin_verification(
    username: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    dummy_calls: list[int] = []

    def record_dummy_pin_verification(*, iterations: int = PBKDF2_TEST_ITERATIONS) -> None:
        dummy_calls.append(iterations)

    monkeypatch.setattr(
        mfa_module,
        "perform_dummy_pin_verification",
        record_dummy_pin_verification,
    )
    authenticator = AdminAuthenticator(
        settings=settings,
        clock=lambda: FIXED_TIME,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    assert (
        await authenticator.authenticate_user(
            username=username,
            candidate_pin=TEST_PIN,
            candidate_totp="123456",
            database=database,
        )
        is None
    )
    assert dummy_calls == [PBKDF2_TEST_ITERATIONS]


async def test_disabled_user_and_wrong_bootstrap_pin_run_dummy_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    bundle = await _create_user(
        settings,
        database,
        username="org_disabled_login",
        role=OrganizerRole.ADMIN,
    )
    disabled = await set_organizer_user_enabled(
        settings,
        database,
        user_id=bundle.user.user_id,
        enabled=False,
        expected_updated_at=bundle.user.updated_at,
    )
    dummy_calls: list[int] = []

    def record_dummy_pin_verification(*, iterations: int = PBKDF2_TEST_ITERATIONS) -> None:
        dummy_calls.append(iterations)

    monkeypatch.setattr(
        mfa_module,
        "perform_dummy_pin_verification",
        record_dummy_pin_verification,
    )
    authenticator = AdminAuthenticator(
        settings=settings,
        clock=lambda: FIXED_TIME,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    assert (
        await authenticator.authenticate_user(
            username=disabled.username,
            candidate_pin=TEST_PIN,
            candidate_totp="123456",
            database=database,
        )
        is None
    )
    assert (
        await authenticator.authenticate_user(
            username=settings.admin_username,
            candidate_pin="wrong-bootstrap-pin",
            candidate_totp=_totp_code(TEST_MFA_SECRET),
            database=database,
        )
        is None
    )
    assert dummy_calls == [PBKDF2_TEST_ITERATIONS, PBKDF2_TEST_ITERATIONS]


async def _invalidate_user_session(
    settings: AppSettings,
    database: InMemoryDatabasePlugin,
    *,
    operation: str,
    user_id: str,
    updated_at: datetime,
) -> None:
    if operation == "disable":
        await set_organizer_user_enabled(
            settings,
            database,
            user_id=user_id,
            enabled=False,
            expected_updated_at=updated_at,
        )
    elif operation == "delete":
        await delete_organizer_user(
            settings,
            database,
            user_id=user_id,
            expected_updated_at=updated_at,
        )
    elif operation == "role":
        await change_organizer_user_role(
            settings,
            database,
            user_id=user_id,
            new_role=OrganizerRole.COORDINATOR,
            expected_updated_at=updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        )
    elif operation == "pin":
        await reset_organizer_user_pin(
            settings,
            database,
            user_id=user_id,
            new_pin=TEST_REPLACEMENT_PIN,
            expected_updated_at=updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        )
    else:
        await rotate_organizer_user_mfa(
            settings,
            database,
            user_id=user_id,
            expected_updated_at=updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        )


@pytest.mark.parametrize("operation", ["disable", "delete", "role", "pin", "mfa"])
async def test_revalidate_session_evicts_changed_database_user(operation: str) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    bundle = await _create_user(
        settings,
        database,
        username=f"org_session_{operation}",
        role=OrganizerRole.ADMIN,
    )
    authenticator = AdminAuthenticator(
        settings=settings,
        clock=lambda: FIXED_TIME,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    token = authenticator.sessions.create_session_token(
        user_id=bundle.user.user_id,
        username=bundle.user.username,
        role=bundle.user.role,
        is_bootstrap=False,
        credential_revision=bundle.user.credential_revision,
    )
    active = await authenticator.sessions.revalidate_session(
        token,
        database=database,
        touch=False,
    )
    assert active is not None
    assert active.user_id == bundle.user.user_id

    await _invalidate_user_session(
        settings,
        database,
        operation=operation,
        user_id=bundle.user.user_id,
        updated_at=bundle.user.updated_at,
    )

    assert (
        await authenticator.sessions.revalidate_session(
            token,
            database=database,
            touch=False,
        )
        is None
    )
    assert authenticator.sessions.active_session(token, touch=False) is None


async def test_revalidate_session_keeps_valid_bootstrap_and_database_sessions() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    bundle = await _create_user(
        settings,
        database,
        username="org_session_active",
        role=OrganizerRole.COORDINATOR,
    )
    manager = AdminSessionManager(
        secret_key=TEST_SESSION_SECRET,
        clock=lambda: FIXED_TIME,
    )
    bootstrap_token = manager.create_session_token()
    user_token = manager.create_session_token(
        user_id=bundle.user.user_id,
        username=bundle.user.username,
        role=bundle.user.role,
        is_bootstrap=False,
        credential_revision=bundle.user.credential_revision,
    )

    bootstrap_session = await manager.revalidate_session(
        bootstrap_token,
        database=database,
        touch=False,
    )
    user_session = await manager.revalidate_session(
        user_token,
        database=database,
        touch=False,
    )

    assert bootstrap_session is not None
    assert bootstrap_session.is_bootstrap is True
    assert user_session is not None
    assert user_session.user_id == bundle.user.user_id


async def test_revoke_user_sessions_returns_digests_and_preserves_other_users() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    first = await _create_user(
        settings,
        database,
        username="org_revoke_first",
        role=OrganizerRole.ADMIN,
    )
    second = await _create_user(
        settings,
        database,
        username="org_revoke_second",
        role=OrganizerRole.COORDINATOR,
    )
    manager = AdminSessionManager(secret_key=TEST_SESSION_SECRET)
    first_tokens = (
        manager.create_session_token(
            user_id=first.user.user_id,
            username=first.user.username,
            role=first.user.role,
            is_bootstrap=False,
            credential_revision=first.user.credential_revision,
        ),
        manager.create_session_token(
            user_id=first.user.user_id,
            username=first.user.username,
            role=first.user.role,
            is_bootstrap=False,
            credential_revision=first.user.credential_revision,
        ),
    )
    second_token = manager.create_session_token(
        user_id=second.user.user_id,
        username=second.user.username,
        role=second.user.role,
        is_bootstrap=False,
        credential_revision=second.user.credential_revision,
    )

    revoked = manager.revoke_user_sessions(first.user.user_id)

    assert set(revoked) == {hashlib.sha256(token.encode()).digest() for token in first_tokens}
    assert all(manager.active_session(token) is None for token in first_tokens)
    assert manager.active_session(second_token) is not None
    assert (
        await manager.revalidate_session(
            second_token,
            database=database,
            touch=False,
        )
        is not None
    )
