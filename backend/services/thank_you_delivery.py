"""Resolve, decrypt and render one private participant thank-you email."""

from __future__ import annotations

import asyncio
import hmac

from backend.constants import PBKDF2_ITERATIONS
from backend.models.domain import (
    DecryptedThankYouContent,
    DrawManifest,
    EncryptedEntry,
    EncryptedThankYouRecord,
)
from backend.security.thank_you import decrypt_thank_you_content
from backend.services import mailer
from backend.services.campaigns import decrypt_verified_fallback_payload_sync
from backend.services.matcher import ZeroKnowledgeProofError
from backend.settings import AppSettings


def _resolve_santa_entry_sync(
    manifest: DrawManifest,
    recipient_entry: EncryptedEntry,
    *,
    master_key: str,
    pbkdf2_iterations: int,
) -> EncryptedEntry:
    """Resolve exactly one commitment-verified forward pairing without exposing it."""
    matches: list[EncryptedEntry] = []
    for candidate in manifest.entries:
        recipient = decrypt_verified_fallback_payload_sync(
            manifest,
            candidate,
            master_key=master_key,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        email_matches = hmac.compare_digest(recipient.email, recipient_entry.giver_email)
        name_matches = hmac.compare_digest(recipient.name, recipient_entry.giver_name)
        if email_matches and name_matches:
            matches.append(candidate)
    if len(matches) != 1:
        raise ZeroKnowledgeProofError("Verified Santa resolution did not produce one match.")
    return matches[0]


async def prepare_thank_you_delivery(
    *,
    manifest: DrawManifest,
    recipient_entry: EncryptedEntry,
    record: EncryptedThankYouRecord,
    settings: AppSettings,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> mailer.PreparedEmail:
    """Decrypt private content and resolve the authorized Santa off the event loop."""
    master_key = settings.master_encryption_key.get_secret_value()
    content: DecryptedThankYouContent = await decrypt_thank_you_content(
        record,
        master_key=master_key,
        iterations=pbkdf2_iterations,
    )
    santa = await asyncio.to_thread(
        _resolve_santa_entry_sync,
        manifest,
        recipient_entry,
        master_key=master_key,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    return await asyncio.to_thread(
        mailer.prepare_thank_you_email,
        santa=santa,
        recipient_name=recipient_entry.giver_name,
        message=content.message,
        image_payloads=tuple(image.data for image in content.images),
        settings=settings.for_draw(manifest),
    )
