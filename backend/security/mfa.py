"""Admin authentication: constant-time PIN check, TOTP MFA with anti-replay, signed cookies."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NamedTuple

import pyotp
from itsdangerous import BadSignature, SignatureExpired, TimestampSigner

from backend.constants import (
    ADMIN_CLAIM_PREFIX,
    ADMIN_SESSION_MAX_AGE_SECONDS,
    ADMIN_SESSION_SIGNER_SALT,
    CHECK_IN_SPECS,
    DEFAULT_ADMIN_SESSION_IDLE_SECONDS,
    DISPATCH_CLAIM_MAX_AGE_SECONDS,
    MAX_ACTIVE_ADMIN_SESSIONS,
    MAX_PENDING_ADMIN_FORMS,
    MAX_SIGNED_TOKEN_LENGTH,
    SESSION_NONCE_BYTES,
    SHA256_HEX_LENGTH,
    TOTP_DIGITS,
    TOTP_INTERVAL_SECONDS,
    TOTP_VALID_WINDOW,
    CheckInPurpose,
)
from backend.settings import AppSettings


class CheckInTokenClaim(NamedTuple):
    """Authenticated (draw_id, giver_id) claim from a verified check-in token."""

    draw_id: str
    giver_id: str


DispatchTokenClaim = CheckInTokenClaim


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
    """Keep pending forms and one-time messages local to a signed-in organizer."""

    expires: float
    idle_until: float
    notices: dict[str, str] = field(default_factory=dict)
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
        if not secret_key:
            msg = "Admin session secret_key must not be empty."
            raise ValueError(msg)
        self._signer = TimestampSigner(secret_key, salt=ADMIN_SESSION_SIGNER_SALT)
        self._max_age_seconds = max_age_seconds
        self._idle_seconds = idle_seconds
        self._clock = clock
        self._sessions: dict[bytes, AdminSession] = {}
        self._boot_id = boot_id or secrets.token_hex(SESSION_NONCE_BYTES)

    def create_session_token(self) -> str:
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
            now + self._max_age_seconds,
            now + self._idle_seconds,
        )
        return signed.decode("utf-8")

    def end_session(self, token: str | None) -> None:
        """Forget the active session immediately on sign-out."""
        if token and len(token) <= MAX_SIGNED_TOKEN_LENGTH:
            self._sessions.pop(hashlib.sha256(token.encode()).digest(), None)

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
    """Verifies ADMIN_PIN + TOTP MFA in constant time with 30-second window anti-replay."""

    def __init__(
        self,
        *,
        settings: AppSettings,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._clock = clock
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
        """Verify 6-digit TOTP (valid_window=1) and block replay of any used/older counter."""
        cleaned_code = candidate_code.strip().replace(" ", "")
        if len(cleaned_code) != TOTP_DIGITS or not cleaned_code.isdigit():
            return False

        mfa_secret = self._settings.admin_mfa_secret.get_secret_value().strip().replace(" ", "")
        if not mfa_secret:
            return False

        totp = pyotp.TOTP(mfa_secret, digits=TOTP_DIGITS, interval=TOTP_INTERVAL_SECONDS)
        now_int = int(self._clock())
        base_counter = now_int // TOTP_INTERVAL_SECONDS

        matched_counter: int | None = None
        for offset in range(-TOTP_VALID_WINDOW, TOTP_VALID_WINDOW + 1):
            counter = base_counter + offset
            if counter < 0:
                continue
            expected_code = totp.at(counter * TOTP_INTERVAL_SECONDS)
            if hmac.compare_digest(expected_code, cleaned_code):
                matched_counter = counter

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
        """Verify both PIN and TOTP in constant time, consuming TOTP counter iff valid."""
        pin_ok = self.verify_pin(candidate_pin)
        if not pin_ok:
            # Perform dummy TOTP compute to equalize timing without consuming a valid TOTP counter
            mfa_secret = self._settings.admin_mfa_secret.get_secret_value().strip()
            if mfa_secret:
                _ = pyotp.TOTP(mfa_secret).at(int(self._clock()))
            return False
        return self.verify_totp_and_consume_window(candidate_totp)
