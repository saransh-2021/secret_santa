"""Direct application repository over focused relational store operations."""

from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import Sequence
from datetime import UTC, datetime

from backend.constants import (
    DISPATCH_KINDS,
    PAIRING_SWAP_SIZE,
    RECEIPT_KINDS,
    CheckInPurpose,
    EmailCampaignKind,
)
from backend.database.exceptions import (
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
    RegistrationClosedError,
    RegistrationNotFoundError,
)
from backend.database.interface import (
    CommittedManifestStore,
    ManifestRepository,
    StoredRegistrationAuth,
    recovery_queue_scope,
)
from backend.database.mutations import (
    apply_check_in_status_mutation,
    apply_dispatch_status_mutation,
    apply_fallback_sent_mutation,
    apply_reset_status_mutation,
    apply_reveal_mutation,
    validate_update_preserves_immutability,
)
from backend.models.domain import (
    CampaignDelivery,
    CheckInRequest,
    DrawManifest,
    EncryptedEntry,
    EncryptedThankYouRecord,
    ParticipantInput,
    ThankYouSubmissionResult,
    canonical_storage_datetime,
)
from backend.services.excel_io import (
    remove_and_reindex_registration,
    validate_and_append_registration_with_map,
    validate_and_rename_registration,
    validate_and_update_registration,
)

logger = logging.getLogger(__name__)


