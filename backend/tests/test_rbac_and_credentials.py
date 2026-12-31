"""Contracts for organizer roles, credentials, and authenticated storage values."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from backend.constants import (
    BOOTSTRAP_ORGANIZER_USER_ID,
    DEFAULT_ADMIN_USERNAME,
    MIN_SECRET_LENGTH,
    ORGANIZER_MFA_AAD,
    ORGANIZER_PIN_MAX_LENGTH,
    ORGANIZER_PIN_MIN_LENGTH,
    ORGANIZER_PIN_VERIFIER_BYTES,
    ORGANIZER_ROLE_LABELS,
    ORGANIZER_ROLE_SUMMARIES,
    ORGANIZER_ROLE_VALUES,
    ORGANIZER_USER_ID_HEX_BYTES,
    ORGANIZER_USER_ID_PREFIX,
    ORGANIZER_USERNAME_MAX_LENGTH,
    ORGANIZER_USERNAME_MIN_LENGTH,
    ORGANIZER_USERS_TABLE,
    USER_ROLE_LABELS,
    WATCHED_MONGO_COLLECTIONS,
    AppEnv,
    DatabaseChangeDomain,
    EmailCampaignKind,
    OrganizerRole,
    UserRole,
)
from backend.models.domain import OrganizerUser
from backend.security.crypto import CryptoDecryptionError
from backend.security.organizer_credentials import (
    create_pin_verifier,
    generate_organizer_user_id,
    normalize_organizer_username,
    open_organizer_mfa_secret,
    perform_dummy_pin_verification,
    seal_organizer_mfa_secret,
    validate_organizer_pin,
    verify_pin_verifier,
)
from backend.security.rbac import (
    FOLLOWUP_CAMPAIGN_KINDS,
    ROLE_PERMISSIONS,
    Permission,
    permissions_for_role,
    role_has_permission,
    role_home_subroute,
    role_requires_mfa,
)

PBKDF2_TEST_ITERATIONS = 1_000
VALID_ORGANIZER_PIN = "correct-horse-27"
VALID_MFA_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
MASTER_KEY = "m" * MIN_SECRET_LENGTH

ADMIN_PERMISSIONS = frozenset(
    {
        Permission.VIEW_OVERVIEW,
        Permission.VIEW_ACTIVITY,
        Permission.VIEW_SETUP,
        Permission.MANAGE_REGISTRATIONS,
        Permission.INITIALIZE_DRAW,
        Permission.VIEW_EMAIL,
        Permission.SEND_FOLLOWUP_CAMPAIGNS,
        Permission.SEND_ALL_CAMPAIGNS,
        Permission.VIEW_ACTIONS,
        Permission.UPDATE_CHECK_IN_STATUS,
        Permission.RESET_PARTICIPANT_STATUS,
        Permission.EXPORT_STATUS_WORKBOOKS,
    }
)
COORDINATOR_PERMISSIONS = frozenset(
    {
        Permission.VIEW_OVERVIEW,
        Permission.VIEW_ACTIVITY,
        Permission.VIEW_EMAIL,
        Permission.SEND_FOLLOWUP_CAMPAIGNS,
        Permission.VIEW_ACTIONS,
        Permission.UPDATE_CHECK_IN_STATUS,
        Permission.EXPORT_STATUS_WORKBOOKS,
    }
)


def _valid_organizer_user(**overrides: object) -> OrganizerUser:
    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    values: dict[str, object] = {
        "user_id": BOOTSTRAP_ORGANIZER_USER_ID,
        "username": DEFAULT_ADMIN_USERNAME,
        "role": OrganizerRole.ADMIN,
        "pin_verifier": b"v" * ORGANIZER_PIN_VERIFIER_BYTES,
        "sealed_mfa_secret": b"sealed-secret",
        "credential_revision": 1,
        "last_totp_counter": 0,
        "created_at": created_at,
        "updated_at": created_at + timedelta(seconds=1),
    }
    values.update(overrides)
    return OrganizerUser.model_validate(values)


def test_role_values_labels_and_summaries_are_complete() -> None:
    assert tuple(role.value for role in OrganizerRole) == (
        "superadmin",
        "admin",
        "coordinator",
        "revealer",
    )
    assert tuple(role.value for role in OrganizerRole) == ORGANIZER_ROLE_VALUES
    assert tuple(role.value for role in UserRole) == (*ORGANIZER_ROLE_VALUES, "participant")
    assert ORGANIZER_ROLE_LABELS == {
        OrganizerRole.SUPERADMIN: "Super Admin",
        OrganizerRole.ADMIN: "Event Admin",
        OrganizerRole.COORDINATOR: "Coordinator",
        OrganizerRole.REVEALER: "Reveal Host",
    }
    expected_user_labels: dict[UserRole, str] = {
        UserRole(role.value): label for role, label in ORGANIZER_ROLE_LABELS.items()
    }
    expected_user_labels[UserRole.PARTICIPANT] = "Participant"
    assert expected_user_labels == USER_ROLE_LABELS
    assert set(ORGANIZER_ROLE_SUMMARIES) == set(OrganizerRole)
    assert all(summary.strip() for summary in ORGANIZER_ROLE_SUMMARIES.values())


def test_user_storage_domain_constants_are_registered() -> None:
    assert ORGANIZER_USERS_TABLE == "organizer_users"
    assert ORGANIZER_USERS_TABLE in WATCHED_MONGO_COLLECTIONS
    assert DatabaseChangeDomain.USERS.value == "users"


def test_superadmin_has_every_permission() -> None:
    expected = frozenset(Permission)

    assert ROLE_PERMISSIONS[OrganizerRole.SUPERADMIN] == expected
    assert permissions_for_role(OrganizerRole.SUPERADMIN) == expected
    assert all(role_has_permission(OrganizerRole.SUPERADMIN, permission) for permission in expected)


def test_admin_has_exact_event_administration_permissions() -> None:
    permissions = ROLE_PERMISSIONS[OrganizerRole.ADMIN]
    excluded = frozenset(
        {
            Permission.FORCE_REINITIALIZE_DRAW,
            Permission.DOWNLOAD_CAMPAIGN_DRAFTS,
            Permission.CONFIRM_DIRECT_REVEAL,
            Permission.MANAGE_SETTINGS,
            Permission.EDIT_PAIRINGS,
            Permission.VIEW_REVEAL_BOARD,
            Permission.EXPORT_PAIRINGS_WORKBOOK,
            Permission.MANAGE_USERS,
        }
    )

    assert permissions == ADMIN_PERMISSIONS
    assert permissions.isdisjoint(excluded)
    assert permissions_for_role(OrganizerRole.ADMIN) == ADMIN_PERMISSIONS
    assert all(role_has_permission(OrganizerRole.ADMIN, permission) for permission in permissions)
    assert all(not role_has_permission(OrganizerRole.ADMIN, permission) for permission in excluded)


def test_coordinator_has_only_the_coordinator_subset() -> None:
    permissions = ROLE_PERMISSIONS[OrganizerRole.COORDINATOR]

    assert permissions == COORDINATOR_PERMISSIONS
    assert permissions < ROLE_PERMISSIONS[OrganizerRole.ADMIN]
    assert permissions_for_role(OrganizerRole.COORDINATOR) == COORDINATOR_PERMISSIONS


def test_revealer_can_only_view_the_reveal_board() -> None:
    expected = frozenset({Permission.VIEW_REVEAL_BOARD})

    assert ROLE_PERMISSIONS[OrganizerRole.REVEALER] == expected
    assert permissions_for_role(OrganizerRole.REVEALER) == expected
    assert role_has_permission(OrganizerRole.REVEALER, Permission.VIEW_REVEAL_BOARD)
    assert not role_has_permission(OrganizerRole.REVEALER, Permission.EXPORT_PAIRINGS_WORKBOOK)
    assert all(
        not role_has_permission(OrganizerRole.REVEALER, permission)
        for permission in Permission
        if permission != Permission.VIEW_REVEAL_BOARD
    )


def test_followup_campaign_kinds_are_bounded_to_followups() -> None:
    expected = frozenset(
        {
            EmailCampaignKind.REMINDERS,
            EmailCampaignKind.DISPATCH_REQUEST,
            EmailCampaignKind.DISPATCH_REMINDERS,
            EmailCampaignKind.RECEIPT_REQUEST,
            EmailCampaignKind.RECEIPT_REMINDERS,
            EmailCampaignKind.REVEAL_DAY,
            EmailCampaignKind.EVENT_THANK_YOU,
        }
    )

    assert expected == FOLLOWUP_CAMPAIGN_KINDS
    assert EmailCampaignKind.INVITES not in FOLLOWUP_CAMPAIGN_KINDS
    assert EmailCampaignKind.UNREVEALED_FALLBACK not in FOLLOWUP_CAMPAIGN_KINDS


def test_role_mfa_and_home_subroutes_are_explicit() -> None:
    assert not role_requires_mfa(OrganizerRole.REVEALER)
    assert role_home_subroute(OrganizerRole.REVEALER) == "/pairings"

    for role in (
        OrganizerRole.SUPERADMIN,
        OrganizerRole.ADMIN,
        OrganizerRole.COORDINATOR,
    ):
        assert role_requires_mfa(role)
        assert role_home_subroute(role) == ""


def test_organizer_username_normalization() -> None:
    assert (ORGANIZER_USERNAME_MIN_LENGTH, ORGANIZER_USERNAME_MAX_LENGTH) == (3, 32)
    assert normalize_organizer_username("  Event.Admin-01  ") == "event.admin-01"
    assert normalize_organizer_username("a" * ORGANIZER_USERNAME_MIN_LENGTH) == (
        "a" * ORGANIZER_USERNAME_MIN_LENGTH
    )
    assert normalize_organizer_username("a" * ORGANIZER_USERNAME_MAX_LENGTH) == (
        "a" * ORGANIZER_USERNAME_MAX_LENGTH
    )


@pytest.mark.parametrize(
    "username",
    [
        "ab",
        "a" * 33,
        ".admin",
        "admin-",
        "event admin",
        "$ne",
        "admin' OR 1=1",
    ],
)
def test_organizer_username_rejects_unsafe_values(username: str) -> None:
    with pytest.raises(ValueError, match=r".+"):
        normalize_organizer_username(username)


def test_organizer_pin_accepts_printable_length_boundaries() -> None:
    validate_organizer_pin("p" * ORGANIZER_PIN_MIN_LENGTH)
    validate_organizer_pin("!" * ORGANIZER_PIN_MAX_LENGTH)


@pytest.mark.parametrize(
    "pin",
    [
        "",
        " " * ORGANIZER_PIN_MIN_LENGTH,
        "p" * (ORGANIZER_PIN_MIN_LENGTH - 1),
        "p" * (ORGANIZER_PIN_MAX_LENGTH + 1),
        "valid\x00pin",
        "valid\npin",
    ],
)
def test_organizer_pin_rejects_blank_control_or_out_of_range_values(pin: str) -> None:
    with pytest.raises(ValueError, match=r".+"):
        validate_organizer_pin(pin)


def test_organizer_user_ids_are_unique_lowercase_hex_suffixes() -> None:
    assert ORGANIZER_USER_ID_PREFIX == "org_"
    first = generate_organizer_user_id()
    second = generate_organizer_user_id()

    for user_id in (first, second):
        assert user_id.startswith(ORGANIZER_USER_ID_PREFIX)
        suffix = user_id.removeprefix(ORGANIZER_USER_ID_PREFIX)
        assert len(suffix) == ORGANIZER_USER_ID_HEX_BYTES * 2
        assert suffix == suffix.lower()
        assert all(character in "0123456789abcdef" for character in suffix)
    assert first != second


def test_pin_verifier_uses_random_salts_and_rejects_invalid_values() -> None:
    first = create_pin_verifier(VALID_ORGANIZER_PIN, iterations=PBKDF2_TEST_ITERATIONS)
    second = create_pin_verifier(VALID_ORGANIZER_PIN, iterations=PBKDF2_TEST_ITERATIONS)

    assert len(first) == ORGANIZER_PIN_VERIFIER_BYTES
    assert len(second) == ORGANIZER_PIN_VERIFIER_BYTES
    assert first != second
    assert verify_pin_verifier(
        VALID_ORGANIZER_PIN,
        first,
        iterations=PBKDF2_TEST_ITERATIONS,
    )
    assert not verify_pin_verifier(
        "wrong-pin",
        first,
        iterations=PBKDF2_TEST_ITERATIONS,
    )
    assert not verify_pin_verifier("", first, iterations=PBKDF2_TEST_ITERATIONS)

    corrupted = bytearray(first)
    corrupted[-1] ^= 1
    assert not verify_pin_verifier(
        VALID_ORGANIZER_PIN,
        bytes(corrupted),
        iterations=PBKDF2_TEST_ITERATIONS,
    )
    assert not verify_pin_verifier(
        VALID_ORGANIZER_PIN,
        first[:-1],
        iterations=PBKDF2_TEST_ITERATIONS,
    )


def test_dummy_pin_verification_runs_without_error() -> None:
    perform_dummy_pin_verification(iterations=PBKDF2_TEST_ITERATIONS)


def test_mfa_secret_sealing_round_trips_normalized_base32() -> None:
    assert isinstance(ORGANIZER_MFA_AAD, bytes)
    assert ORGANIZER_MFA_AAD
    sealed = seal_organizer_mfa_secret(
        " jbsw y3dp ehpk 3pxp jbsw y3dp ehpk 3pxp ",
        MASTER_KEY,
        user_id=BOOTSTRAP_ORGANIZER_USER_ID,
        environment=AppEnv.TEST,
        iterations=PBKDF2_TEST_ITERATIONS,
    )

    assert isinstance(sealed, bytes)
    assert (
        open_organizer_mfa_secret(
            sealed,
            MASTER_KEY,
            user_id=BOOTSTRAP_ORGANIZER_USER_ID,
            environment=AppEnv.TEST,
            iterations=PBKDF2_TEST_ITERATIONS,
        )
        == VALID_MFA_SECRET
    )


def test_mfa_secret_sealing_rejects_invalid_base32() -> None:
    with pytest.raises(ValueError, match=r".+"):
        seal_organizer_mfa_secret(
            "not-a-base32-secret!",
            MASTER_KEY,
            user_id=BOOTSTRAP_ORGANIZER_USER_ID,
            environment=AppEnv.TEST,
            iterations=PBKDF2_TEST_ITERATIONS,
        )


@pytest.mark.parametrize(
    ("user_id", "environment", "master_key"),
    [
        ("org_0123456789abcdefabcd", AppEnv.TEST, MASTER_KEY),
        (BOOTSTRAP_ORGANIZER_USER_ID, AppEnv.LIVE, MASTER_KEY),
        (BOOTSTRAP_ORGANIZER_USER_ID, AppEnv.TEST, "k" * MIN_SECRET_LENGTH),
    ],
)
def test_mfa_secret_open_fails_closed_for_different_context(
    user_id: str,
    environment: AppEnv,
    master_key: str,
) -> None:
    sealed = seal_organizer_mfa_secret(
        VALID_MFA_SECRET,
        MASTER_KEY,
        user_id=BOOTSTRAP_ORGANIZER_USER_ID,
        environment=AppEnv.TEST,
        iterations=PBKDF2_TEST_ITERATIONS,
    )

    with pytest.raises(CryptoDecryptionError):
        open_organizer_mfa_secret(
            sealed,
            master_key,
            user_id=user_id,
            environment=environment,
            iterations=PBKDF2_TEST_ITERATIONS,
        )


def test_mfa_secret_open_fails_closed_for_tampered_or_truncated_bytes() -> None:
    sealed = seal_organizer_mfa_secret(
        VALID_MFA_SECRET,
        MASTER_KEY,
        user_id=BOOTSTRAP_ORGANIZER_USER_ID,
        environment=AppEnv.TEST,
        iterations=PBKDF2_TEST_ITERATIONS,
    )
    tampered = bytearray(sealed)
    tampered[-1] ^= 1

    for ciphertext in (bytes(tampered), sealed[:-1]):
        with pytest.raises(CryptoDecryptionError):
            open_organizer_mfa_secret(
                ciphertext,
                MASTER_KEY,
                user_id=BOOTSTRAP_ORGANIZER_USER_ID,
                environment=AppEnv.TEST,
                iterations=PBKDF2_TEST_ITERATIONS,
            )


def test_revealer_user_does_not_store_mfa_state() -> None:
    user = _valid_organizer_user(
        role=OrganizerRole.REVEALER,
        sealed_mfa_secret=None,
        last_totp_counter=None,
    )

    assert user.role == OrganizerRole.REVEALER
    assert user.sealed_mfa_secret is None
    assert user.last_totp_counter is None


@pytest.mark.parametrize(
    ("sealed_mfa_secret", "last_totp_counter"),
    [(b"sealed-secret", None), (None, 0)],
)
def test_revealer_user_rejects_mfa_state(
    sealed_mfa_secret: bytes | None,
    last_totp_counter: int | None,
) -> None:
    with pytest.raises(ValidationError):
        _valid_organizer_user(
            role=OrganizerRole.REVEALER,
            sealed_mfa_secret=sealed_mfa_secret,
            last_totp_counter=last_totp_counter,
        )


@pytest.mark.parametrize(
    "role",
    [OrganizerRole.ADMIN, OrganizerRole.COORDINATOR, OrganizerRole.SUPERADMIN],
)
def test_mfa_roles_require_a_sealed_secret(role: OrganizerRole) -> None:
    user = _valid_organizer_user(role=role, sealed_mfa_secret=b"sealed-secret")

    assert user.sealed_mfa_secret == b"sealed-secret"
    with pytest.raises(ValidationError):
        _valid_organizer_user(role=role, sealed_mfa_secret=None)


@pytest.mark.parametrize(
    "overrides",
    [
        {"credential_revision": 0},
        {"last_totp_counter": -1},
        {"updated_at": datetime(2025, 12, 31, tzinfo=UTC)},
    ],
)
def test_organizer_user_rejects_invalid_revision_counter_or_timestamps(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        _valid_organizer_user(**overrides)
