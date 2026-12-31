"""Organizer-user storage behavior shared by every database driver."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from backend.constants import (
    ORGANIZER_PIN_VERIFIER_BYTES,
    DatabaseChangeDomain,
    OrganizerRole,
)
from backend.database import (
    DatabaseDriver,
    OrganizerUserConflictError,
    OrganizerUserExistsError,
    OrganizerUserNotFoundError,
    OrganizerUserRepository,
    RelationalDatabase,
)
from backend.database.repository import RelationalManifestRepository
from backend.models.domain import OrganizerUser

CREATED_AT = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
PIN_A = b"a" * ORGANIZER_PIN_VERIFIER_BYTES
PIN_B = b"b" * ORGANIZER_PIN_VERIFIER_BYTES
MFA_A = b"sealed-mfa-a"
MFA_B = b"sealed-mfa-b"


def _user(
    *,
    user_id: str,
    username: str,
    role: OrganizerRole,
    created_at: datetime = CREATED_AT,
    enabled: bool = True,
    pin_verifier: bytes = PIN_A,
    credential_revision: int = 1,
) -> OrganizerUser:
    """Build one valid organizer identity with role-appropriate MFA state."""
    is_revealer = role is OrganizerRole.REVEALER
    return OrganizerUser(
        user_id=user_id,
        username=username,
        role=role,
        pin_verifier=pin_verifier,
        sealed_mfa_secret=None if is_revealer else MFA_A,
        last_totp_counter=None,
        enabled=enabled,
        credential_revision=credential_revision,
        created_at=created_at,
        updated_at=created_at,
    )


@pytest.fixture
def database(driver: DatabaseDriver) -> RelationalDatabase:
    """Build the relational application boundary over the active test driver."""
    return RelationalDatabase(driver, RelationalManifestRepository(driver.committed_store))


@pytest.fixture
def users(database: RelationalDatabase) -> OrganizerUserRepository:
    """Return the organizer-user repository exposed by the database boundary."""
    repository = database.organizer_users
    assert isinstance(repository, OrganizerUserRepository)
    return repository


async def test_create_lookup_and_ordering_contract(users: OrganizerUserRepository) -> None:
    """All roles persist and list results use creation time then username."""
    rows = (
        _user(
            user_id="org_admin_001",
            username="org_z_admin",
            role=OrganizerRole.ADMIN,
        ),
        _user(
            user_id="org_coordinator_001",
            username="org_b_coordinator",
            role=OrganizerRole.COORDINATOR,
            created_at=CREATED_AT + timedelta(seconds=1),
        ),
        _user(
            user_id="org_superadmin_001",
            username="org_a_superadmin",
            role=OrganizerRole.SUPERADMIN,
            created_at=CREATED_AT + timedelta(seconds=1),
        ),
        _user(
            user_id="org_revealer_001",
            username="org_revealer",
            role=OrganizerRole.REVEALER,
            created_at=CREATED_AT + timedelta(seconds=2),
        ),
    )

    for row in rows:
        await users.create_user(row)

    for row in rows:
        assert await users.get_by_id(row.user_id) == row
        assert await users.get_by_username(row.username) == row

    expected = [rows[0], rows[2], rows[1], rows[3]]
    assert await users.list_users() == expected
    revealer = await users.get_by_id("org_revealer_001")
    assert revealer is not None
    assert revealer.sealed_mfa_secret is None
    assert revealer.last_totp_counter is None


async def test_duplicate_identity_or_username_never_overwrites(
    users: OrganizerUserRepository,
) -> None:
    """Both uniqueness rules raise and retain the original row."""
    original = _user(
        user_id="org_admin_duplicate",
        username="johndoe",
        role=OrganizerRole.ADMIN,
    )
    await users.create_user(original)

    duplicate_username = _user(
        user_id="org_coordinator_duplicate",
        username=original.username,
        role=OrganizerRole.COORDINATOR,
    )
    with pytest.raises(OrganizerUserExistsError):
        await users.create_user(duplicate_username)

    duplicate_id = _user(
        user_id=original.user_id,
        username="org_other",
        role=OrganizerRole.SUPERADMIN,
    )
    with pytest.raises(OrganizerUserExistsError):
        await users.create_user(duplicate_id)

    assert await users.get_by_id(original.user_id) == original
    assert await users.get_by_username(original.username) == original
    assert await users.list_users() == [original]


async def test_update_user_compare_and_set_and_credential_transitions(
    users: OrganizerUserRepository,
) -> None:
    """Valid updates advance the version and persist every credential field."""
    created = _user(
        user_id="org_admin_update",
        username="org_admin",
        role=OrganizerRole.ADMIN,
    ).model_copy(update={"last_totp_counter": 100})
    await users.create_user(created)

    expected_updated_at = created.updated_at
    as_revealer = created.model_copy(
        update={
            "role": OrganizerRole.REVEALER,
            "pin_verifier": PIN_B,
            "sealed_mfa_secret": None,
            "last_totp_counter": None,
            "enabled": False,
            "credential_revision": 2,
        }
    )
    await users.update_user(as_revealer, expected_updated_at=expected_updated_at)
    stored_revealer = await users.get_by_id(created.user_id)

    assert stored_revealer is not None
    assert stored_revealer.updated_at > created.updated_at
    assert stored_revealer.role is OrganizerRole.REVEALER
    assert stored_revealer.pin_verifier == PIN_B
    assert stored_revealer.sealed_mfa_secret is None
    assert stored_revealer.last_totp_counter is None
    assert stored_revealer.enabled is False
    assert stored_revealer.credential_revision == 2

    as_coordinator = stored_revealer.model_copy(
        update={
            "username": "org_coordinator",
            "role": OrganizerRole.COORDINATOR,
            "pin_verifier": PIN_A,
            "sealed_mfa_secret": MFA_B,
            "last_totp_counter": None,
            "enabled": True,
            "credential_revision": 3,
        }
    )
    await users.update_user(
        as_coordinator,
        expected_updated_at=stored_revealer.updated_at,
    )
    stored_coordinator = await users.get_by_id(created.user_id)

    assert stored_coordinator is not None
    assert stored_coordinator.updated_at > stored_revealer.updated_at
    assert stored_coordinator.username == "org_coordinator"
    assert stored_coordinator.role is OrganizerRole.COORDINATOR
    assert stored_coordinator.pin_verifier == PIN_A
    assert stored_coordinator.sealed_mfa_secret == MFA_B
    assert stored_coordinator.last_totp_counter is None
    assert stored_coordinator.enabled is True
    assert stored_coordinator.credential_revision == 3

    stale = stored_coordinator.model_copy(update={"enabled": False})
    with pytest.raises(OrganizerUserConflictError):
        await users.update_user(stale, expected_updated_at=created.updated_at)
    assert await users.get_by_id(created.user_id) == stored_coordinator


@pytest.mark.parametrize("operation", ["update", "delete"])
async def test_user_versions_require_timezone_aware_expected_timestamps(
    users: OrganizerUserRepository,
    operation: str,
) -> None:
    """Every repository rejects ambiguous expected versions before a CAS write."""
    created = _user(
        user_id=f"org_naive_{operation}",
        username=f"org_naive_{operation}_user",
        role=OrganizerRole.ADMIN,
    )
    await users.create_user(created)
    naive_updated_at = created.updated_at.replace(tzinfo=None)
    mutation = (
        users.update_user(
            created.model_copy(update={"enabled": False}),
            expected_updated_at=naive_updated_at,
        )
        if operation == "update"
        else users.delete_user(
            created.user_id,
            expected_updated_at=naive_updated_at,
        )
    )

    with pytest.raises(ValueError, match="timezone-aware"):
        await mutation

    assert await users.get_by_id(created.user_id) == created


async def test_update_user_reports_missing_and_username_collisions(
    users: OrganizerUserRepository,
) -> None:
    """Missing identities and colliding renames have distinct failures."""
    first = _user(
        user_id="org_first",
        username="org_first_user",
        role=OrganizerRole.ADMIN,
    )
    second = _user(
        user_id="org_second",
        username="org_second_user",
        role=OrganizerRole.COORDINATOR,
        created_at=CREATED_AT + timedelta(seconds=1),
    )
    await users.create_user(first)
    await users.create_user(second)

    missing = _user(
        user_id="org_missing",
        username="org_missing_user",
        role=OrganizerRole.REVEALER,
    )
    with pytest.raises(OrganizerUserNotFoundError):
        await users.update_user(missing, expected_updated_at=missing.updated_at)

    colliding = first.model_copy(update={"username": second.username})
    with pytest.raises(OrganizerUserExistsError):
        await users.update_user(colliding, expected_updated_at=first.updated_at)

    assert await users.get_by_id(first.user_id) == first
    assert await users.get_by_username(second.username) == second


async def test_delete_user_uses_the_matching_version(users: OrganizerUserRepository) -> None:
    """A delete removes only the still-current user row."""
    created = _user(
        user_id="org_delete",
        username="org_delete_user",
        role=OrganizerRole.SUPERADMIN,
    )
    await users.create_user(created)
    updated = created.model_copy(update={"enabled": False, "credential_revision": 2})
    await users.update_user(updated, expected_updated_at=created.updated_at)
    current = await users.get_by_id(created.user_id)
    assert current is not None

    with pytest.raises(OrganizerUserConflictError):
        await users.delete_user(created.user_id, expected_updated_at=created.updated_at)
    assert await users.get_by_id(created.user_id) == current

    await users.delete_user(created.user_id, expected_updated_at=current.updated_at)
    assert await users.get_by_id(created.user_id) is None
    with pytest.raises(OrganizerUserNotFoundError):
        await users.delete_user(created.user_id, expected_updated_at=current.updated_at)


async def test_advance_totp_counter_is_replay_safe_and_credential_bound(
    users: OrganizerUserRepository,
) -> None:
    """Only a newer counter for an enabled matching MFA user commits."""
    active = _user(
        user_id="org_totp_active",
        username="org_totp_active_user",
        role=OrganizerRole.ADMIN,
    )
    disabled = _user(
        user_id="org_totp_disabled",
        username="org_totp_disabled_user",
        role=OrganizerRole.COORDINATOR,
        enabled=False,
    )
    revealer = _user(
        user_id="org_totp_revealer",
        username="org_totp_revealer_user",
        role=OrganizerRole.REVEALER,
    )
    for row in (active, disabled, revealer):
        await users.create_user(row)

    assert await users.advance_totp_counter(
        active.user_id,
        matched_counter=100,
        expected_credential_revision=active.credential_revision,
    )
    at_100 = await users.get_by_id(active.user_id)
    assert at_100 is not None
    assert at_100.last_totp_counter == 100
    assert at_100.updated_at == active.updated_at
    assert at_100.credential_revision == active.credential_revision

    assert not await users.advance_totp_counter(
        active.user_id,
        matched_counter=100,
        expected_credential_revision=active.credential_revision,
    )
    assert not await users.advance_totp_counter(
        active.user_id,
        matched_counter=99,
        expected_credential_revision=active.credential_revision,
    )
    replayed = await users.get_by_id(active.user_id)
    assert replayed is not None
    assert replayed.last_totp_counter == 100

    assert await users.advance_totp_counter(
        active.user_id,
        matched_counter=101,
        expected_credential_revision=active.credential_revision,
    )
    at_101 = await users.get_by_id(active.user_id)
    assert at_101 is not None
    assert at_101.last_totp_counter == 101
    assert at_101.updated_at == active.updated_at
    assert at_101.credential_revision == active.credential_revision

    assert not await users.advance_totp_counter(
        disabled.user_id,
        matched_counter=100,
        expected_credential_revision=disabled.credential_revision,
    )
    assert not await users.advance_totp_counter(
        active.user_id,
        matched_counter=102,
        expected_credential_revision=active.credential_revision + 1,
    )
    assert not await users.advance_totp_counter(
        revealer.user_id,
        matched_counter=100,
        expected_credential_revision=revealer.credential_revision,
    )
    assert not await users.advance_totp_counter(
        "org_missing",
        matched_counter=100,
        expected_credential_revision=1,
    )
    assert await users.get_by_id(active.user_id) == at_101


async def test_user_mutations_emit_users_without_counter_notifications(
    database: RelationalDatabase,
    users: OrganizerUserRepository,
) -> None:
    """CRUD emits the users domain while counter-only updates remain silent."""
    events: list[DatabaseChangeDomain] = []
    created = _user(
        user_id="org_notifications",
        username="org_notifications_user",
        role=OrganizerRole.ADMIN,
    )

    async with database.subscribe_changes(events.append):
        await users.create_user(created)
        assert DatabaseChangeDomain.USERS in events

        events.clear()
        updated = created.model_copy(update={"credential_revision": 2})
        await users.update_user(updated, expected_updated_at=created.updated_at)
        assert DatabaseChangeDomain.USERS in events
        current = await users.get_by_id(created.user_id)
        assert current is not None

        events.clear()
        assert await users.advance_totp_counter(
            current.user_id,
            matched_counter=100,
            expected_credential_revision=current.credential_revision,
        )
        assert DatabaseChangeDomain.USERS not in events

        events.clear()
        await users.delete_user(current.user_id, expected_updated_at=current.updated_at)
        assert DatabaseChangeDomain.USERS in events
