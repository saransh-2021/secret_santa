"""Cryptographic primitives: Base62 PINs, PBKDF2-SHA256 + AES-256-GCM dual locks, commitments."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import secrets
from collections.abc import Sequence

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from app.constants import (
    AES_KEY_BYTES,
    AES_NONCE_BYTES,
    BASE62_ALPHABET,
    BASE62_PIN_LENGTH,
    COMMITMENT_SALT_BYTES,
    KDF_SALT_BYTES,
    MANIFEST_ENVELOPE_AAD,
    MANIFEST_ENVELOPE_VERSION,
    PBKDF2_ITERATIONS,
    PIN_VAULT_AAD_SUFFIX,
    REGISTRATIONS_ENVELOPE_AAD,
    UNIFORM_PAYLOAD_BYTES,
)
from app.models.domain import DrawManifest, EncryptedBlob, ParticipantInput, RecipientPayload


class CryptoDecryptionError(ValueError):
    """Raised when PIN/key decryption or GCM tag verification fails."""


class PayloadPaddingError(ValueError):
    """Raised when a recipient payload exceeds or violates uniform byte padding."""


def generate_base62_pin(
    *,
    length: int = BASE62_PIN_LENGTH,
    rng: random.Random | secrets.SystemRandom | None = None,
) -> str:
    """Generate a high-entropy Base62 PIN of uniform character length."""
    if length < 6:
        msg = "Base62 PIN length must be at least 6 characters."
        raise ValueError(msg)
    generator = rng if rng is not None else secrets.SystemRandom()
    return "".join(generator.choice(BASE62_ALPHABET) for _ in range(length))


def generate_commitment_salt_hex() -> str:
    """Generate a fresh random 16-byte hex salt for match commitment hashing."""
    return os.urandom(COMMITMENT_SALT_BYTES).hex()


def build_entry_aad(draw_id: str, giver_id: str) -> bytes:
    """Construct AEAD associated data binding a ciphertext strictly to draw_id and giver_id."""
    return f"{draw_id}:{giver_id}".encode()


def build_pin_aad(draw_id: str, giver_id: str) -> bytes:
    """Construct AEAD associated data binding an encrypted PIN strictly to draw_id and giver_id."""
    return f"{draw_id}:{giver_id}{PIN_VAULT_AAD_SUFFIX}".encode()


def pad_uniform_bytes(raw: bytes, *, target_len: int = UNIFORM_PAYLOAD_BYTES) -> bytes:
    """Pad UTF-8 JSON bytes with a 2-byte big-endian length header to uniform target_len."""
    max_body = target_len - 2
    if len(raw) == 0 or len(raw) > max_body:
        msg = f"Recipient JSON byte length ({len(raw)}) must be between 1 and {max_body} bytes."
        raise PayloadPaddingError(msg)
    header = len(raw).to_bytes(2, byteorder="big")
    padding_len = max_body - len(raw)
    return header + raw + (b"\x00" * padding_len)


def unpad_uniform_bytes(padded: bytes, *, target_len: int = UNIFORM_PAYLOAD_BYTES) -> bytes:
    """Validate and remove uniform byte padding."""
    if len(padded) != target_len or target_len < 3:
        msg = "Decrypted buffer length does not match uniform payload specification."
        raise PayloadPaddingError(msg)
    body_len = int.from_bytes(padded[:2], byteorder="big")
    max_body = target_len - 2
    if body_len <= 0 or body_len > max_body:
        msg = "Decrypted payload length prefix is out of bounds."
        raise PayloadPaddingError(msg)
    body = padded[2 : 2 + body_len]
    trailing = padded[2 + body_len :]
    if any(b != 0 for b in trailing):
        msg = "Non-zero bytes detected in uniform padding trailer."
        raise PayloadPaddingError(msg)
    return body


def derive_aes_key(
    secret: str,
    salt: bytes,
    *,
    iterations: int = PBKDF2_ITERATIONS,
) -> bytes:
    """Derive a 256-bit AES key from secret + salt via PBKDF2-HMAC-SHA256."""
    if not secret:
        msg = "Encryption/decryption secret must not be empty."
        raise CryptoDecryptionError(msg)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=AES_KEY_BYTES,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(secret.encode("utf-8"))


def encrypt_recipient_payload(
    payload: RecipientPayload,
    secret: str,
    *,
    iterations: int = PBKDF2_ITERATIONS,
    associated_data: bytes | None = None,
) -> EncryptedBlob:
    """Encrypt RecipientPayload with unique random salt/nonce and uniform 512-byte padding."""
    salt = os.urandom(KDF_SALT_BYTES)
    nonce = os.urandom(AES_NONCE_BYTES)
    key = derive_aes_key(secret, salt, iterations=iterations)

    canonical_bytes = payload.to_canonical_json().encode("utf-8")
    padded = pad_uniform_bytes(canonical_bytes, target_len=UNIFORM_PAYLOAD_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, padded, associated_data)

    return EncryptedBlob(
        salt_hex=salt.hex(),
        nonce_hex=nonce.hex(),
        ciphertext_hex=ciphertext.hex(),
    )


def decrypt_recipient_payload(
    blob: EncryptedBlob,
    secret: str,
    *,
    iterations: int = PBKDF2_ITERATIONS,
    associated_data: bytes | None = None,
) -> RecipientPayload:
    """Authenticate and decrypt EncryptedBlob into RecipientPayload, failing closed on errors."""
    try:
        salt = bytes.fromhex(blob.salt_hex)
        nonce = bytes.fromhex(blob.nonce_hex)
        ciphertext = bytes.fromhex(blob.ciphertext_hex)
        if len(salt) != KDF_SALT_BYTES or len(nonce) != AES_NONCE_BYTES:
            msg = "Invalid salt or nonce length."
            raise CryptoDecryptionError(msg)
        key = derive_aes_key(secret, salt, iterations=iterations)
        padded = AESGCM(key).decrypt(nonce, ciphertext, associated_data)
        raw_json = unpad_uniform_bytes(padded, target_len=UNIFORM_PAYLOAD_BYTES).decode("utf-8")
        return RecipientPayload.model_validate_json(raw_json)
    except (InvalidTag, ValueError, PayloadPaddingError, CryptoDecryptionError) as exc:
        msg = "Authentication or decryption failed for the supplied credentials."
        raise CryptoDecryptionError(msg) from exc


def encrypt_participant_pin(
    pin: str,
    master_key: str,
    *,
    draw_id: str,
    giver_id: str,
    iterations: int = PBKDF2_ITERATIONS,
) -> EncryptedBlob:
    """Encrypt a participant's Base62 PIN with master_key and AAD bound to draw_id:giver_id:pin."""
    cleaned_pin = pin.strip()
    if not cleaned_pin:
        msg = "Participant PIN must not be empty."
        raise CryptoDecryptionError(msg)
    salt = os.urandom(KDF_SALT_BYTES)
    nonce = os.urandom(AES_NONCE_BYTES)
    key = derive_aes_key(master_key, salt, iterations=iterations)
    aad = build_pin_aad(draw_id, giver_id)
    ciphertext = AESGCM(key).encrypt(nonce, cleaned_pin.encode("utf-8"), aad)
    return EncryptedBlob(
        salt_hex=salt.hex(),
        nonce_hex=nonce.hex(),
        ciphertext_hex=ciphertext.hex(),
    )


