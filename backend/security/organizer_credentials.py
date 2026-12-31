"""Validation and encryption helpers for organizer authentication credentials."""

from __future__ import annotations

import base64
import binascii
import hmac
import os
import re
import secrets

from backend.constants import (
    AES_KEY_BYTES,
    ASCII_DELETE_CODEPOINT,
    ASCII_PRINTABLE_MIN_CODEPOINT,
    KDF_SALT_BYTES,
    MIN_MFA_SECRET_BASE32_LENGTH,
    ORGANIZER_MFA_AAD,
    ORGANIZER_PIN_MAX_LENGTH,
    ORGANIZER_PIN_MIN_LENGTH,
    ORGANIZER_PIN_VERIFIER_BYTES,
    ORGANIZER_USER_ID_HEX_BYTES,
    ORGANIZER_USER_ID_PREFIX,
    ORGANIZER_USERNAME_PATTERN,
    PBKDF2_ITERATIONS,
    AppEnv,
)
from backend.database.relational import open_blob, sealed_blob
from backend.security.crypto import (
    CryptoDecryptionError,
    _decrypt_bytes_blob,
    _encrypt_bytes_blob,
    derive_aes_key,
)


def normalize_organizer_username(raw_username: str) -> str:
    """Return a trimmed lowercase username, or raise ValueError for an invalid shape."""
    cleaned = raw_username.strip().lower()
    if re.fullmatch(ORGANIZER_USERNAME_PATTERN, cleaned) is None:
        raise ValueError("Organizer username is invalid.")
    return cleaned


def validate_organizer_pin(raw_pin: str) -> str:
    """Return a trimmed printable PIN, or raise ValueError for invalid length or content."""
    cleaned = raw_pin.strip()
    if not ORGANIZER_PIN_MIN_LENGTH <= len(cleaned) <= ORGANIZER_PIN_MAX_LENGTH:
        raise ValueError("Organizer PIN length is invalid.")
    if any(
        ord(character) < ASCII_PRINTABLE_MIN_CODEPOINT or ord(character) == ASCII_DELETE_CODEPOINT
        for character in cleaned
    ):
        raise ValueError("Organizer PIN must contain printable characters only.")
    return cleaned


def generate_organizer_user_id() -> str:
    """Generate a random organizer identifier with a lowercase hexadecimal suffix."""
    return f"{ORGANIZER_USER_ID_PREFIX}{secrets.token_hex(ORGANIZER_USER_ID_HEX_BYTES)}"


def create_pin_verifier(pin: str, *, iterations: int = PBKDF2_ITERATIONS) -> bytes:
    """Return a salted verifier, or raise ValueError when the PIN or key is invalid."""
    cleaned = validate_organizer_pin(pin)
    salt = os.urandom(KDF_SALT_BYTES)
    derived = derive_aes_key(cleaned, salt, iterations=iterations)
    if len(derived) != AES_KEY_BYTES:
        raise ValueError("Derived organizer PIN verifier key has an invalid length.")
    return salt + derived


def perform_dummy_pin_verification(*, iterations: int = PBKDF2_ITERATIONS) -> None:
    """Perform one fixed-cost derivation for failed organizer PIN lookups."""
    derive_aes_key(
        "dummy-organizer-pin",
        b"\x00" * KDF_SALT_BYTES,
        iterations=iterations,
    )


def verify_pin_verifier(
    candidate_pin: str,
    verifier: bytes,
    *,
    iterations: int = PBKDF2_ITERATIONS,
) -> bool:
    """Return False for an empty PIN or malformed verifier after constant-cost work."""
    cleaned = candidate_pin.strip()
    if len(verifier) != ORGANIZER_PIN_VERIFIER_BYTES or not cleaned:
        perform_dummy_pin_verification(iterations=iterations)
        return False
    salt = verifier[:KDF_SALT_BYTES]
    expected = verifier[KDF_SALT_BYTES:]
    actual = derive_aes_key(cleaned, salt, iterations=iterations)
    return hmac.compare_digest(actual, expected)


def _mfa_associated_data(environment: AppEnv, user_id: str) -> bytes:
    """Bind an MFA secret seal to one organizer identity and environment."""
    return b":".join((ORGANIZER_MFA_AAD, environment.value.encode(), user_id.encode()))


def seal_organizer_mfa_secret(
    mfa_secret: str,
    master_key: str,
    *,
    environment: AppEnv,
    user_id: str,
    iterations: int = PBKDF2_ITERATIONS,
) -> bytes:
    """Return an authenticated MFA seal, or raise ValueError for invalid Base32 input."""
    normalized = mfa_secret.replace(" ", "").upper()
    if len(normalized) < MIN_MFA_SECRET_BASE32_LENGTH:
        raise ValueError("Organizer MFA secret is too short.")
    try:
        base64.b32decode(normalized, casefold=False)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Organizer MFA secret is not valid Base32.") from exc
    blob = _encrypt_bytes_blob(
        normalized.encode("ascii"),
        master_key,
        iterations=iterations,
        associated_data=_mfa_associated_data(environment, user_id),
    )
    return sealed_blob(blob)


def open_organizer_mfa_secret(
    sealed: bytes,
    master_key: str,
    *,
    environment: AppEnv,
    user_id: str,
    iterations: int = PBKDF2_ITERATIONS,
) -> str:
    """Return the bound MFA secret, or raise CryptoDecryptionError if unsealing fails."""
    try:
        blob = open_blob(sealed)
        if blob is None:
            raise ValueError("Organizer MFA secret blob is empty.")
        plaintext = _decrypt_bytes_blob(
            blob,
            master_key,
            iterations=iterations,
            associated_data=_mfa_associated_data(environment, user_id),
        )
        return plaintext.decode("ascii")
    except (UnicodeDecodeError, ValueError, CryptoDecryptionError) as exc:
        raise CryptoDecryptionError("Failed to authenticate organizer MFA secret.") from exc
