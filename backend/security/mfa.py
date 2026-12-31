"""Admin authentication: constant-time PIN check, TOTP MFA with anti-replay, signed cookies."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple

import pyotp
from itsdangerous import BadSignature, SignatureExpired, TimestampSigner

from backend.constants import (
    ADMIN_CLAIM_PREFIX,
    ADMIN_SESSION_MAX_AGE_SECONDS,
    ADMIN_SESSION_SIGNER_SALT,
    BOOTSTRAP_ORGANIZER_USER_ID,
    CHECK_IN_SPECS,
    DEFAULT_ADMIN_SESSION_IDLE_SECONDS,
    DEFAULT_ADMIN_USERNAME,
    DISPATCH_CLAIM_MAX_AGE_SECONDS,
    MAX_ACTIVE_ADMIN_SESSIONS,
    MAX_PENDING_ADMIN_FORMS,
    MAX_SIGNED_TOKEN_LENGTH,
    PBKDF2_ITERATIONS,
    SESSION_NONCE_BYTES,
    SHA256_HEX_LENGTH,
    TOTP_DIGITS,
    TOTP_INTERVAL_SECONDS,
    TOTP_VALID_WINDOW,
    CheckInPurpose,
    OrganizerRole,
)
from backend.security.crypto import CryptoDecryptionError
from backend.security.organizer_credentials import (
    normalize_organizer_username,
    open_organizer_mfa_secret,
    perform_dummy_pin_verification,
    verify_pin_verifier,
)
from backend.security.rbac import role_requires_mfa
from backend.settings import AppSettings

if TYPE_CHECKING:
    from backend.database import DatabasePlugin


class CheckInTokenClaim(NamedTuple):
    """Authenticated (draw_id, giver_id) claim from a verified check-in token."""

    draw_id: str
    giver_id: str


DispatchTokenClaim = CheckInTokenClaim


@dataclass(frozen=True, slots=True)
class AuthenticatedOrganizer:
    """Identity and credential revision established during organizer login."""

    user_id: str
    username: str
    role: OrganizerRole
    is_bootstrap: bool
    credential_revision: int


def _match_totp_counter(mfa_secret: str, candidate_code: str, now_int: int) -> int | None:
    """Return the newest accepted TOTP counter without mutating replay state."""
    cleaned_code = candidate_code.strip().replace(" ", "")
    if len(cleaned_code) != TOTP_DIGITS or not cleaned_code.isdigit():
        return None
    normalized_secret = mfa_secret.strip().replace(" ", "")
    if not normalized_secret:
        return None
    totp = pyotp.TOTP(normalized_secret, digits=TOTP_DIGITS, interval=TOTP_INTERVAL_SECONDS)
    base_counter = now_int // TOTP_INTERVAL_SECONDS
    matched_counter: int | None = None
    for offset in range(-TOTP_VALID_WINDOW, TOTP_VALID_WINDOW + 1):
        counter = base_counter + offset
        if counter >= 0 and hmac.compare_digest(
            totp.at(counter * TOTP_INTERVAL_SECONDS), cleaned_code
        ):
            matched_counter = counter
    return matched_counter


def create_check_in_token(
    *,
    secret_key: str,
    draw_id: str,
    giver_id: str,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
) -> str:
    """Mint a bounded-lifetime token authorizing one check-in purpose for giver_id."""
    if not secret_key:
        if purpose == CheckInPurpose.DISPATCH:
            msg = "Dispatch token secret_key must not be empty."
        else:
            msg = "Check-in token secret_key must not be empty."
        raise ValueError(msg)
    if not draw_id or not giver_id or ":" in draw_id or ":" in giver_id:
        if purpose == CheckInPurpose.DISPATCH:
            msg = "Dispatch token draw_id and giver_id must be non-empty and must not contain ':'."
        else:
            msg = "Check-in token draw_id and giver_id must be non-empty and contain no ':'."
        raise ValueError(msg)
    spec = CHECK_IN_SPECS[purpose]
    signer = TimestampSigner(secret_key, salt=spec.portal_signer_salt)
    claim = f"{spec.claim_prefix}:{draw_id}:{giver_id}"
    return signer.sign(claim.encode("utf-8")).decode("utf-8")


def create_dispatch_token(*, secret_key: str, draw_id: str, giver_id: str) -> str:
    """Mint a bounded-lifetime token authorizing dispatch updates for giver_id."""
    return create_check_in_token(
        secret_key=secret_key,
        draw_id=draw_id,
        giver_id=giver_id,
        purpose=CheckInPurpose.DISPATCH,
    )


def parse_check_in_token(
    token: str | None,
    *,
    secret_key: str,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
    max_age_seconds: int | None = None,
) -> CheckInTokenClaim | None:
    """Verify a purpose-scoped token and return its authenticated draw and giver IDs."""
    if not token or len(token) > MAX_SIGNED_TOKEN_LENGTH or not secret_key:
        return None
    spec = CHECK_IN_SPECS[purpose]
    signer = TimestampSigner(secret_key, salt=spec.portal_signer_salt)
    token_max_age = spec.claim_max_age_seconds if max_age_seconds is None else max_age_seconds
    try:
        unsigned: bytes = signer.unsign(token.encode("utf-8"), max_age=token_max_age)
        claim = unsigned.decode("utf-8")
    except (BadSignature, SignatureExpired, UnicodeDecodeError):
        return None

    prefix, sep1, remainder = claim.partition(":")
    if not sep1 or not hmac.compare_digest(prefix, spec.claim_prefix):
        return None
    draw_id, sep2, giver_id = remainder.partition(":")
    if not sep2 or not draw_id or not giver_id or ":" in giver_id:
        return None
    return CheckInTokenClaim(draw_id=draw_id, giver_id=giver_id)


def parse_dispatch_token(
    token: str | None,
    *,
    secret_key: str,
    max_age_seconds: int = DISPATCH_CLAIM_MAX_AGE_SECONDS,
) -> DispatchTokenClaim | None:
    """Verify a dispatch token and return its authenticated draw and giver IDs."""
    return parse_check_in_token(
        token,
        secret_key=secret_key,
        purpose=CheckInPurpose.DISPATCH,
        max_age_seconds=max_age_seconds,
    )


def verify_check_in_token(
    token: str | None,
    *,
    secret_key: str,
    draw_id: str,
    giver_id: str,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
    max_age_seconds: int | None = None,
) -> bool:
    """Verify a purpose token signature, age, and exact draw/giver claim."""
    parsed = parse_check_in_token(
        token,
        secret_key=secret_key,
        purpose=purpose,
        max_age_seconds=max_age_seconds,
    )
    if parsed is None:
        return False
    draw_ok = hmac.compare_digest(parsed.draw_id, draw_id)
    giver_ok = hmac.compare_digest(parsed.giver_id, giver_id)
    return draw_ok and giver_ok


def verify_dispatch_token(
    token: str | None,
    *,
    secret_key: str,
    draw_id: str,
    giver_id: str,
    max_age_seconds: int = DISPATCH_CLAIM_MAX_AGE_SECONDS,
) -> bool:
    """Verify a dispatch token signature, age, and exact draw/giver claim."""
    return verify_check_in_token(
        token,
        secret_key=secret_key,
        draw_id=draw_id,
        giver_id=giver_id,
        purpose=CheckInPurpose.DISPATCH,
        max_age_seconds=max_age_seconds,
    )


@dataclass(slots=True)
class AdminSession:
    """Keep identity, forms, and one-time messages local to a signed-in organizer."""

    expires: float
    idle_until: float
    user_id: str = BOOTSTRAP_ORGANIZER_USER_ID
    username: str = DEFAULT_ADMIN_USERNAME
    role: OrganizerRole = OrganizerRole.SUPERADMIN
    is_bootstrap: bool = True
    credential_revision: int = 1
    notices: dict[str, str] = field(default_factory=dict)
    pending_onboarding: dict[str, object] | None = None
    _forms: dict[str, str] = field(default_factory=dict)

    def issue(self, path: str) -> str:
        """Allow separate forms and tabs, with a bounded history per session."""
        if len(self._forms) >= MAX_PENDING_ADMIN_FORMS:
            del self._forms[next(iter(self._forms))]
        identifier = secrets.token_urlsafe(SESSION_NONCE_BYTES)
        self._forms[identifier] = path
        return identifier

    def consume(self, identifier: str, path: str) -> bool:
        """Claim the form before any asynchronous read or side effect."""
        return self._forms.pop(identifier, None) == path

    def consume_onboarding(self) -> dict[str, object] | None:
        """Return and clear the one-time organizer onboarding payload."""
        value = self.pending_onboarding
        self.pending_onboarding = None
        return value


class AdminSessionManager:
    """Enforce both inactivity and absolute limits for this server's admin sessions."""

    def __init__(
        self,
        *,
        secret_key: str,
        max_age_seconds: int = ADMIN_SESSION_MAX_AGE_SECONDS,
        idle_seconds: int = DEFAULT_ADMIN_SESSION_IDLE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        boot_id: str | None = None,
    ) -> None:
        """Configure signed sessions and reject an empty signing secret."""
        if not secret_key:
            msg = "Admin session secret_key must not be empty."
            raise ValueError(msg)
        self._signer = TimestampSigner(secret_key, salt=ADMIN_SESSION_SIGNER_SALT)
        self._max_age_seconds = max_age_seconds
        self._idle_seconds = idle_seconds
        self._clock = clock
        self._sessions: dict[bytes, AdminSession] = {}
        self._boot_id = boot_id or secrets.token_hex(SESSION_NONCE_BYTES)

    def create_session_token(
        self,
        *,
        user_id: str = BOOTSTRAP_ORGANIZER_USER_ID,
        username: str = DEFAULT_ADMIN_USERNAME,
        role: OrganizerRole = OrganizerRole.SUPERADMIN,
        is_bootstrap: bool = True,
        credential_revision: int = 1,
    ) -> str:
        """Mint a fresh timestamp-signed session token bound to this server boot."""
        nonce = secrets.token_hex(SESSION_NONCE_BYTES)
        raw_claim = f"{ADMIN_CLAIM_PREFIX}:{self._boot_id}:{nonce}"
        signed: bytes = self._signer.sign(raw_claim.encode("utf-8"))
        now = self._clock()
        self._sessions = {
            key: session
            for key, session in self._sessions.items()
            if now < min(session.expires, session.idle_until)
        }
        if len(self._sessions) >= MAX_ACTIVE_ADMIN_SESSIONS:
            del self._sessions[next(iter(self._sessions))]
        self._sessions[hashlib.sha256(signed).digest()] = AdminSession(
            expires=now + self._max_age_seconds,
            idle_until=now + self._idle_seconds,
            user_id=user_id,
            username=username,
            role=role,
            is_bootstrap=is_bootstrap,
            credential_revision=credential_revision,
        )
        return signed.decode("utf-8")

    def end_session(self, token: str | None) -> None:
        """Forget the active session immediately on sign-out."""
        if token and len(token) <= MAX_SIGNED_TOKEN_LENGTH:
            self._sessions.pop(hashlib.sha256(token.encode()).digest(), None)

    def revoke_user_sessions(self, user_id: str) -> tuple[bytes, ...]:
        """Remove all sessions for one organizer and return their token digests."""
        revoked = tuple(
            key for key, session in self._sessions.items() if session.user_id == user_id
        )
        for key in revoked:
            del self._sessions[key]
        return revoked

    async def revalidate_session(
        self,
        token: str | None,
        *,
        database: DatabasePlugin | None = None,
        touch: bool = True,
    ) -> AdminSession | None:
        """Return an active session, or None after expiry or organizer-state revocation."""
        session = self.active_session(token, touch=touch)
        if session is None or session.is_bootstrap or database is None:
            return session
        user = await database.organizer_users.get_by_id(session.user_id)
        if (
            user is not None
            and user.enabled
            and user.role is session.role
            and user.credential_revision == session.credential_revision
        ):
            return session
        self.end_session(token)
        return None

    def verify_session_token(self, token: str | None, *, touch: bool = True) -> bool:
        """Check whether the organizer is currently signed in."""
        return self.active_session(token, touch=touch) is not None

    def remaining_seconds(self, session: AdminSession) -> int:
        """Report the earlier deadline without extending either one."""
        return max(0, int(min(session.idle_until, session.expires) - self._clock()))

    def remaining_deadline_seconds(self, session: AdminSession) -> float:
        """Return precise seconds to the earlier deadline without mutating it."""
        return max(0.0, min(session.idle_until, session.expires) - self._clock())

    def active_session(self, token: str | None, *, touch: bool = True) -> AdminSession | None:
        """Validate an admin session and extend its idle deadline only when touch is True."""
        if not token or len(token) > MAX_SIGNED_TOKEN_LENGTH:
            return None
        try:
            unsigned: bytes = self._signer.unsign(
                token.encode("utf-8"),
                max_age=self._max_age_seconds,
            )
            claim = unsigned.decode("utf-8")
            expected_prefix = f"{ADMIN_CLAIM_PREFIX}:{self._boot_id}:"
            if not hmac.compare_digest(claim[: len(expected_prefix)], expected_prefix):
                return None
        except (BadSignature, SignatureExpired, UnicodeDecodeError):
            return None
        key = hashlib.sha256(token.encode()).digest()
        session = self._sessions.get(key)
        now = self._clock()
        if session is None or now >= min(session.expires, session.idle_until):
            self._sessions.pop(key, None)
            return None
        if touch:
            session.idle_until = now + self._idle_seconds
        return session