def decrypt_participant_pin(
    blob: EncryptedBlob,
    master_key: str,
    *,
    draw_id: str,
    giver_id: str,
    iterations: int = PBKDF2_ITERATIONS,
) -> str:
    """Authenticate and decrypt a participant's Base62 PIN using master_key."""
    try:
        salt = bytes.fromhex(blob.salt_hex)
        nonce = bytes.fromhex(blob.nonce_hex)
        ciphertext = bytes.fromhex(blob.ciphertext_hex)
        if len(salt) != KDF_SALT_BYTES or len(nonce) != AES_NONCE_BYTES:
            msg = "Invalid salt or nonce length in PIN blob."
            raise CryptoDecryptionError(msg)
        key = derive_aes_key(master_key, salt, iterations=iterations)
        aad = build_pin_aad(draw_id, giver_id)
        raw_pin = AESGCM(key).decrypt(nonce, ciphertext, aad).decode("utf-8").strip()
        if not raw_pin:
            msg = "Decrypted participant PIN is empty."
            raise CryptoDecryptionError(msg)
        return raw_pin
    except (InvalidTag, ValueError, CryptoDecryptionError) as exc:
        msg = "Failed to authenticate or decrypt participant PIN blob."
        raise CryptoDecryptionError(msg) from exc


def compute_match_commitment_hash(
    *,
    draw_id: str,
    giver_id: str,
    payload: RecipientPayload,
    salt_hex: str,
) -> str:
    """Compute SHA256(draw_id + ':' + giver_id + ':' + canonical_recipient_json + ':' + salt)."""
    preimage = f"{draw_id}:{giver_id}:{payload.to_canonical_json()}:{salt_hex}"
    return hashlib.sha256(preimage.encode("utf-8")).hexdigest()