class RelationalManifestRepository(ManifestRepository):
    """Validate application operations and commit every change directly to relational rows."""

    def __init__(self, store: CommittedManifestStore) -> None:
        """Bind the repository to one focused committed store."""
        self._store = store
        self._lock = asyncio.Lock()

    @property
    def committed_store(self) -> CommittedManifestStore:
        """Expose the underlying store for post-commit change listener registration."""
        return self._store

    @property
    def is_dirty(self) -> bool:
        """Compatibility property that remains false after direct writes commit."""
        return False

    async def _verified_manifest(self) -> DrawManifest | None:
        """Read the active draw and fail before returning an integrity-invalid value."""
        manifest = await self._store.read_active_draw()
        if manifest is not None and not manifest.verify_integrity():
            raise ManifestImmutabilityError(
                "Stored DrawManifest failed cryptographic integrity check."
            )
        return manifest

    async def _required_manifest(self) -> DrawManifest:
        """Return the verified active draw or raise a specific missing-data error."""
        manifest = await self._verified_manifest()
        if manifest is None:
            raise ManifestNotFoundError("No active DrawManifest found in repository.")
        return manifest

    async def fetch_registrations(self) -> list[ParticipantInput]:
        """Read collected signup rows directly from relational storage."""
        participants, _ = await self._store.read_registrations()
        return list(participants)

    async def fetch_registration_metadata(
        self,
    ) -> tuple[tuple[tuple[str, str, str], ...], bool]:
        """Read plaintext signup metadata and resolve the effective open flag."""
        rows, is_open = await self._store.read_registration_metadata()
        if is_open is not None:
            return rows, is_open
        manifest = await self._verified_manifest()
        return rows, manifest is None and not rows

    async def is_registration_open(self) -> bool:
        """Read the current registration flag, defaulting closed once a draw exists."""
        participants, is_open = await self._store.read_registrations()
        if is_open is not None:
            return is_open
        manifest = await self._verified_manifest()
        return manifest is None and not participants

    async def set_registration_open(self, is_open: bool, *, force_reopen: bool = False) -> bool:
        """Open or close registration in the focused settings and registration transaction."""
        async with self._lock:
            if is_open and not force_reopen and await self._verified_manifest() is not None:
                raise ManifestOverwriteError("Active DrawManifest already exists.")
            environment = await self._store.read_environment_settings()
            auth_rows, _ = await self._store.read_registration_auth_rows()
            await self._store.write_registrations(
                auth_rows,
                registration_open=is_open,
                expected_updated_at=environment.updated_at if environment is not None else None,
            )
            return is_open

    async def add_registration(
        self,
        *,
        name: str,
        email: str,
        address: str,
        phone: str = "",
        interests: str = "",
        please_avoid: str = "",
        pin_verifier: bytes | None = None,
    ) -> list[ParticipantInput]:
        """Validate and atomically persist one signup while registration is open."""
        async with self._lock:
            environment = await self._store.read_environment_settings()
            auth_rows, is_open = await self._store.read_registration_auth_rows()
            if is_open is False or (
                is_open is None and await self._verified_manifest() is not None
            ):
                raise RegistrationClosedError(
                    "Participant registration has been closed by the organizer."
                )
            updated, old_to_new, created_giver_id = validate_and_append_registration_with_map(
                [row.participant for row in auth_rows],
                name=name,
                email=email,
                address=address,
                phone=phone,
                interests=interests,
                please_avoid=please_avoid,
            )
            new_to_old = {new_id: old_id for old_id, new_id in old_to_new.items()}
            auth_by_old = {row.participant.giver_id: row for row in auth_rows}
            now = canonical_storage_datetime(datetime.now(UTC))
            next_rows = [
                StoredRegistrationAuth(
                    participant=participant,
                    pin_verifier=pin_verifier,
                    registered_at=now,
                )
                if participant.giver_id == created_giver_id
                else StoredRegistrationAuth(
                    participant=participant,
                    pin_verifier=auth_by_old[new_to_old[participant.giver_id]].pin_verifier,
                    registered_at=auth_by_old[new_to_old[participant.giver_id]].registered_at,
                )
                for participant in updated
            ]
            await self._store.write_registrations(
                next_rows,
                registration_open=True,
                expected_updated_at=environment.updated_at if environment is not None else None,
            )
            return list(updated)

    async def fetch_registration_for_edit(self, email: str) -> StoredRegistrationAuth | None:
        """Return one open signup auth row for an email-based self-service edit."""
        cleaned = email.strip().lower()
        auth_rows, is_open = await self._store.read_registration_auth_rows()
        manifest = await self._verified_manifest()
        if is_open is False or (is_open is None and manifest is not None):
            raise RegistrationClosedError(
                "Participant registration has been closed by the organizer."
            )
        matched = next((row for row in auth_rows if row.participant.email.lower() == cleaned), None)
        if matched is None:
            return None
        if manifest is not None and canonical_storage_datetime(
            matched.registered_at
        ) <= canonical_storage_datetime(datetime.fromisoformat(manifest.created_at)):
            return StoredRegistrationAuth(
                participant=matched.participant,
                pin_verifier=None,
                registered_at=matched.registered_at,
            )
        return matched

    async def update_registration(
        self,
        *,
        current_email: str,
        expected_pin_verifier: bytes,
        name: str,
        email: str,
        address: str,
        phone: str = "",
        interests: str = "",
        please_avoid: str = "",
    ) -> tuple[list[ParticipantInput], ParticipantInput]:
        """Validate and persist an authenticated self-service registration edit."""
        async with self._lock:
            environment = await self._store.read_environment_settings()
            auth_rows, is_open = await self._store.read_registration_auth_rows()
            manifest = await self._verified_manifest()
            if is_open is False or (is_open is None and manifest is not None):
                raise RegistrationClosedError(
                    "Participant registration has been closed by the organizer."
                )
            cleaned = current_email.strip().lower()
            matched = next(
                (row for row in auth_rows if row.participant.email.lower() == cleaned), None
            )
            if matched is None:
                raise RegistrationNotFoundError("Participant registration was not found.")
            registration_predates_draw = manifest is not None and canonical_storage_datetime(
                matched.registered_at
            ) <= canonical_storage_datetime(datetime.fromisoformat(manifest.created_at))
            if (
                registration_predates_draw
                or matched.pin_verifier is None
                or not hmac.compare_digest(matched.pin_verifier, expected_pin_verifier)
            ):
                raise ManifestOverwriteError("Registration changed; sign in with your PIN again.")
            updated, old_to_new, updated_participant = validate_and_update_registration(
                [row.participant for row in auth_rows],
                target_giver_id=matched.participant.giver_id,
                name=name,
                email=email,
                address=address,
                phone=phone,
                interests=interests,
                please_avoid=please_avoid,
            )
            new_to_old = {new_id: old_id for old_id, new_id in old_to_new.items()}
            auth_by_old = {row.participant.giver_id: row for row in auth_rows}
            next_rows = [
                StoredRegistrationAuth(
                    participant=participant,
                    pin_verifier=auth_by_old[new_to_old[participant.giver_id]].pin_verifier,
                    registered_at=auth_by_old[new_to_old[participant.giver_id]].registered_at,
                )
                for participant in updated
            ]
            await self._store.write_registrations(
                next_rows,
                registration_open=True,
                expected_updated_at=environment.updated_at if environment is not None else None,
            )
            return list(updated), updated_participant

    async def rename_registration(
        self, *, giver_id: str, expected_name: str, name: str
    ) -> tuple[list[ParticipantInput], ParticipantInput]:
        """Rename one organizer-managed signup while preserving auth identity."""
        async with self._lock:
            environment = await self._store.read_environment_settings()
            auth_rows, is_open = await self._store.read_registration_auth_rows()
            manifest = await self._verified_manifest()
            effective_open = (
                is_open if is_open is not None else (manifest is None and not auth_rows)
            )
            if manifest is not None and not effective_open:
                raise ManifestOverwriteError(
                    "Reopen registration explicitly before editing signups while a draw is active."
                )
            target = next((row for row in auth_rows if row.participant.giver_id == giver_id), None)
            if target is None:
                raise RegistrationNotFoundError("Participant registration was not found.")
            if target.participant.name != expected_name.strip():
                raise ManifestOverwriteError("The signup roster changed. Refresh and try again.")
            updated, old_to_new, changed = validate_and_rename_registration(
                [row.participant for row in auth_rows],
                target_giver_id=giver_id,
                name=name,
            )
            new_to_old = {new_id: old_id for old_id, new_id in old_to_new.items()}
            auth_by_old = {row.participant.giver_id: row for row in auth_rows}
            next_rows = [
                StoredRegistrationAuth(
                    participant=participant,
                    pin_verifier=auth_by_old[new_to_old[participant.giver_id]].pin_verifier,
                    registered_at=auth_by_old[new_to_old[participant.giver_id]].registered_at,
                )
                for participant in updated
            ]
            await self._store.write_registrations(
                next_rows,
                registration_open=effective_open,
                expected_updated_at=environment.updated_at if environment is not None else None,
            )
            return list(updated), changed

    async def delete_registration(
        self, *, giver_id: str, expected_name: str
    ) -> tuple[list[ParticipantInput], ParticipantInput]:
        """Delete one organizer-managed signup while preserving surviving auth rows."""
        async with self._lock:
            environment = await self._store.read_environment_settings()
            auth_rows, is_open = await self._store.read_registration_auth_rows()
            manifest = await self._verified_manifest()
            effective_open = (
                is_open if is_open is not None else (manifest is None and not auth_rows)
            )
            if manifest is not None and not effective_open:
                raise ManifestOverwriteError(
                    "Reopen registration explicitly before editing signups while a draw is active."
                )
            target = next((row for row in auth_rows if row.participant.giver_id == giver_id), None)
            if target is None:
                raise RegistrationNotFoundError("Participant registration was not found.")
            if target.participant.name != expected_name.strip():
                raise ManifestOverwriteError("The signup roster changed. Refresh and try again.")
            updated, old_to_new, changed = remove_and_reindex_registration(
                [row.participant for row in auth_rows],
                target_giver_id=giver_id,
            )
            new_to_old = {new_id: old_id for old_id, new_id in old_to_new.items()}
            auth_by_old = {row.participant.giver_id: row for row in auth_rows}
            next_rows = [
                StoredRegistrationAuth(
                    participant=participant,
                    pin_verifier=auth_by_old[new_to_old[participant.giver_id]].pin_verifier,
                    registered_at=auth_by_old[new_to_old[participant.giver_id]].registered_at,
                )
                for participant in updated
            ]
            await self._store.write_registrations(
                next_rows,
                registration_open=effective_open,
                expected_updated_at=environment.updated_at if environment is not None else None,
            )
            return list(updated), changed

    async def flush(self) -> bool:
        """Compatibility no-op; perform no write and always return false."""
        return False

    async def refresh_if_clean(self) -> DrawManifest | None:
        """Compatibility name for a direct verified read of relational storage."""
        return await self._verified_manifest()

    async def fetch_manifest(self) -> DrawManifest | None:
        """Read the current verified draw directly from relational storage."""
        return await self._verified_manifest()

    async def initialize_manifest(
        self, manifest: DrawManifest, *, force_reinitialize: bool = False
    ) -> DrawManifest:
        """Create a verified draw and activate it only after all participant rows exist."""
        if not manifest.verify_integrity():
            raise ManifestImmutabilityError(
                "Cannot initialize DrawManifest: proof report or manifest hash invalid."
            )
        async with self._lock:
            existing = await self._verified_manifest()
            if existing is not None and not force_reinitialize:
                raise ManifestOverwriteError(
                    f"Active DrawManifest '{existing.draw_id}' already exists. "
                    "Pass force_reinitialize=True to replace it intentionally."
                )
            await self._store.create_draw(manifest, force_reinitialize=force_reinitialize)
            auth_rows, _ = await self._store.read_registration_auth_rows()
            try:
                await self._store.write_registrations(
                    auth_rows,
                    registration_open=False,
                    clear_pin_verifiers=True,
                )
            except ManifestStorageError:
                logger.warning(
                    "Unable to persist closed registration state during draw initialization.",
                    exc_info=True,
                )
            return manifest.model_copy(deep=True)

    async def replace_pairings(
        self, original: DrawManifest, updated: DrawManifest, selected: Sequence[str]
    ) -> None:
        """Publish one verified three-person rotation only from the exact reviewed state."""
        targets = set(selected)
        if (
            len(targets) != PAIRING_SWAP_SIZE
            or len(selected) != PAIRING_SWAP_SIZE
            or not updated.verify_integrity()
            or not original.verify_integrity()
            or not targets.issubset(
                entry.giver_id for entry in original.entries if entry.swap_eligible
            )
        ):
            raise ManifestImmutabilityError("Invalid three-way assignment change.")
        expected = original.model_copy(deep=True)
        expected.initial_manifest_hash = original.recovery_scope
        expected.proof_report = updated.proof_report
        expected.manifest_hash = updated.manifest_hash
        for before, after in zip(expected.entries, updated.entries, strict=True):
            if before.giver_id in targets:
                if before.match_commitment_hash == after.match_commitment_hash:
                    raise ManifestImmutabilityError("Each selected assignment must change.")
                before.user_encrypted_blob = after.user_encrypted_blob
                before.fallback_encrypted_blob = after.fallback_encrypted_blob
                before.commitment_salt_hex = after.commitment_salt_hex
                before.match_commitment_hash = after.match_commitment_hash
        if expected != updated:
            raise ManifestImmutabilityError("Unrelated draw changes are not permitted.")
        async with self._lock:
            current = await self._required_manifest()
            if current != original:
                raise ManifestOverwriteError("The draw changed. Preview again.")
            await self._store.swap_pairings(original, updated, selected)

    async def record_current_reveal(
        self, opened: EncryptedEntry, revealed_at_iso: str
    ) -> EncryptedEntry:
        """Refuse a reveal if a pairing swap changed the decrypted match."""
        async with self._lock:
            current = await self._required_manifest()
            if not any(
                entry.giver_id == opened.giver_id
                and entry.match_commitment_hash == opened.match_commitment_hash
                for entry in current.entries
            ):
                raise ManifestOverwriteError("The match changed during reveal.")
            return await self._store.record_reveal(
                current.draw_id, opened.giver_id, revealed_at_iso
            )

    async def record_reveal(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
        """Persist one reveal immediately and return the updated participant row."""
        current = await self._required_manifest()
        _, matched = apply_reveal_mutation(current, giver_id, revealed_at_iso)
        del matched
        return await self._store.record_reveal(current.draw_id, giver_id, revealed_at_iso)

    async def mark_dispatch_requested(
        self, *, draw_id: str, giver_ids: Sequence[str], arrival_date_label: str
    ) -> None:
        """Persist acknowledged dispatch requests without changing reveal state."""
        if not giver_ids:
            return
        await self.record_campaign(
            draw_id,
            EmailCampaignKind.DISPATCH_REQUEST,
            CampaignDelivery(
                recorded_at=datetime.now(UTC).isoformat(),
                sent=tuple(giver_ids),
                failed=(),
                arrival_date_label=arrival_date_label,
            ),
            manual=True,
        )

    async def mark_receipt_requested(
        self, *, draw_id: str, giver_ids: Sequence[str], arrival_date_label: str
    ) -> None:
        """Persist acknowledged receipt requests without changing dispatch state."""
        if not giver_ids:
            return
        await self.record_campaign(
            draw_id,
            EmailCampaignKind.RECEIPT_REQUEST,
            CampaignDelivery(
                recorded_at=datetime.now(UTC).isoformat(),
                sent=tuple(giver_ids),
                failed=(),
                arrival_date_label=arrival_date_label,
            ),
            manual=True,
        )

    async def record_campaign(
        self,
        draw_id: str,
        kind: EmailCampaignKind,
        delivery: CampaignDelivery,
        *,
        previous: CampaignDelivery | None = None,
        manual: bool = False,
    ) -> None:
        """Persist an acknowledged campaign after validating targeted ownership."""
        async with self._lock:
            current = await self._required_manifest()
            if current.draw_id != draw_id:
                raise ManifestStorageError("The active draw has changed.", retryable=False)
            targets = set(delivery.sent).union(delivery.failed)
            if not targets.issubset(entry.giver_id for entry in current.entries):
                raise ManifestStorageError("The campaign audience has changed.", retryable=False)
            if previous is not None and current.deliveries.get(kind) != previous:
                raise ManifestStorageError("The campaign has changed.", retryable=False)
            if kind == EmailCampaignKind.UNREVEALED_FALLBACK:
                updated = apply_fallback_sent_mutation(current, delivery.sent, delivery.recorded_at)
            else:
                updated = current.model_copy(deep=True)
            if kind in DISPATCH_KINDS or kind in RECEIPT_KINDS:
                request = CheckInRequest(
                    sent_at=delivery.recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                )
                request_attr = "dispatch_request" if kind in DISPATCH_KINDS else "receipt_request"
                for entry in updated.entries:
                    if entry.giver_id in delivery.sent:
                        setattr(entry, request_attr, request)
            if not manual:
                if previous is not None:
                    delivery = delivery.model_copy(update={"sent": previous.sent + delivery.sent})
                updated.deliveries[kind] = delivery
            validate_update_preserves_immutability(current, updated)
            await self._store.record_campaign_result(
                draw_id,
                kind,
                delivery,
                previous=previous,
                manual=manual,
            )

    async def record_dispatch_status(
        self,
        giver_id: str,
        *,
        dispatched: bool | None,
        updated_at_iso: str,
        email_draw_id: str | None = None,
        expected_draw_id: str | None = None,
    ) -> EncryptedEntry:
        """Validate and persist one tri-state dispatch answer.

        Raise ``ManifestOverwriteError`` when ``expected_draw_id`` is stale and ``KeyError``
        when the participant is not in the active draw.
        """
        current = await self._required_manifest()
        if expected_draw_id is not None and current.draw_id != expected_draw_id:
            raise ManifestOverwriteError("The active draw changed before the dispatch write.")
        updated, matched = apply_dispatch_status_mutation(
            current,
            giver_id,
            dispatched=dispatched,
            updated_at_iso=updated_at_iso,
            email_draw_id=email_draw_id,
        )
        if updated is current:
            return matched
        return await self._store.record_dispatch(
            current.draw_id,
            giver_id,
            dispatched=dispatched,
            updated_at_iso=updated_at_iso,
        )

    async def record_receipt_status(
        self,
        giver_id: str,
        *,
        received: bool | None,
        updated_at_iso: str,
        email_draw_id: str | None = None,
        expected_draw_id: str | None = None,
    ) -> EncryptedEntry:
        """Validate and persist one tri-state receipt answer.

        A submitted thank-you makes any value other than Yes a conflict; stale-draw and
        unknown-participant writes also raise domain errors before persistence.
        """
        current = await self._required_manifest()
        if expected_draw_id is not None and current.draw_id != expected_draw_id:
            raise ManifestOverwriteError("The active draw changed before the receipt write.")
        updated, matched = apply_check_in_status_mutation(
            current,
            giver_id,
            answer=received,
            updated_at_iso=updated_at_iso,
            email_draw_id=email_draw_id,
            purpose=CheckInPurpose.RECEIPT,
        )
        if updated is current:
            return matched
        return await self._store.record_receipt(
            current.draw_id,
            giver_id,
            received=received,
            updated_at_iso=updated_at_iso,
        )

    async def record_positive_receipt_thank_you(
        self,
        giver_id: str,
        *,
        thank_you: EncryptedThankYouRecord,
        updated_at_iso: str,
        email_draw_id: str | None = None,
    ) -> ThankYouSubmissionResult:
        """Validate and atomically store the participant's first thank-you submission.

        A prior manual Yes is valid and keeps its timestamp. Repeated content submission is
        idempotent; invalid draw or participant ownership raises ``ManifestStorageError``.
        """
        current = await self._required_manifest()
        if email_draw_id is not None and email_draw_id != current.draw_id:
            raise ManifestStorageError("The active draw has changed.", retryable=False)
        if thank_you.draw_id != current.draw_id or thank_you.recipient_giver_id != giver_id:
            raise ManifestStorageError(
                "The thank-you content does not belong to this participant and draw.",
                retryable=False,
            )
        _, matched = apply_check_in_status_mutation(
            current,
            giver_id,
            answer=True,
            updated_at_iso=updated_at_iso,
            email_draw_id=current.draw_id,
            purpose=CheckInPurpose.RECEIPT,
        )
        if await self._store.read_thank_you(current.draw_id, giver_id) is not None:
            return ThankYouSubmissionResult(receipt=matched, created=False)
        return await self._store.record_positive_receipt_thank_you(
            current.draw_id,
            giver_id,
            thank_you=thank_you,
            updated_at_iso=updated_at_iso,
            queue_scope=recovery_queue_scope(current),
        )

    async def fetch_thank_you(self, recipient_giver_id: str) -> EncryptedThankYouRecord | None:
        """Read the active draw's encrypted aggregate for private server-side use."""
        current = await self._required_manifest()
        return await self._store.read_thank_you(current.draw_id, recipient_giver_id)

    async def mark_fallback_sent(self, giver_ids: Sequence[str], sent_at_iso: str) -> DrawManifest:
        """Persist fallback status directly and return the resulting verified draw."""
        current = await self._required_manifest()
        updated = apply_fallback_sent_mutation(current, giver_ids, sent_at_iso)
        await self._store.mark_fallback_sent(current.draw_id, giver_ids, sent_at_iso)
        return updated.model_copy(deep=True)

    async def reset_status(
        self, *, giver_ids: Sequence[str] | None = None, only_fallback_sent: bool = False
    ) -> DrawManifest:
        """Persist participant status reset directly and return the resulting manifest."""
        current = await self._required_manifest()
        updated = apply_reset_status_mutation(
            current, giver_ids=giver_ids, only_fallback_sent=only_fallback_sent
        )
        await self._store.reset_participant_status(
            current.draw_id,
            giver_ids=giver_ids,
            only_fallback_sent=only_fallback_sent,
        )
        return updated.model_copy(deep=True)

    async def start_background_sync(self) -> None:
        """Compatibility no-op because direct writes need no sync process."""

    async def stop_background_sync(self) -> None:
        """Compatibility no-op because direct writes leave no pending sync work."""

    async def close(self) -> None:
        """Compatibility resource release; this repository retains no resources."""
