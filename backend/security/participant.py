"""Shared participant PIN authentication for forward-pairing access."""

from __future__ import annotations

import asyncio

from backend.constants import PBKDF2_ITERATIONS
from backend.models.domain import DrawManifest, EncryptedEntry, RecipientPayload
from backend.security.crypto import (
    CryptoDecryptionError,
    build_entry_aad,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)


async def authenticate_pin_match(
    manifest: DrawManifest,
    *,
    giver_id: str,
    pin: str,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> tuple[EncryptedEntry, RecipientPayload] | None:
    """Decrypt and commitment-verify one participant's forward pairing, or return None."""
    entry = next((item for item in manifest.entries if item.giver_id == giver_id), None)
    if entry is None or not pin:
        return None
    try:
        recipient = await asyncio.to_thread(
            decrypt_recipient_payload,
            entry.user_encrypted_blob,
            pin,
            iterations=pbkdf2_iterations,
            associated_data=build_entry_aad(manifest.draw_id, entry.giver_id),
        )
    except CryptoDecryptionError:
        return None
    if not verify_match_commitment_hash(
        expected_hash=entry.match_commitment_hash,
        draw_id=manifest.draw_id,
        giver_id=entry.giver_id,
        payload=recipient,
        salt_hex=entry.commitment_salt_hex,
    ):
        return None
    return entry, recipient