class AdminAuthenticator:
    """Verify bootstrap and database organizer credentials with replay protection."""

    def __init__(
        self,
        *,
        settings: AppSettings,
        clock: Callable[[], float] = time.time,
        pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        """Bind organizer authentication and sessions to validated application settings."""
        self._settings = settings
        self._clock = clock
        self._pbkdf2_iterations = pbkdf2_iterations
        self._last_accepted_counter: int | None = None
        self.sessions = AdminSessionManager(
            secret_key=settings.admin_session_secret.get_secret_value(),
            max_age_seconds=ADMIN_SESSION_MAX_AGE_SECONDS,
            idle_seconds=settings.admin_session_idle_seconds,
            clock=clock,
        )

    def verify_pin(self, candidate_pin: str) -> bool:
        """Constant-time verification against ADMIN_PIN or SHA-256 ADMIN_PIN_HASH."""
        cleaned = candidate_pin.strip()
        if not cleaned:
            return False

        configured_hash = self._settings.admin_pin_hash.get_secret_value().strip().lower()
        if len(configured_hash) == SHA256_HEX_LENGTH:
            candidate_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
            return hmac.compare_digest(candidate_hash, configured_hash)

        configured_pin = self._settings.admin_pin.get_secret_value().strip()
        if not configured_pin:
            return False
        return hmac.compare_digest(cleaned.encode("utf-8"), configured_pin.encode("utf-8"))

    def verify_totp_and_consume_window(self, candidate_code: str) -> bool:
        """Verify 6-digit TOTP and block replay of any used or older counter."""
        matched_counter = _match_totp_counter(
            self._settings.admin_mfa_secret.get_secret_value(),
            candidate_code,
            int(self._clock()),
        )
        if matched_counter is None:
            return False
        if (
            self._last_accepted_counter is not None
            and matched_counter <= self._last_accepted_counter
        ):
            return False
        self._last_accepted_counter = matched_counter
        return True

    def authenticate(self, *, candidate_pin: str, candidate_totp: str) -> bool:
        """Verify bootstrap PIN and TOTP, consuming the TOTP counter only if valid."""
        pin_ok = self.verify_pin(candidate_pin)
        if not pin_ok:
            mfa_secret = self._settings.admin_mfa_secret.get_secret_value().strip()
            if mfa_secret:
                _ = pyotp.TOTP(mfa_secret).at(int(self._clock()))
            return False
        return self.verify_totp_and_consume_window(candidate_totp)

    async def authenticate_user(
        self,
        *,
        username: str,
        candidate_pin: str,
        candidate_totp: str = "",
        database: DatabasePlugin | None = None,
    ) -> AuthenticatedOrganizer | None:
        """Return a verified organizer, or None for rejected or replayed credentials.

        Storage failures propagate so callers do not present authentication as an empty failure.
        """
        try:
            normalized_username = normalize_organizer_username(username)
        except ValueError:
            await asyncio.to_thread(
                perform_dummy_pin_verification,
                iterations=self._pbkdf2_iterations,
            )
            return None

        bootstrap_username = getattr(
            self._settings,
            "admin_username",
            DEFAULT_ADMIN_USERNAME,
        )
        if normalized_username == normalize_organizer_username(bootstrap_username):
            await asyncio.to_thread(
                perform_dummy_pin_verification,
                iterations=self._pbkdf2_iterations,
            )
            if not self.verify_pin(candidate_pin) or not self.verify_totp_and_consume_window(
                candidate_totp
            ):
                return None
            return AuthenticatedOrganizer(
                user_id=BOOTSTRAP_ORGANIZER_USER_ID,
                username=bootstrap_username,
                role=OrganizerRole.SUPERADMIN,
                is_bootstrap=True,
                credential_revision=1,
            )

        if database is None:
            await asyncio.to_thread(
                perform_dummy_pin_verification,
                iterations=self._pbkdf2_iterations,
            )
            return None
        user = await database.organizer_users.get_by_username(normalized_username)
        if user is None or not user.enabled:
            await asyncio.to_thread(
                perform_dummy_pin_verification,
                iterations=self._pbkdf2_iterations,
            )
            return None
        if not await asyncio.to_thread(
            verify_pin_verifier,
            candidate_pin,
            user.pin_verifier,
            iterations=self._pbkdf2_iterations,
        ):
            return None

        if not role_requires_mfa(user.role):
            if candidate_totp.strip():
                return None
        else:
            if user.sealed_mfa_secret is None:
                return None
            try:
                mfa_secret = await asyncio.to_thread(
                    open_organizer_mfa_secret,
                    user.sealed_mfa_secret,
                    self._settings.master_encryption_key.get_secret_value(),
                    environment=self._settings.app_env,
                    user_id=user.user_id,
                    iterations=self._pbkdf2_iterations,
                )
            except CryptoDecryptionError:
                return None
            matched_counter = _match_totp_counter(
                mfa_secret,
                candidate_totp,
                int(self._clock()),
            )
            if matched_counter is None or not await database.organizer_users.advance_totp_counter(
                user.user_id,
                matched_counter=matched_counter,
                expected_credential_revision=user.credential_revision,
            ):
                return None

        return AuthenticatedOrganizer(
            user_id=user.user_id,
            username=user.username,
            role=user.role,
            is_bootstrap=False,
            credential_revision=user.credential_revision,
        )
