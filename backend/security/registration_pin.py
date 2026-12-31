"""Registration PIN generation, hashing, and verification helpers."""

from __future__ import annotations

import hmac
import os
import random
import secrets

from backend.constants import (
    AES_KEY_BYTES,
    BASE62_ALPHABET,
    BASE62_PIN_LENGTH,
    KDF_SALT_BYTES,
    MIN_BASE62_PIN_LENGTH,
    PBKDF2_ITERATIONS,
    REGISTRATION_PIN_VERIFIER_BYTES,
)
from backend.security.crypto import derive_aes_key, generate_base62_pin

_DUMMY_SALT = b"\x00" * KDF_SALT_BYTES
_DUMMY_DIGEST = b"\x00" * AES_KEY_BYTES
_DUMMY_SECRET = BASE62_ALPHABET[0] * MIN_BASE62_PIN_LENGTH


def _normalize_pin(pin: str) -> str:
    """Normalize user-supplied PIN text before validation or verification."""
    return pin.strip()


def _is_valid_base62_pin(pin: str) -> bool:
    """Return whether a normalized PIN meets the registration PIN contract."""
    return len(pin) >= MIN_BASE62_PIN_LENGTH and all(
        character in BASE62_ALPHABET for character in pin
    )


def generate_registration_pin(
    *,
    length: int = BASE62_PIN_LENGTH,
    rng: random.Random | secrets.SystemRandom | None = None,
) -> str:
    """Generate a registration PIN using the shared Base62 generator."""
    return generate_base62_pin(length=length, rng=rng)


def hash_registration_pin(pin: str, *, iterations: int = PBKDF2_ITERATIONS) -> bytes:
    """Hash a valid registration PIN into a salted fixed-size verifier."""
    cleaned = _normalize_pin(pin)
    if not _is_valid_base62_pin(cleaned):
        msg = (
            "Registration PIN must contain only at least "
            f"{MIN_BASE62_PIN_LENGTH} Base62 characters."
        )
        raise ValueError(msg)

    salt = os.urandom(KDF_SALT_BYTES)
    digest = derive_aes_key(cleaned, salt, iterations=iterations)
    return salt + digest


def verify_registration_pin(
    pin: str,
    verifier: bytes | None,
    *,
    iterations: int = PBKDF2_ITERATIONS,
) -> bool:
    """Verify a registration PIN while preserving constant work for invalid verifiers."""
    cleaned = _normalize_pin(pin)
    secret = cleaned or _DUMMY_SECRET

    if verifier is None or len(verifier) != REGISTRATION_PIN_VERIFIER_BYTES:
        candidate = derive_aes_key(secret, _DUMMY_SALT, iterations=iterations)
        hmac.compare_digest(candidate, _DUMMY_DIGEST)
        return False

    salt = verifier[:KDF_SALT_BYTES]
    expected = verifier[KDF_SALT_BYTES:]
    candidate = derive_aes_key(secret, salt, iterations=iterations)
    matched = hmac.compare_digest(candidate, expected)
    return bool(cleaned) and matched
