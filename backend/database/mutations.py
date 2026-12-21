"""Pure, stateless DrawManifest status mutations and cryptographic immutability checks."""

from __future__ import annotations

import hmac
from collections.abc import Sequence
from typing import cast

from backend.constants import CHECK_IN_SPECS, CheckInPurpose, ParticipantStatus
from backend.database.exceptions import ManifestImmutabilityError, ManifestStorageError
from backend.models.domain import DrawManifest, EncryptedEntry


def validate_update_preserves_immutability(
    original: DrawManifest,
    candidate: DrawManifest,
) -> None:
    """Assert that candidate preserves 100% of immutable pairing and cryptographic fields."""
    if not original.verify_integrity() or not candidate.verify_integrity():
        msg = "Manifest cryptographic integrity verification failed."
        raise ManifestImmutabilityError(msg)
    if original.draw_id != candidate.draw_id:
        msg = "Immutable draw_id cannot be modified during status update."
        raise ManifestImmutabilityError(msg)
    if not hmac.compare_digest(original.manifest_hash, candidate.manifest_hash):
        msg = "Immutable manifest_hash mismatch detected."
        raise ManifestImmutabilityError(msg)
    if len(original.entries) != len(candidate.entries):
        msg = "Participant entry count cannot change after draw initialization."
        raise ManifestImmutabilityError(msg)

    for orig_entry, cand_entry in zip(original.entries, candidate.entries, strict=True):
        if orig_entry.immutable_fingerprint() != cand_entry.immutable_fingerprint():
            msg = f"Immutable pairing fields altered for participant '{orig_entry.giver_id}'."
            raise ManifestImmutabilityError(msg)


def apply_reveal_mutation(
    manifest: DrawManifest,
    giver_id: str,
    revealed_at_iso: str,
) -> tuple[DrawManifest, EncryptedEntry]:
    """Produce a copy of manifest with updated reveal metadata for giver_id."""
    updated_manifest = manifest.model_copy(deep=True)
    matched_entry: EncryptedEntry | None = None
    for entry in updated_manifest.entries:
        if entry.giver_id == giver_id:
            entry.status = ParticipantStatus.REVEALED
            if entry.first_revealed_at is None:
                entry.first_revealed_at = revealed_at_iso
            entry.last_revealed_at = revealed_at_iso
            entry.reveal_count += 1
            matched_entry = entry.model_copy(deep=True)
            break

    if matched_entry is None:
        msg = f"Unknown participant giver_id '{giver_id}'."
        raise KeyError(msg)

    validate_update_preserves_immutability(manifest, updated_manifest)
    return updated_manifest, matched_entry


def apply_fallback_sent_mutation(
    manifest: DrawManifest,
    giver_ids: Sequence[str],
    sent_at_iso: str,
) -> DrawManifest:
    """Mark PENDING participants in giver_ids as FALLBACK_SENT without touching REVEALED."""
    target_set = set(giver_ids)
    updated_manifest = manifest.model_copy(deep=True)
    for entry in updated_manifest.entries:
        if entry.giver_id in target_set and entry.status == ParticipantStatus.PENDING:
            entry.status = ParticipantStatus.FALLBACK_SENT
            entry.last_revealed_at = sent_at_iso

    validate_update_preserves_immutability(manifest, updated_manifest)
    return updated_manifest


def apply_check_in_status_mutation(
    manifest: DrawManifest,
    giver_id: str,
    *,
    answer: bool | None,
    updated_at_iso: str,
    email_draw_id: str | None = None,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
) -> tuple[DrawManifest, EncryptedEntry]:
    """Apply one tri-state check-in answer while suppressing stale email confirmations.

    ``None`` clears the selected status and timestamp. Email-scoped calls reject a changed
    draw and ignore duplicate or backward answers; organizer calls always apply the choice.
    """
    if email_draw_id is not None and email_draw_id != manifest.draw_id:
        raise ManifestStorageError("The active draw has changed.", retryable=False)
    spec = CHECK_IN_SPECS[purpose]
    for index, current in enumerate(manifest.entries):
        if current.giver_id != giver_id:
            continue
        current_answer = cast(bool | None, getattr(current, spec.status_attr))
        if email_draw_id is not None and (current_answer or current_answer is answer):
            return manifest, current.model_copy(deep=True)

        updated = manifest.model_copy(deep=True)
        entry = updated.entries[index]
        setattr(entry, spec.status_attr, answer)
        setattr(entry, spec.status_at_attr, None if answer is None else updated_at_iso)
        validate_update_preserves_immutability(manifest, updated)
        return updated, entry.model_copy(deep=True)

    raise KeyError(f"Unknown participant giver_id '{giver_id}'.")


def apply_dispatch_status_mutation(
    manifest: DrawManifest,
    giver_id: str,
    *,
    dispatched: bool | None,
    updated_at_iso: str,
    email_draw_id: str | None = None,
) -> tuple[DrawManifest, EncryptedEntry]:
    """Return the original manifest for duplicate or backward email confirmations."""
    return apply_check_in_status_mutation(
        manifest,
        giver_id,
        answer=dispatched,
        updated_at_iso=updated_at_iso,
        email_draw_id=email_draw_id,
        purpose=CheckInPurpose.DISPATCH,
    )


def apply_reset_status_mutation(
    manifest: DrawManifest,
    *,
    giver_ids: Sequence[str] | None = None,
    only_fallback_sent: bool = False,
) -> DrawManifest:
    """Reset targeted or FALLBACK_SENT participant entries back to PENDING with reveal_count=0."""
    known_ids = {entry.giver_id for entry in manifest.entries}
    target_set: set[str] | None = None
    if giver_ids is not None:
        target_set = set(giver_ids)
        unknown = target_set - known_ids
        if unknown:
            first_unknown = sorted(unknown)[0]
            msg = f"Unknown participant giver_id '{first_unknown}'."
            raise KeyError(msg)

    updated_manifest = manifest.model_copy(deep=True)
    for entry in updated_manifest.entries:
        if target_set is not None and entry.giver_id not in target_set:
            continue
        if only_fallback_sent and entry.status != ParticipantStatus.FALLBACK_SENT:
            continue
        if entry.status != ParticipantStatus.PENDING or entry.reveal_count or entry.dispatched:
            entry.previously_disclosed = True
        entry.status = ParticipantStatus.PENDING
        entry.first_revealed_at = None
        entry.last_revealed_at = None
        entry.reveal_count = 0
        if not only_fallback_sent:
            entry.dispatched = None
            entry.dispatched_at = None

    validate_update_preserves_immutability(manifest, updated_manifest)
    return updated_manifest
