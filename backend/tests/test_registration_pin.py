"""Registration PIN generation and verifier safety contracts."""

from __future__ import annotations

import hmac
import random
from unittest.mock import Mock

import pytest

from backend.constants import (
    BASE62_PIN_LENGTH,
    KDF_SALT_BYTES,
    REGISTRATION_PIN_VERIFIER_BYTES,
)
from backend.security import registration_pin
from backend.security.crypto import derive_aes_key
from backend.security.registration_pin import (
    generate_registration_pin,
    hash_registration_pin,
    verify_registration_pin,
)

FAST_ITERATIONS = 1_000
PIN = "K9x2Qm7P"


def test_generate_registration_pin_uses_base62_and_default_length() -> None:
    """A generated registration PIN is an eight-character Base62 value."""
    pin = generate_registration_pin()
    assert len(pin) == BASE62_PIN_LENGTH
    assert pin.isascii()
    assert pin.isalnum()


def test_generate_registration_pin_supports_deterministic_rng() -> None:
    """A supplied random source makes generation reproducible for tests."""
    first = generate_registration_pin(rng=random.Random(42))  # noqa: S311
    second = generate_registration_pin(rng=random.Random(42))  # noqa: S311
    assert first == second


@pytest.mark.parametrize("length", [0, 5])
def test_generate_registration_pin_rejects_short_lengths(length: int) -> None:
    """Registration PINs cannot be shorter than the minimum allowed length."""
    with pytest.raises(ValueError, match="at least"):
        generate_registration_pin(length=length)


def test_hash_registration_pin_has_exact_size_and_fresh_salt() -> None:
    """Each verifier stores a fresh salt and a fixed-size digest."""
    first = hash_registration_pin(PIN, iterations=FAST_ITERATIONS)
    second = hash_registration_pin(PIN, iterations=FAST_ITERATIONS)
    assert isinstance(first, bytes)
    assert len(first) == REGISTRATION_PIN_VERIFIER_BYTES
    assert len(second) == REGISTRATION_PIN_VERIFIER_BYTES
    assert first[:KDF_SALT_BYTES] != second[:KDF_SALT_BYTES]


@pytest.mark.parametrize(
    "invalid_pin",
    ["", "K9x2", "K9x2Qm7!"],
)
def test_hash_registration_pin_rejects_invalid_pin_values(invalid_pin: str) -> None:
    """Hashing rejects empty, too-short, and non-Base62 PIN values."""
    with pytest.raises(ValueError, match="Base62"):
        hash_registration_pin(invalid_pin, iterations=FAST_ITERATIONS)


def test_verify_registration_pin_accepts_matching_normalized_pin() -> None:
    """A matching PIN verifies after surrounding whitespace is stripped."""
    verifier = hash_registration_pin(PIN, iterations=FAST_ITERATIONS)
    assert verify_registration_pin(f"  {PIN}\n", verifier, iterations=FAST_ITERATIONS) is True


def test_verify_registration_pin_rejects_untrusted_pin_and_verifier_values() -> None:
    """Malformed or mismatched PIN and verifier values return false safely."""
    verifier = hash_registration_pin(PIN, iterations=FAST_ITERATIONS)
    tampered = verifier[:-1] + bytes([verifier[-1] ^ 1])
    assert verify_registration_pin("L0y3Rn8S", verifier, iterations=FAST_ITERATIONS) is False
    assert verify_registration_pin("", verifier, iterations=FAST_ITERATIONS) is False
    assert verify_registration_pin(PIN, None, iterations=FAST_ITERATIONS) is False
    assert verify_registration_pin(PIN, b"short", iterations=FAST_ITERATIONS) is False
    assert verify_registration_pin(PIN, tampered, iterations=FAST_ITERATIONS) is False


@pytest.mark.parametrize("verifier", [None, b"bad"])
def test_verify_registration_pin_performs_dummy_derivation_for_invalid_verifier(
    monkeypatch: pytest.MonkeyPatch,
    verifier: bytes | None,
) -> None:
    """Malformed verifier input still performs one constant-work derivation."""
    derive = Mock(wraps=derive_aes_key)
    monkeypatch.setattr(registration_pin, "derive_aes_key", derive)

    assert verify_registration_pin(PIN, verifier, iterations=FAST_ITERATIONS) is False
    derive.assert_called_once()


@pytest.mark.parametrize("verifier", [None, b"bad"])
def test_verify_registration_pin_uses_constant_time_comparison_for_invalid_verifier(
    monkeypatch: pytest.MonkeyPatch,
    verifier: bytes | None,
) -> None:
    """Malformed verifier input still reaches constant-time digest comparison."""
    compare = Mock(wraps=hmac.compare_digest)
    monkeypatch.setattr(hmac, "compare_digest", compare)

    assert verify_registration_pin(PIN, verifier, iterations=FAST_ITERATIONS) is False
    compare.assert_called_once()
