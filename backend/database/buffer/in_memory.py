"""Stage changes in process memory and commit them to the active plugin in grouped writes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from backend.constants import (
    DISPATCH_KINDS,
    PAIRING_SWAP_SIZE,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    STORAGE_MAX_RETRIES,
    STORAGE_RETRY_BASE_DELAY_SECONDS,
    BufferTxOp,
    EmailCampaignKind,
)
from backend.database.exceptions import (
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
    RegistrationClosedError,
    TargetedWriteUnavailableError,
)
from backend.database.interface import LegacyCommittedManifestStore, ManifestRepository
from backend.database.mutations import (
    apply_dispatch_status_mutation,
    apply_fallback_sent_mutation,
    apply_reset_status_mutation,
    apply_reveal_mutation,
    validate_update_preserves_immutability,
)
from backend.models.domain import (
    CampaignDelivery,
    DispatchRequest,
    DrawManifest,
    EncryptedEntry,
    ParticipantInput,
)
from backend.services.excel_io import validate_and_append_registration

logger = logging.getLogger(__name__)


class InMemoryStagedRepository(ManifestRepository):
    """Verified in-memory cache that stages status changes and commits them with CAS writes."""

    def __init__(
        self,
        store: LegacyCommittedManifestStore,
        *,
        max_retries: int = STORAGE_MAX_RETRIES,
        retry_base_delay: float = STORAGE_RETRY_BASE_DELAY_SECONDS,
        flush_interval_seconds: float = STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    ) -> None:
        """Set up an empty cache over the committed store with retry and flush settings."""
        self._store = store
        self._lock = asyncio.Lock()
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay
        self._flush_interval_seconds = flush_interval_seconds
        self._cached_manifest: DrawManifest | None = None
        self._cache_loaded = False
        self._dirty = False
        self._cached_registrations: list[ParticipantInput] | None = None
        self._registration_open = True
        self._stop_event: asyncio.Event | None = None
        self._bg_task: asyncio.Task[None] | None = None

    @property
    def is_dirty(self) -> bool:
        """Return True when staged changes are awaiting commit."""
        return self._dirty

    # Storage hooks; the Redis buffer overrides these to keep its staging area in step.

    async def _read_manifest(self) -> DrawManifest | None:
        """Read the active target draw, falling back to the unmigrated envelope."""
        if self._store.targeted_writes_enabled:
            try:
                return await self._store.read_active_draw()
            except TargetedWriteUnavailableError:
                pass
        return await self._store.read_committed_manifest()

    async def _write_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        """Write the draw straight to the committed store, passing on the CAS values."""
        await self._store.write_committed_manifest(
            manifest,
            expected_draw_id=expected_draw_id,
            expected_manifest_hash=expected_manifest_hash,
            allow_overwrite=allow_overwrite,
        )

    async def _read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Read signups and the open flag from the committed store."""
        return await self._store.read_committed_registrations()

    async def _write_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Write signups and the open flag straight to the committed store."""
        await self._store.write_committed_registrations(
            participants, registration_open=registration_open
        )

    async def _stage_unlocked(self, updated: DrawManifest, change: dict[str, Any]) -> None:
        """Hold a verified change until the next commit."""
        _ = change
        self._cached_manifest = updated
        self._cache_loaded = True
        self._dirty = True

    async def _clear_stage_unlocked(self) -> None:
        """Forget staged changes outside process memory (nothing to do here)."""

    async def _complete_targeted_write_unlocked(self, updated: DrawManifest) -> None:
        """Publish a focused database result into the local verified cache."""
        self._cached_manifest = updated
        self._cache_loaded = True
        self._dirty = False
        await self._clear_stage_unlocked()

    async def _publish_rotation(
        self, original: DrawManifest, updated: DrawManifest, selected: Sequence[str]
    ) -> None:
        """Write the rotated draw with a compare-and-set against the original draw."""
        _ = selected
        await self._write_manifest(
            updated,
            expected_draw_id=original.draw_id,
            expected_manifest_hash=original.manifest_hash,
        )

    # Registrations

    async def _load_registrations_unlocked(self) -> list[ParticipantInput]:
        """Reload signups and the open flag into the cache; the caller holds the lock."""
        participants, is_open = await self._read_registrations()
        if is_open is None:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            is_open = self._cached_manifest is None
        self._registration_open = is_open
        self._cached_registrations = list(participants)
        return list(participants)

    async def fetch_registrations(self) -> list[ParticipantInput]:
        """Fetch collected participant registrations."""
        async with self._lock:
            if self._cached_registrations is None:
                await self._load_registrations_unlocked()
            return list(self._cached_registrations or [])

    async def is_registration_open(self) -> bool:
        """Return True if self-service participant registration is currently open."""
        async with self._lock:
            if self._cached_registrations is None:
                await self._load_registrations_unlocked()
            return self._registration_open

    async def set_registration_open(self, is_open: bool) -> bool:
        """Open or close self-service participant registration and persist state."""
        async with self._lock:
            if self._cached_registrations is None:
                await self._load_registrations_unlocked()
            await self._write_registrations(
                self._cached_registrations or [], registration_open=is_open
            )
            self._registration_open = is_open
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
    ) -> list[ParticipantInput]:
        """Validate, sanitize, and persist a new participant signup if registration is open."""
        async with self._lock:
            current = await self._load_registrations_unlocked()
            if not self._registration_open:
                msg = "Participant registration has been closed by the organizer."
                raise RegistrationClosedError(msg)
            updated = validate_and_append_registration(
                current,
                name=name,
                email=email,
                address=address,
                phone=phone,
                interests=interests,
                please_avoid=please_avoid,
            )
            await self._write_registrations(updated, registration_open=True)
            self._cached_registrations = list(updated)
            return list(updated)

    # Draw cache and commit

    async def _load_into_cache_unlocked(self) -> DrawManifest | None:
        """Load and verify the committed draw into the cache; the caller holds the lock."""
        manifest = await self._read_manifest()
        if manifest is not None and not manifest.verify_integrity():
            msg = "Stored DrawManifest failed cryptographic integrity check."
            raise ManifestImmutabilityError(msg)
        self._cached_manifest = manifest.model_copy(deep=True) if manifest is not None else None
        self._cache_loaded = manifest is not None
        self._dirty = False
        return self._cached_manifest

    async def _require_manifest_unlocked(self) -> DrawManifest:
        """Return the cached draw, loading it first, or raise if no draw exists."""
        if not self._cache_loaded:
            await self._load_into_cache_unlocked()
        if self._cached_manifest is None:
            msg = "No active DrawManifest found in repository."
            raise ManifestNotFoundError(msg)
        return self._cached_manifest

    async def _write_with_retries_unlocked(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        """Write the draw, retrying temporary storage failures with growing delays."""
        last_error: ManifestStorageError | None = None
        for attempt in range(self._max_retries):
            try:
                await self._write_manifest(
                    manifest,
                    expected_draw_id=expected_draw_id,
                    expected_manifest_hash=expected_manifest_hash,
                    allow_overwrite=allow_overwrite,
                )
                return
            except ManifestStorageError as exc:
                if not exc.retryable:
                    raise
                last_error = exc
                if attempt + 1 < self._max_retries:
                    await asyncio.sleep(self._retry_base_delay * (2**attempt))
        msg = "Failed to persist DrawManifest after bounded retries."
        raise ManifestStorageError(msg, retryable=False) from last_error

    async def _flush_unlocked(self) -> bool:
        """Verify and commit the staged draw; the caller holds the lock."""
        if not self._dirty or self._cached_manifest is None:
            return False
        if not self._cached_manifest.verify_integrity():
            msg = "Cached DrawManifest failed cryptographic integrity check prior to flush."
            raise ManifestImmutabilityError(msg)
        try:
            await self._write_with_retries_unlocked(
                self._cached_manifest,
                expected_draw_id=self._cached_manifest.draw_id,
                expected_manifest_hash=self._cached_manifest.manifest_hash,
            )
        except ManifestOverwriteError:
            self._cached_manifest = None
            self._cache_loaded = False
            self._dirty = False
            await self._clear_stage_unlocked()
            raise
        self._dirty = False
        return True

    async def flush(self) -> bool:
        """Commit staged changes to the active plugin in a single grouped write."""
        async with self._lock:
            return await self._flush_unlocked()

    async def refresh_if_clean(self) -> DrawManifest | None:
        """Refresh cache from committed storage only when no staged changes are pending."""
        async with self._lock:
            if self._dirty and self._cached_manifest is not None:
                return self._cached_manifest.model_copy(deep=True)
            loaded = await self._load_into_cache_unlocked()
            return loaded.model_copy(deep=True) if loaded is not None else None

    async def fetch_manifest(self) -> DrawManifest | None:
        """Fetch the active DrawManifest from the verified cache (or load on first access)."""
        async with self._lock:
            if not self._cache_loaded:
                loaded = await self._load_into_cache_unlocked()
                return loaded.model_copy(deep=True) if loaded is not None else None
            if self._cached_manifest is None:
                return None
            if not self._cached_manifest.verify_integrity():
                msg = "Cached DrawManifest failed cryptographic integrity check."
                raise ManifestImmutabilityError(msg)
            return self._cached_manifest.model_copy(deep=True)

    async def initialize_manifest(
        self,
        manifest: DrawManifest,
        *,
        force_reinitialize: bool = False,
    ) -> DrawManifest:
        """Persist a newly generated DrawManifest immediately, refusing accidental overwrites."""
        if not manifest.verify_integrity():
            msg = "Cannot initialize DrawManifest: proof report or manifest hash invalid."
            raise ManifestImmutabilityError(msg)

        async with self._lock:
            existing = (
                self._cached_manifest
                if self._cache_loaded and self._cached_manifest is not None
                else await self._read_manifest()
            )
            if existing is not None and not force_reinitialize:
                msg = (
                    f"Active DrawManifest '{existing.draw_id}' already exists. "
                    "Pass force_reinitialize=True to replace it intentionally."
                )
                raise ManifestOverwriteError(msg)
            if self._store.targeted_writes_enabled:
                try:
                    await self._store.create_draw(manifest, force_reinitialize=force_reinitialize)
                except TargetedWriteUnavailableError:
                    await self._write_with_retries_unlocked(
                        manifest, allow_overwrite=force_reinitialize
                    )
            else:
                await self._write_with_retries_unlocked(
                    manifest, allow_overwrite=force_reinitialize
                )
            await self._clear_stage_unlocked()
            self._cached_manifest = manifest.model_copy(deep=True)
            self._cache_loaded = True
            self._dirty = False
            self._registration_open = False
            if self._cached_registrations is not None:
                try:
                    await self._write_registrations(
                        self._cached_registrations, registration_open=False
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
        """Publish one verified rotation without using the draw reinitialization path."""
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
            if self._dirty and not await self._flush_unlocked():
                raise ManifestStorageError("Unable to flush pending changes.", retryable=False)
            # Read committed state so the plugin's conditional write checks what was compared.
            current = await self._read_manifest()
            if current != original:
                raise ManifestOverwriteError("The draw changed. Preview again.")
            targeted = False
            if self._store.targeted_writes_enabled:
                try:
                    await self._store.swap_pairings(original, updated, selected)
                except TargetedWriteUnavailableError:
                    await self._publish_rotation(original, updated, selected)
                else:
                    targeted = True
            else:
                await self._publish_rotation(original, updated, selected)
            if targeted:
                await self._complete_targeted_write_unlocked(updated)
            else:
                self._cached_manifest = updated.model_copy(deep=True)
                self._cache_loaded = True

    # Status changes

    async def record_current_reveal(
        self, opened: EncryptedEntry, revealed_at_iso: str
    ) -> EncryptedEntry:
        """Do not disclose an old recipient if a rotation won the race with decryption."""
        async with self._lock:
            if not self._dirty:
                await self._load_into_cache_unlocked()
            current = self._cached_manifest
            if current is None or not any(
                entry.giver_id == opened.giver_id
                and entry.match_commitment_hash == opened.match_commitment_hash
                for entry in current.entries
            ):
                raise ManifestOverwriteError("The match changed during reveal.")
            result = await self._record_reveal_unlocked(opened.giver_id, revealed_at_iso)
            if self._dirty and not await self._flush_unlocked():
                raise ManifestStorageError("Reveal not recorded.", retryable=False)
            return result

    async def record_reveal(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
        """Stage a participant reveal (<1 ms) for the next grouped commit."""
        async with self._lock:
            return await self._record_reveal_unlocked(giver_id, revealed_at_iso)

    async def _record_reveal_unlocked(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
        """Stage a reveal for this giver; the caller holds the lock."""
        current = await self._require_manifest_unlocked()
        updated, matched_entry = apply_reveal_mutation(current, giver_id, revealed_at_iso)
        if self._store.targeted_writes_enabled:
            try:
                await self._store.record_reveal(current.draw_id, giver_id, revealed_at_iso)
            except TargetedWriteUnavailableError:
                pass
            else:
                await self._complete_targeted_write_unlocked(updated)
                return matched_entry
        await self._stage_unlocked(updated, {"op": BufferTxOp.REVEAL.value, "giver_id": giver_id})
        return matched_entry

    async def mark_dispatch_requested(
        self, *, draw_id: str, giver_ids: Sequence[str], arrival_date_label: str
    ) -> None:
        """Persist acknowledged check-ins without changing or resetting participant answers."""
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

    async def record_campaign(
        self,
        draw_id: str,
        kind: EmailCampaignKind,
        delivery: CampaignDelivery,
        *,
        previous: CampaignDelivery | None = None,
        manual: bool = False,
    ) -> None:
        """Persist confirmed recipients and the retry set in the same draw write."""
        targets = set(delivery.sent)
        async with self._lock:
            if self._dirty and not await self._flush_unlocked():
                raise ManifestStorageError("Unable to flush pending updates.", retryable=False)
            current = await self._load_into_cache_unlocked()
            if current is None or current.draw_id != draw_id:
                raise ManifestStorageError("The active draw has changed.", retryable=False)
            if not targets.union(delivery.failed).issubset(
                entry.giver_id for entry in current.entries
            ):
                raise ManifestStorageError("The campaign audience has changed.", retryable=False)
            if previous is not None and current.deliveries.get(kind) != previous:
                raise ManifestStorageError("The campaign has changed.", retryable=False)
            if kind == EmailCampaignKind.UNREVEALED_FALLBACK:
                updated = apply_fallback_sent_mutation(current, delivery.sent, delivery.recorded_at)
            else:
                updated = current.model_copy(deep=True)
            if kind in DISPATCH_KINDS:
                receipt = DispatchRequest(
                    sent_at=delivery.recorded_at, arrival_date_label=delivery.arrival_date_label
                )
                for entry in updated.entries:
                    if entry.giver_id in targets:
                        entry.dispatch_request = receipt
            if not manual:
                if previous is not None:
                    delivery = delivery.model_copy(update={"sent": previous.sent + delivery.sent})
                updated.deliveries[kind] = delivery
            validate_update_preserves_immutability(current, updated)
            if self._store.targeted_writes_enabled:
                try:
                    await self._store.record_campaign_result(
                        draw_id,
                        kind,
                        delivery,
                        previous=previous,
                        manual=manual,
                    )
                except TargetedWriteUnavailableError:
                    pass
                else:
                    await self._complete_targeted_write_unlocked(updated)
                    return
            await self._write_with_retries_unlocked(
                updated, expected_draw_id=draw_id, expected_manifest_hash=current.manifest_hash
            )
            self._cached_manifest = updated

    async def record_dispatch_status(
        self,
        giver_id: str,
        *,
        dispatched: bool,
        updated_at_iso: str,
        email_draw_id: str | None = None,
    ) -> EncryptedEntry:
        """Stage a participant gift dispatch answer (<1 ms) for the next grouped commit."""
        async with self._lock:
            current = await self._require_manifest_unlocked()
            updated, matched_entry = apply_dispatch_status_mutation(
                current,
                giver_id,
                dispatched=dispatched,
                updated_at_iso=updated_at_iso,
                email_draw_id=email_draw_id,
            )
            if updated is current:
                return matched_entry
            if self._store.targeted_writes_enabled:
                try:
                    await self._store.record_dispatch(
                        current.draw_id,
                        giver_id,
                        dispatched=dispatched,
                        updated_at_iso=updated_at_iso,
                    )
                except TargetedWriteUnavailableError:
                    pass
                else:
                    await self._complete_targeted_write_unlocked(updated)
                    return matched_entry
            await self._stage_unlocked(
                updated,
                {
                    "op": BufferTxOp.DISPATCH_STATUS.value,
                    "giver_id": giver_id,
                    "dispatched": dispatched,
                },
            )
            return matched_entry

    async def mark_fallback_sent(
        self,
        giver_ids: Sequence[str],
        sent_at_iso: str,
    ) -> DrawManifest:
        """Mark unrevealed participants as FALLBACK_SENT and commit immediately for safety."""
        async with self._lock:
            current = await self._require_manifest_unlocked()
            updated = apply_fallback_sent_mutation(current, giver_ids, sent_at_iso)
            await self._stage_unlocked(
                updated, {"op": BufferTxOp.FALLBACK_SENT.value, "giver_ids": list(giver_ids)}
            )
            await self._flush_unlocked()
            return updated.model_copy(deep=True)

    async def reset_status(
        self,
        *,
        giver_ids: Sequence[str] | None = None,
        only_fallback_sent: bool = False,
    ) -> DrawManifest:
        """Reset targeted or FALLBACK_SENT participants back to PENDING and commit immediately."""
        async with self._lock:
            current = await self._require_manifest_unlocked()
            updated = apply_reset_status_mutation(
                current, giver_ids=giver_ids, only_fallback_sent=only_fallback_sent
            )
            await self._stage_unlocked(
                updated,
                {
                    "op": BufferTxOp.RESET_STATUS.value,
                    "giver_ids": list(giver_ids) if giver_ids is not None else None,
                    "only_fallback_sent": only_fallback_sent,
                },
            )
            await self._flush_unlocked()
            return updated.model_copy(deep=True)

    # Background commit worker

    async def _periodic_flush_worker(self, stop_event: asyncio.Event) -> None:
        """Until stopped, commit staged changes or refresh the cache on each interval."""
        while not stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self._flush_interval_seconds)
            if stop_event.is_set():
                break
            if self._dirty:
                try:
                    await self.flush()
                except ManifestStorageError:
                    logger.warning(
                        "Periodic manifest batch flush failed transiently; retaining dirty state.",
                        exc_info=True,
                    )
            else:
                try:
                    await self.refresh_if_clean()
                except ManifestStorageError:
                    logger.warning(
                        "Periodic manifest cache refresh failed transiently; keeping cached state.",
                        exc_info=True,
                    )

    async def start_background_sync(self) -> None:
        """Start the periodic commit worker."""
        if self._bg_task is not None and not self._bg_task.done():
            return
        stop_event = asyncio.Event()
        self._stop_event = stop_event
        self._bg_task = asyncio.create_task(self._periodic_flush_worker(stop_event))

    async def stop_background_sync(self) -> None:
        """Stop the worker, commit staged changes, and always release buffer resources."""
        try:
            if self._stop_event is not None:
                self._stop_event.set()
            if self._bg_task is not None:
                try:
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._bg_task
                finally:
                    self._bg_task = None
            self._stop_event = None
            if self._dirty:
                try:
                    await self.flush()
                except ManifestStorageError:
                    logger.exception("Final shutdown manifest flush failed after bounded retries.")
        finally:
            await self.close()

    async def close(self) -> None:
        """Nothing to release for the in-memory buffer."""