def verify_match_commitment_hash(
    *,
    expected_hash: str,
    draw_id: str,
    giver_id: str,
    payload: RecipientPayload,
    salt_hex: str,
) -> bool:
    """Recompute and verify match_commitment_hash using constant-time hmac.compare_digest."""
    recomputed = compute_match_commitment_hash(
        draw_id=draw_id,
        giver_id=giver_id,
        payload=payload,
        salt_hex=salt_hex,
    )
    return hmac.compare_digest(recomputed, expected_hash)


def encrypt_manifest_envelope(
    manifest: DrawManifest,
    master_key: str,
    *,
    iterations: int = PBKDF2_ITERATIONS,
) -> str:
    """Encrypt an entire DrawManifest JSON into an opaque AES-256-GCM outer envelope."""
    salt = os.urandom(KDF_SALT_BYTES)
    nonce = os.urandom(AES_NONCE_BYTES)
    key = derive_aes_key(master_key, salt, iterations=iterations)

    plaintext_bytes = json.dumps(
        manifest.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext_bytes, MANIFEST_ENVELOPE_AAD)

    envelope = {
        "v": MANIFEST_ENVELOPE_VERSION,
        "salt_hex": salt.hex(),
        "nonce_hex": nonce.hex(),
        "ciphertext_hex": ciphertext.hex(),
    }
    return json.dumps(envelope, separators=(",", ":"))


def decrypt_manifest_envelope(
    raw_text: str,
    master_key: str,
    *,
    iterations: int = PBKDF2_ITERATIONS,
) -> DrawManifest:
    """Authenticate and decrypt a Gist outer envelope back into a DrawManifest."""
    try:
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            msg = "Manifest envelope root must be a JSON object."
            raise CryptoDecryptionError(msg)
        version = parsed.get("v")
        if (
            not isinstance(version, int)
            or isinstance(version, bool)
            or (version != MANIFEST_ENVELOPE_VERSION)
        ):
            msg = "Unsupported manifest envelope version."
            raise CryptoDecryptionError(msg)

        salt_hex = parsed.get("salt_hex")
        nonce_hex = parsed.get("nonce_hex")
        ciphertext_hex = parsed.get("ciphertext_hex")
        if (
            not isinstance(salt_hex, str)
            or not isinstance(nonce_hex, str)
            or not isinstance(ciphertext_hex, str)
        ):
            msg = "Manifest envelope fields must be hex strings."
            raise CryptoDecryptionError(msg)

        salt = bytes.fromhex(salt_hex)
        nonce = bytes.fromhex(nonce_hex)
        ciphertext = bytes.fromhex(ciphertext_hex)
        if len(salt) != KDF_SALT_BYTES or len(nonce) != AES_NONCE_BYTES:
            msg = "Invalid salt or nonce length in manifest envelope."
            raise CryptoDecryptionError(msg)

        key = derive_aes_key(master_key, salt, iterations=iterations)
        plaintext_bytes = AESGCM(key).decrypt(nonce, ciphertext, MANIFEST_ENVELOPE_AAD)
        return DrawManifest.model_validate_json(plaintext_bytes.decode("utf-8"))
    except (InvalidTag, ValueError, TypeError, CryptoDecryptionError) as exc:
        msg = "Failed to authenticate or decrypt DrawManifest outer envelope."
        raise CryptoDecryptionError(msg) from exc


