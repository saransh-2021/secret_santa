"""Focused contracts for organizer identity lifecycle operations."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr

from backend.constants import (
    BOOTSTRAP_ORGANIZER_USER_ID,
    MIN_SECRET_LENGTH,
    ORGANIZER_ROLE_LABELS,
    AppEnv,
    DatabasePluginName,
    OrganizerRole,
)
from backend.database import OrganizerUserConflictError
from backend.models.domain import OrganizerUser
from backend.security.organizer_credentials import (
    open_organizer_mfa_secret,
    validate_organizer_pin,
    verify_pin_verifier,
)
from backend.services.organizer_users import (
    OrganizerOnboardingBundle,
    OrganizerSelfLockoutError,
    OrganizerUserValidationError,
    change_organizer_user_role,
    create_organizer_user,
    delete_organizer_user,
    generate_random_organizer_pin,
    list_organizer_users,
    reset_organizer_user_pin,
    rotate_organizer_user_mfa,
    set_organizer_user_enabled,
)
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin

PBKDF2_TEST_ITERATIONS = 1_000
TEST_PIN = "correct-horse-27"
TEST_MASTER_KEY = "m" * MIN_SECRET_LENGTH
TEST_BOOTSTRAP_USERNAME = "org_bootstrap_admin"
TEST_SESSION_SECRET = "s" * MIN_SECRET_LENGTH
TEST_DATABASE_URL = "memory://secret-santa"
TEST_MFA_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


def _settings(*, environment: AppEnv = AppEnv.TEST) -> AppSettings:
    live_values: dict[str, object] = {}
    if environment is AppEnv.LIVE:
        live_values = {
            "database_plugin": DatabasePluginName.POSTGRES,
            "database_url": SecretStr(TEST_DATABASE_URL),
        }
    return AppSettings(
        _env_file=None,
        app_env=environment,
        admin_username=TEST_BOOTSTRAP_USERNAME,
        admin_pin=SecretStr(TEST_PIN),
        admin_mfa_secret=SecretStr(TEST_MFA_SECRET),
        master_encryption_key=SecretStr(TEST_MASTER_KEY),
        admin_session_secret=SecretStr(TEST_SESSION_SECRET),
        **live_values,
    )


async def _create_user(
    settings: AppSettings,
    database: InMemoryDatabasePlugin,
    *,
    username: str,
    role: OrganizerRole,
    pin: str = TEST_PIN,
) -> OrganizerUser:
    bundle: OrganizerOnboardingBundle = await create_organizer_user(
        settings,
        database,
        username=username,
        role=role,
        pin=pin,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    return bundle.user


async def _run_lockout_mutation(
    settings: AppSettings,
    database: InMemoryDatabasePlugin,
    *,
    operation: str,
    user_id: str,
    expected_updated_at: datetime,
    actor_user_id: str | None = None,
) -> None:
    if operation == "delete":
        await delete_organizer_user(
            settings,
            database,
            user_id=user_id,
            expected_updated_at=expected_updated_at,
            actor_user_id=actor_user_id,
        )
    elif operation == "disable":
        await set_organizer_user_enabled(
            settings,
            database,
            user_id=user_id,
            enabled=False,
            expected_updated_at=expected_updated_at,
            actor_user_id=actor_user_id,
        )
    else:
        await change_organizer_user_role(
            settings,
            database,
            user_id=user_id,
            new_role=OrganizerRole.ADMIN,
            expected_updated_at=expected_updated_at,
            actor_user_id=actor_user_id,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        )


async def test_list_organizer_users_includes_bootstrap_first_then_database_order() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    later = await _create_user(
        settings,
        database,
        username="org_zulu",
        role=OrganizerRole.COORDINATOR,
    )
    earlier = await database.organizer_users.get_by_username("org_zulu")
    assert earlier is not None
    earlier = earlier.model_copy(
        update={
            "username": "org_alpha",
            "created_at": later.created_at - timedelta(seconds=1),
            "updated_at": later.updated_at - timedelta(seconds=1),
        }
    )
    await database.organizer_users.update_user(earlier, expected_updated_at=later.updated_at)
    await _create_user(
        settings,
        database,
        username="org_middle",
        role=OrganizerRole.REVEALER,
    )

    summaries = await list_organizer_users(settings, database)

    bootstrap = summaries[0]
    assert bootstrap.user_id == BOOTSTRAP_ORGANIZER_USER_ID
    assert bootstrap.username == settings.admin_username
    assert bootstrap.role is OrganizerRole.SUPERADMIN
    assert bootstrap.role_label == ORGANIZER_ROLE_LABELS[OrganizerRole.SUPERADMIN]
    assert bootstrap.enabled is True
    assert bootstrap.mfa_required is True
    assert bootstrap.is_bootstrap is True
    assert bootstrap.credential_revision == 1
    assert bootstrap.created_at is None
    assert bootstrap.updated_at is None
    assert [summary.username for summary in summaries[1:]] == sorted(
        summary.username for summary in summaries[1:]
    )


@pytest.mark.parametrize(
    ("role", "pin"),
    [
        (OrganizerRole.ADMIN, TEST_PIN),
        (OrganizerRole.COORDINATOR, None),
        (OrganizerRole.SUPERADMIN, "generated-safe-pin"),
    ],
)
async def test_create_mfa_organizer_returns_one_time_credentials_and_stores_sealed_secret(
    role: OrganizerRole,
    pin: str | None,
) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()

    bundle = await create_organizer_user(
        settings,
        database,
        username=f"org_{role.value}",
        role=role,
        pin=pin,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    assert bundle.plaintext_pin is not None
    assert validate_organizer_pin(bundle.plaintext_pin) == bundle.plaintext_pin
    if pin is not None:
        assert bundle.plaintext_pin == pin
    assert bundle.mfa_secret is not None
    assert bundle.provisioning_uri is not None
    assert bundle.provisioning_uri.startswith("otpauth://totp/")
    assert bundle.mfa_secret in bundle.provisioning_uri
    stored = await database.organizer_users.get_by_id(bundle.user.user_id)
    assert stored == bundle.user
    assert stored is not None
    assert verify_pin_verifier(
        bundle.plaintext_pin,
        stored.pin_verifier,
        iterations=PBKDF2_TEST_ITERATIONS,
    )
    assert stored.sealed_mfa_secret is not None
    assert (
        open_organizer_mfa_secret(
            stored.sealed_mfa_secret,
            TEST_MASTER_KEY,
            environment=AppEnv.TEST,
            user_id=stored.user_id,
            iterations=PBKDF2_TEST_ITERATIONS,
        )
        == bundle.mfa_secret
    )


async def test_create_revealer_returns_only_pin_credentials() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()

    bundle = await create_organizer_user(
        settings,
        database,
        username="org_reveal",
        role=OrganizerRole.REVEALER,
        pin=TEST_PIN,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    assert bundle.plaintext_pin == TEST_PIN
    assert bundle.mfa_secret is None
    assert bundle.provisioning_uri is None
    assert bundle.user.role is OrganizerRole.REVEALER
    assert bundle.user.sealed_mfa_secret is None
    assert bundle.user.last_totp_counter is None


async def test_generate_random_organizer_pin_is_valid() -> None:
    first = generate_random_organizer_pin()
    second = generate_random_organizer_pin()

    assert validate_organizer_pin(first) == first
    assert validate_organizer_pin(second) == second
    assert first != second


async def test_create_rejects_case_insensitive_bootstrap_username() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()

    with pytest.raises(OrganizerUserValidationError):
        await create_organizer_user(
            settings,
            database,
            username=f"  {TEST_BOOTSTRAP_USERNAME.upper()}  ",
            role=OrganizerRole.ADMIN,
            pin=TEST_PIN,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        )

    assert await database.organizer_users.list_users() == []


async def test_live_mutations_require_matching_environment_confirmation() -> None:
    test_settings = _settings()
    live_settings = _settings(environment=AppEnv.LIVE)
    database = InMemoryDatabasePlugin()
    user = await _create_user(
        test_settings,
        database,
        username="org_live_guard",
        role=OrganizerRole.ADMIN,
    )

    operations: tuple[Callable[[], Awaitable[object]], ...] = (
        lambda: create_organizer_user(
            live_settings,
            database,
            username="org_new_live",
            role=OrganizerRole.ADMIN,
            pin=TEST_PIN,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        lambda: change_organizer_user_role(
            live_settings,
            database,
            user_id=user.user_id,
            new_role=OrganizerRole.COORDINATOR,
            expected_updated_at=user.updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        lambda: set_organizer_user_enabled(
            live_settings,
            database,
            user_id=user.user_id,
            enabled=False,
            expected_updated_at=user.updated_at,
        ),
        lambda: reset_organizer_user_pin(
            live_settings,
            database,
            user_id=user.user_id,
            new_pin="replacement-pin-27",
            expected_updated_at=user.updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        lambda: rotate_organizer_user_mfa(
            live_settings,
            database,
            user_id=user.user_id,
            expected_updated_at=user.updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        lambda: delete_organizer_user(
            live_settings,
            database,
            user_id=user.user_id,
            expected_updated_at=user.updated_at,
        ),
    )

    for operation in operations:
        with pytest.raises(OrganizerUserValidationError):
            await operation()
        assert await database.organizer_users.get_by_id(user.user_id) == user
    assert len(await database.organizer_users.list_users()) == 1


async def test_role_change_from_revealer_to_admin_provisions_mfa() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    user = await _create_user(
        settings,
        database,
        username="org_revealer_admin",
        role=OrganizerRole.REVEALER,
    )

    bundle = await change_organizer_user_role(
        settings,
        database,
        user_id=user.user_id,
        new_role=OrganizerRole.ADMIN,
        expected_updated_at=user.updated_at,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    assert bundle.user.role is OrganizerRole.ADMIN
    assert bundle.user.credential_revision == user.credential_revision + 1
    assert bundle.user.sealed_mfa_secret is not None
    assert bundle.plaintext_pin is None
    assert bundle.mfa_secret is not None
    assert bundle.provisioning_uri is not None


async def test_role_change_between_mfa_roles_keeps_sealed_secret() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    user = await _create_user(
        settings,
        database,
        username="org_admin_coordinator",
        role=OrganizerRole.ADMIN,
    )

    bundle = await change_organizer_user_role(
        settings,
        database,
        user_id=user.user_id,
        new_role=OrganizerRole.COORDINATOR,
        expected_updated_at=user.updated_at,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    assert bundle.user.role is OrganizerRole.COORDINATOR
    assert bundle.user.credential_revision == user.credential_revision + 1
    assert bundle.user.sealed_mfa_secret == user.sealed_mfa_secret
    assert bundle.mfa_secret is None
    assert bundle.provisioning_uri is None


async def test_role_change_from_admin_to_revealer_clears_mfa_state() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    user = await _create_user(
        settings,
        database,
        username="org_admin_revealer",
        role=OrganizerRole.ADMIN,
    )
    user = await database.organizer_users.update_user(
        user.model_copy(update={"last_totp_counter": 42}),
        expected_updated_at=user.updated_at,
    )

    bundle = await change_organizer_user_role(
        settings,
        database,
        user_id=user.user_id,
        new_role=OrganizerRole.REVEALER,
        expected_updated_at=user.updated_at,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    assert bundle.user.role is OrganizerRole.REVEALER
    assert bundle.user.credential_revision == user.credential_revision + 1
    assert bundle.user.sealed_mfa_secret is None
    assert bundle.user.last_totp_counter is None
    assert bundle.mfa_secret is None
    assert bundle.provisioning_uri is None


async def test_pin_reset_and_mfa_rotation_increment_credential_revision() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    user = await _create_user(
        settings,
        database,
        username="org_credential_rotation",
        role=OrganizerRole.ADMIN,
    )

    pin_bundle = await reset_organizer_user_pin(
        settings,
        database,
        user_id=user.user_id,
        new_pin="replacement-pin-27",
        expected_updated_at=user.updated_at,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    assert pin_bundle.plaintext_pin == "replacement-pin-27"
    assert pin_bundle.mfa_secret is None
    assert pin_bundle.provisioning_uri is None
    assert pin_bundle.user.credential_revision == user.credential_revision + 1
    assert verify_pin_verifier(
        "replacement-pin-27",
        pin_bundle.user.pin_verifier,
        iterations=PBKDF2_TEST_ITERATIONS,
    )

    mfa_bundle = await rotate_organizer_user_mfa(
        settings,
        database,
        user_id=user.user_id,
        expected_updated_at=pin_bundle.user.updated_at,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    assert mfa_bundle.plaintext_pin is None
    assert mfa_bundle.mfa_secret is not None
    assert mfa_bundle.provisioning_uri is not None
    assert mfa_bundle.user.credential_revision == pin_bundle.user.credential_revision + 1
    assert mfa_bundle.user.sealed_mfa_secret != user.sealed_mfa_secret


async def test_mfa_rotation_rejects_revealer_without_mutating_storage() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    user = await _create_user(
        settings,
        database,
        username="org_reveal_rotate",
        role=OrganizerRole.REVEALER,
    )

    with pytest.raises(OrganizerUserValidationError):
        await rotate_organizer_user_mfa(
            settings,
            database,
            user_id=user.user_id,
            expected_updated_at=user.updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        )

    assert await database.organizer_users.get_by_id(user.user_id) == user


async def test_organizer_user_crypto_runs_in_worker_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    admin = await _create_user(
        settings,
        database,
        username="org_thread_admin",
        role=OrganizerRole.ADMIN,
    )
    revealer = await _create_user(
        settings,
        database,
        username="org_thread_revealer",
        role=OrganizerRole.REVEALER,
    )
    offloaded: list[str] = []

    async def record_to_thread(
        function: Callable[..., object], /, *args: object, **kwargs: object
    ) -> object:
        offloaded.append(function.__name__)
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", record_to_thread)

    await create_organizer_user(
        settings,
        database,
        username="org_thread_create",
        role=OrganizerRole.ADMIN,
        pin=TEST_PIN,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    await change_organizer_user_role(
        settings,
        database,
        user_id=revealer.user_id,
        new_role=OrganizerRole.ADMIN,
        expected_updated_at=revealer.updated_at,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    reset = await reset_organizer_user_pin(
        settings,
        database,
        user_id=admin.user_id,
        new_pin="replacement-pin-27",
        expected_updated_at=admin.updated_at,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )
    await rotate_organizer_user_mfa(
        settings,
        database,
        user_id=reset.user.user_id,
        expected_updated_at=reset.user.updated_at,
        pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
    )

    assert offloaded == [
        "create_pin_verifier",
        "seal_organizer_mfa_secret",
        "seal_organizer_mfa_secret",
        "create_pin_verifier",
        "seal_organizer_mfa_secret",
    ]


@pytest.mark.parametrize(
    "operation",
    [
        "delete",
        "disable",
        "demote",
    ],
)
async def test_bootstrap_user_cannot_be_deleted_disabled_or_demoted(operation: str) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    expected = datetime(2026, 1, 1, tzinfo=UTC)

    with pytest.raises(OrganizerSelfLockoutError):
        await _run_lockout_mutation(
            settings,
            database,
            operation=operation,
            user_id=BOOTSTRAP_ORGANIZER_USER_ID,
            expected_updated_at=expected,
        )

    assert await database.organizer_users.list_users() == []


@pytest.mark.parametrize("operation", ["delete", "disable", "demote"])
async def test_actor_cannot_delete_disable_or_demote_themself(operation: str) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    user = await _create_user(
        settings,
        database,
        username="org_self_guard",
        role=OrganizerRole.SUPERADMIN,
    )

    with pytest.raises(OrganizerSelfLockoutError):
        await _run_lockout_mutation(
            settings,
            database,
            operation=operation,
            user_id=user.user_id,
            expected_updated_at=user.updated_at,
            actor_user_id=user.user_id,
        )

    assert await database.organizer_users.get_by_id(user.user_id) == user


async def test_stale_user_versions_raise_conflict_without_mutating_storage() -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    user = await _create_user(
        settings,
        database,
        username="org_stale_version",
        role=OrganizerRole.ADMIN,
    )
    stale_updated_at = user.updated_at - timedelta(seconds=1)
    operations: tuple[Callable[[], Awaitable[object]], ...] = (
        lambda: change_organizer_user_role(
            settings,
            database,
            user_id=user.user_id,
            new_role=OrganizerRole.COORDINATOR,
            expected_updated_at=stale_updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        lambda: set_organizer_user_enabled(
            settings,
            database,
            user_id=user.user_id,
            enabled=False,
            expected_updated_at=stale_updated_at,
        ),
        lambda: reset_organizer_user_pin(
            settings,
            database,
            user_id=user.user_id,
            new_pin="replacement-pin-27",
            expected_updated_at=stale_updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        lambda: rotate_organizer_user_mfa(
            settings,
            database,
            user_id=user.user_id,
            expected_updated_at=stale_updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        lambda: delete_organizer_user(
            settings,
            database,
            user_id=user.user_id,
            expected_updated_at=stale_updated_at,
        ),
    )

    for operation in operations:
        with pytest.raises(OrganizerUserConflictError):
            await operation()
        assert await database.organizer_users.get_by_id(user.user_id) == user


@pytest.mark.parametrize("operation", ["role", "enable", "pin", "mfa", "delete"])
async def test_user_mutations_reject_naive_expected_updated_at(
    operation: str,
) -> None:
    settings = _settings()
    database = InMemoryDatabasePlugin()
    user = await _create_user(
        settings,
        database,
        username=f"org_naive_{operation}",
        role=OrganizerRole.ADMIN,
    )
    naive_updated_at = user.updated_at.replace(tzinfo=None)
    operations: dict[str, Callable[[], Awaitable[object]]] = {
        "role": lambda: change_organizer_user_role(
            settings,
            database,
            user_id=user.user_id,
            new_role=OrganizerRole.COORDINATOR,
            expected_updated_at=naive_updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        "enable": lambda: set_organizer_user_enabled(
            settings,
            database,
            user_id=user.user_id,
            enabled=False,
            expected_updated_at=naive_updated_at,
        ),
        "pin": lambda: reset_organizer_user_pin(
            settings,
            database,
            user_id=user.user_id,
            new_pin="replacement-pin-27",
            expected_updated_at=naive_updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        "mfa": lambda: rotate_organizer_user_mfa(
            settings,
            database,
            user_id=user.user_id,
            expected_updated_at=naive_updated_at,
            pbkdf2_iterations=PBKDF2_TEST_ITERATIONS,
        ),
        "delete": lambda: delete_organizer_user(
            settings,
            database,
            user_id=user.user_id,
            expected_updated_at=naive_updated_at,
        ),
    }

    with pytest.raises(OrganizerUserValidationError, match="timezone-aware"):
        await operations[operation]()

    assert await database.organizer_users.get_by_id(user.user_id) == user
