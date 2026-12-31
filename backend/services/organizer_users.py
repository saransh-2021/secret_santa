"""Organizer identity lifecycle operations with guarded credential rotation."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

import pyotp

from backend.constants import (
    BOOTSTRAP_ORGANIZER_USER_ID,
    DEFAULT_ADMIN_USERNAME,
    ORGANIZER_ROLE_LABELS,
    PBKDF2_ITERATIONS,
    TOTP_ISSUER_NAME,
    AppEnv,
    OrganizerRole,
)
from backend.database import (
    DatabasePlugin,
    OrganizerUserConflictError,
    OrganizerUserNotFoundError,
)
from backend.database.interface import utc_now_milliseconds
from backend.models.domain import OrganizerUser, canonical_storage_datetime
from backend.security.crypto import generate_base62_pin
from backend.security.organizer_credentials import (
    create_pin_verifier,
    generate_organizer_user_id,
    normalize_organizer_username,
    seal_organizer_mfa_secret,
    validate_organizer_pin,
)
from backend.security.rbac import role_requires_mfa
from backend.settings import AppSettings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OrganizerOnboardingBundle:
    """One-time plaintext credentials returned after organizer credential changes."""

    user: OrganizerUser
    plaintext_pin: str | None = None
    mfa_secret: str | None = None
    provisioning_uri: str | None = None


@dataclass(frozen=True, slots=True)
class OrganizerUserSummary:
    """Privacy-safe organizer identity data suitable for administration views."""

    user_id: str
    username: str
    role: OrganizerRole
    role_label: str
    enabled: bool
    mfa_required: bool
    is_bootstrap: bool
    credential_revision: int
    created_at: datetime | None
    updated_at: datetime | None


class OrganizerUserValidationError(ValueError):
    """Raised when an organizer identity mutation is not valid."""


class OrganizerSelfLockoutError(RuntimeError):
    """Raised when an organizer mutation would remove or weaken its actor."""


def generate_random_organizer_pin() -> str:
    """Return one cryptographically random printable organizer PIN."""
    return validate_organizer_pin(generate_base62_pin())


def _bootstrap_username(settings: AppSettings) -> str:
    """Return the configured bootstrap username with a compatibility fallback."""
    return getattr(settings, "admin_username", DEFAULT_ADMIN_USERNAME)


def _require_live_confirmation(settings: AppSettings, confirmed_environment: AppEnv | None) -> None:
    """Require an explicit matching environment confirmation for LIVE writes."""
    if settings.is_live and confirmed_environment != AppEnv.LIVE:
        raise OrganizerUserValidationError(
            "LIVE organizer user changes require explicit LIVE confirmation."
        )


def _require_non_bootstrap(user_id: str) -> None:
    """Refuse lifecycle changes to the configured bootstrap identity."""
    if user_id == BOOTSTRAP_ORGANIZER_USER_ID:
        raise OrganizerSelfLockoutError("The bootstrap organizer cannot be changed here.")


async def _current_user_for_mutation(
    database: DatabasePlugin,
    *,
    user_id: str,
    expected_updated_at: datetime,
) -> tuple[OrganizerUser, datetime]:
    """Return a user and canonical version, or reject invalid, missing, or stale state."""
    try:
        expected = canonical_storage_datetime(
            expected_updated_at,
            require_timezone=True,
        )
    except ValueError as exc:
        raise OrganizerUserValidationError(str(exc)) from exc
    current = await database.organizer_users.get_by_id(user_id)
    if current is None:
        raise OrganizerUserNotFoundError()
    if current.updated_at != expected:
        raise OrganizerUserConflictError()
    return current, expected


async def _mfa_onboarding(
    settings: AppSettings,
    *,
    user_id: str,
    username: str,
    pbkdf2_iterations: int,
) -> tuple[str, bytes, str]:
    """Generate, seal, and provision one fresh organizer MFA secret."""
    secret = pyotp.random_base32()
    sealed = await asyncio.to_thread(
        seal_organizer_mfa_secret,
        secret,
        settings.master_encryption_key.get_secret_value(),
        environment=settings.app_env,
        user_id=user_id,
        iterations=pbkdf2_iterations,
    )
    provisioning_uri = pyotp.TOTP(secret).provisioning_uri(
        name=username,
        issuer_name=TOTP_ISSUER_NAME,
    )
    return secret, sealed, provisioning_uri


def _clean_pin(raw_pin: str) -> str:
    """Translate organizer PIN validation failures into the service error type."""
    try:
        return validate_organizer_pin(raw_pin)
    except ValueError as exc:
        raise OrganizerUserValidationError(str(exc)) from exc


def _clean_username(raw_username: str) -> str:
    """Translate organizer username validation failures into the service error type."""
    try:
        return normalize_organizer_username(raw_username)
    except ValueError as exc:
        raise OrganizerUserValidationError(str(exc)) from exc


async def list_organizer_users(
    settings: AppSettings,
    database: DatabasePlugin,
) -> list[OrganizerUserSummary]:
    """List the bootstrap identity followed by database identities sorted by username."""
    bootstrap_username = _bootstrap_username(settings)
    bootstrap = OrganizerUserSummary(
        user_id=BOOTSTRAP_ORGANIZER_USER_ID,
        username=bootstrap_username,
        role=OrganizerRole.SUPERADMIN,
        role_label=ORGANIZER_ROLE_LABELS[OrganizerRole.SUPERADMIN],
        enabled=True,
        mfa_required=True,
        is_bootstrap=True,
        credential_revision=1,
        created_at=None,
        updated_at=None,
    )
    database_users = await database.organizer_users.list_users()
    summaries = [
        OrganizerUserSummary(
            user_id=user.user_id,
            username=user.username,
            role=user.role,
            role_label=ORGANIZER_ROLE_LABELS[user.role],
            enabled=user.enabled,
            mfa_required=role_requires_mfa(user.role),
            is_bootstrap=False,
            credential_revision=user.credential_revision,
            created_at=user.created_at,
            updated_at=user.updated_at,
        )
        for user in sorted(database_users, key=lambda user: user.username)
    ]
    return [bootstrap, *summaries]


async def create_organizer_user(
    settings: AppSettings,
    database: DatabasePlugin,
    *,
    username: str,
    role: OrganizerRole,
    pin: str | None = None,
    actor_user_id: str | None = None,
    confirmed_environment: AppEnv | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> OrganizerOnboardingBundle:
    """Create an organizer and return one-time credentials, rejecting invalid or duplicate data."""
    del actor_user_id
    _require_live_confirmation(settings, confirmed_environment)
    normalized_username = _clean_username(username)
    bootstrap_username = normalize_organizer_username(_bootstrap_username(settings))
    if normalized_username == bootstrap_username:
        raise OrganizerUserValidationError("The bootstrap organizer username is reserved.")

    plaintext_pin = _clean_pin(pin) if pin is not None else generate_random_organizer_pin()
    user_id = generate_organizer_user_id()
    pin_verifier = await asyncio.to_thread(
        create_pin_verifier,
        plaintext_pin,
        iterations=pbkdf2_iterations,
    )
    sealed_mfa_secret: bytes | None = None
    mfa_secret: str | None = None
    provisioning_uri: str | None = None
    if role_requires_mfa(role):
        mfa_secret, sealed_mfa_secret, provisioning_uri = await _mfa_onboarding(
            settings,
            user_id=user_id,
            username=normalized_username,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    now = utc_now_milliseconds()
    user = OrganizerUser(
        user_id=user_id,
        username=normalized_username,
        role=role,
        pin_verifier=pin_verifier,
        sealed_mfa_secret=sealed_mfa_secret,
        created_at=now,
        updated_at=now,
    )
    stored = await database.organizer_users.create_user(user)
    logger.info("Created organizer user_id=%s role=%s", stored.user_id, stored.role.value)
    return OrganizerOnboardingBundle(
        user=stored,
        plaintext_pin=plaintext_pin,
        mfa_secret=mfa_secret,
        provisioning_uri=provisioning_uri,
    )


async def change_organizer_user_role(
    settings: AppSettings,
    database: DatabasePlugin,
    *,
    user_id: str,
    new_role: OrganizerRole,
    expected_updated_at: datetime,
    actor_user_id: str | None = None,
    confirmed_environment: AppEnv | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> OrganizerOnboardingBundle:
    """Change a role and return any new MFA pass, rejecting stale or self-locking writes."""
    _require_live_confirmation(settings, confirmed_environment)
    _require_non_bootstrap(user_id)
    if actor_user_id == user_id and new_role is not OrganizerRole.SUPERADMIN:
        raise OrganizerSelfLockoutError("An organizer cannot demote themselves.")
    current, expected_version = await _current_user_for_mutation(
        database,
        user_id=user_id,
        expected_updated_at=expected_updated_at,
    )
    mfa_secret: str | None = None
    provisioning_uri: str | None = None
    sealed_mfa_secret = current.sealed_mfa_secret
    last_totp_counter = current.last_totp_counter
    if not role_requires_mfa(new_role):
        sealed_mfa_secret = None
        last_totp_counter = None
    elif not role_requires_mfa(current.role):
        mfa_secret, sealed_mfa_secret, provisioning_uri = await _mfa_onboarding(
            settings,
            user_id=current.user_id,
            username=current.username,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        last_totp_counter = None
    updated = current.model_copy(
        update={
            "role": new_role,
            "sealed_mfa_secret": sealed_mfa_secret,
            "last_totp_counter": last_totp_counter,
            "credential_revision": current.credential_revision + 1,
        }
    )
    stored = await database.organizer_users.update_user(
        updated,
        expected_updated_at=expected_version,
    )
    logger.info("Changed organizer role user_id=%s role=%s", stored.user_id, stored.role.value)
    return OrganizerOnboardingBundle(
        user=stored,
        mfa_secret=mfa_secret,
        provisioning_uri=provisioning_uri,
    )


async def set_organizer_user_enabled(
    settings: AppSettings,
    database: DatabasePlugin,
    *,
    user_id: str,
    enabled: bool,
    expected_updated_at: datetime,
    actor_user_id: str | None = None,
    confirmed_environment: AppEnv | None = None,
) -> OrganizerUser:
    """Return the updated user, rejecting stale writes and self-disable requests."""
    _require_live_confirmation(settings, confirmed_environment)
    _require_non_bootstrap(user_id)
    if actor_user_id == user_id and not enabled:
        raise OrganizerSelfLockoutError("An organizer cannot disable themselves.")
    current, expected_version = await _current_user_for_mutation(
        database,
        user_id=user_id,
        expected_updated_at=expected_updated_at,
    )
    stored = await database.organizer_users.update_user(
        current.model_copy(update={"enabled": enabled}),
        expected_updated_at=expected_version,
    )
    logger.info("Updated organizer enabled user_id=%s role=%s", stored.user_id, stored.role.value)
    return stored


async def reset_organizer_user_pin(
    settings: AppSettings,
    database: DatabasePlugin,
    *,
    user_id: str,
    new_pin: str | None = None,
    expected_updated_at: datetime,
    actor_user_id: str | None = None,
    confirmed_environment: AppEnv | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> OrganizerOnboardingBundle:
    """Return a new one-time PIN, rejecting invalid or stale credential writes."""
    _require_live_confirmation(settings, confirmed_environment)
    _require_non_bootstrap(user_id)
    del actor_user_id
    current, expected_version = await _current_user_for_mutation(
        database,
        user_id=user_id,
        expected_updated_at=expected_updated_at,
    )
    plaintext_pin = _clean_pin(new_pin) if new_pin is not None else generate_random_organizer_pin()
    pin_verifier = await asyncio.to_thread(
        create_pin_verifier,
        plaintext_pin,
        iterations=pbkdf2_iterations,
    )
    updated = current.model_copy(
        update={
            "pin_verifier": pin_verifier,
            "credential_revision": current.credential_revision + 1,
        }
    )
    stored = await database.organizer_users.update_user(
        updated,
        expected_updated_at=expected_version,
    )
    logger.info("Reset organizer PIN user_id=%s role=%s", stored.user_id, stored.role.value)
    return OrganizerOnboardingBundle(user=stored, plaintext_pin=plaintext_pin)


async def rotate_organizer_user_mfa(
    settings: AppSettings,
    database: DatabasePlugin,
    *,
    user_id: str,
    expected_updated_at: datetime,
    actor_user_id: str | None = None,
    confirmed_environment: AppEnv | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> OrganizerOnboardingBundle:
    """Return a new MFA pass, rejecting PIN-only roles and stale identity versions."""
    _require_live_confirmation(settings, confirmed_environment)
    _require_non_bootstrap(user_id)
    del actor_user_id
    current, expected_version = await _current_user_for_mutation(
        database,
        user_id=user_id,
        expected_updated_at=expected_updated_at,
    )
    if not role_requires_mfa(current.role):
        raise OrganizerUserValidationError("This organizer role does not require MFA.")
    mfa_secret, sealed_mfa_secret, provisioning_uri = await _mfa_onboarding(
        settings,
        user_id=current.user_id,
        username=current.username,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    updated = current.model_copy(
        update={
            "sealed_mfa_secret": sealed_mfa_secret,
            "last_totp_counter": None,
            "credential_revision": current.credential_revision + 1,
        }
    )
    stored = await database.organizer_users.update_user(
        updated,
        expected_updated_at=expected_version,
    )
    logger.info("Rotated organizer MFA user_id=%s role=%s", stored.user_id, stored.role.value)
    return OrganizerOnboardingBundle(
        user=stored,
        mfa_secret=mfa_secret,
        provisioning_uri=provisioning_uri,
    )


async def delete_organizer_user(
    settings: AppSettings,
    database: DatabasePlugin,
    *,
    user_id: str,
    expected_updated_at: datetime,
    actor_user_id: str | None = None,
    confirmed_environment: AppEnv | None = None,
) -> None:
    """Delete an organizer, rejecting stale versions and self-delete requests."""
    _require_live_confirmation(settings, confirmed_environment)
    _require_non_bootstrap(user_id)
    if actor_user_id == user_id:
        raise OrganizerSelfLockoutError("An organizer cannot delete themselves.")
    current, expected_version = await _current_user_for_mutation(
        database,
        user_id=user_id,
        expected_updated_at=expected_updated_at,
    )
    await database.organizer_users.delete_user(
        current.user_id,
        expected_updated_at=expected_version,
    )
    logger.info("Deleted organizer user_id=%s role=%s", current.user_id, current.role.value)