def encrypt_registrations_envelope(
    participants: Sequence[ParticipantInput],
    master_key: str,
    *,
    registration_open: bool = True,
    iterations: int = PBKDF2_ITERATIONS,
) -> str:
    """Encrypt collected participant registrations and lock state into an AES-256-GCM envelope."""
    salt = os.urandom(KDF_SALT_BYTES)
    nonce = os.urandom(AES_NONCE_BYTES)
    key = derive_aes_key(master_key, salt, iterations=iterations)

    payload = {
        "participants": [p.model_dump(mode="json") for p in participants],
        "registration_open": registration_open,
    }
    plaintext_bytes = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext_bytes, REGISTRATIONS_ENVELOPE_AAD)

    envelope = {
        "v": MANIFEST_ENVELOPE_VERSION,
        "salt_hex": salt.hex(),
        "nonce_hex": nonce.hex(),
        "ciphertext_hex": ciphertext.hex(),
    }
    return json.dumps(envelope, separators=(",", ":"))


def decrypt_registrations_state_envelope(
    raw_text: str,
    master_key: str,
    *,
    iterations: int = PBKDF2_ITERATIONS,
) -> tuple[list[ParticipantInput], bool]:
    """Authenticate and decrypt a registrations envelope into (participants, registration_open)."""
    try:
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            msg = "Registrations envelope root must be a JSON object."
            raise CryptoDecryptionError(msg)
        version = parsed.get("v")
        if (
            not isinstance(version, int)
            or isinstance(version, bool)
            or (version != MANIFEST_ENVELOPE_VERSION)
        ):
            msg = "Unsupported registrations envelope version."
            raise CryptoDecryptionError(msg)

        salt_hex = parsed.get("salt_hex")
        nonce_hex = parsed.get("nonce_hex")
        ciphertext_hex = parsed.get("ciphertext_hex")
        if (
            not isinstance(salt_hex, str)
            or not isinstance(nonce_hex, str)
            or not isinstance(ciphertext_hex, str)
        ):
            msg = "Registrations envelope fields must be hex strings."
            raise CryptoDecryptionError(msg)

        salt = bytes.fromhex(salt_hex)
        nonce = bytes.fromhex(nonce_hex)
        ciphertext = bytes.fromhex(ciphertext_hex)
        if len(salt) != KDF_SALT_BYTES or len(nonce) != AES_NONCE_BYTES:
            msg = "Invalid salt or nonce length in registrations envelope."
            raise CryptoDecryptionError(msg)

        key = derive_aes_key(master_key, salt, iterations=iterations)
        plaintext_bytes = AESGCM(key).decrypt(nonce, ciphertext, REGISTRATIONS_ENVELOPE_AAD)
        decoded = json.loads(plaintext_bytes.decode("utf-8"))
        if isinstance(decoded, list):
            return [ParticipantInput.model_validate(item) for item in decoded], True
        if isinstance(decoded, dict):
            raw_items = decoded.get("participants")
            if not isinstance(raw_items, list):
                msg = "Decrypted registrations object must contain a 'participants' list."
                raise CryptoDecryptionError(msg)
            is_open = bool(decoded.get("registration_open", True))
            return [ParticipantInput.model_validate(item) for item in raw_items], is_open
        msg = "Decrypted registrations payload must be a JSON list or object."
        raise CryptoDecryptionError(msg)
    except (InvalidTag, ValueError, TypeError, CryptoDecryptionError) as exc:
        msg = "Failed to authenticate or decrypt registrations envelope."
        raise CryptoDecryptionError(msg) from exc


def decrypt_registrations_envelope(
    raw_text: str,
    master_key: str,
    *,
    iterations: int = PBKDF2_ITERATIONS,
) -> list[ParticipantInput]:
    """Authenticate and decrypt a registrations envelope into ParticipantInput records."""
    participants, _ = decrypt_registrations_state_envelope(
        raw_text,
        master_key,
        iterations=iterations,
    )
    return participants
