"""Shared recipient payload matching for one verified manifest."""

from __future__ import annotations

from backend.models.domain import DrawManifest, EncryptedEntry, RecipientPayload


def match_recipient_entry(
    manifest: DrawManifest, recipient: RecipientPayload
) -> EncryptedEntry | None:
    """Match a decrypted recipient to the manifest entry by email and name."""
    return next(
        (
            entry
            for entry in manifest.entries
            if entry.giver_email == recipient.email and entry.giver_name == recipient.name
        ),
        None,
    )
