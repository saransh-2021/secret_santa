"""Abstract write-behind manifest repository with bounded retries and safe cleanup."""

from __future__ import annotations

import abc
import asyncio
import contextlib
import logging
from collections.abc import Sequence
from datetime import UTC, datetime

from backend.constants import (
    DISPATCH_KINDS,
    PAIRING_SWAP_SIZE,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    STORAGE_MAX_RETRIES,
    STORAGE_RETRY_BASE_DELAY_SECONDS,
    EmailCampaignKind,
)
from backend.database.interface import ManifestRepository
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
from backend.repositories.exceptions import (
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
    RegistrationClosedError,
)
from backend.services.excel_io import validate_and_append_registration

logger = logging.getLogger(__name__)


class BaseManifestRepository(ManifestRepository):
    """Async write-behind repository with in-memory cache, batch flush, and retry policy."""

    def __init__(
        self,
        *,
        max_retries: int = STORAGE_MAX_RETRIES,
        retry_base_delay: float = STORAGE_RETRY_BASE_DELAY_SECONDS,
        flush_interval_seconds: float = STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    ) -> None:
        self._lock = asyncio.Lock()
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay
        self._flush_interval_seconds = flush_interval_seconds
        self._cached_manifest: DrawManifest | None = None
        self._cache_loaded = False
        self._dirty = False
        self._cached_registrations: list[ParticipantInput] | None = None
        self._registration_open: bool = True
        self._stop_event: asyncio.Event | None = None
        self._bg_task: asyncio.Task[None] | None = None

    @property
    def is_dirty(self) -> bool:
        """Return True when in-memory status updates are awaiting storage flush."""
        return self._dirty

    @abc.abstractmethod
    async def _read_raw_manifest(self) -> DrawManifest | None:
        """Read and parse raw manifest without holding lock."""

    @abc.abstractmethod
    async def _write_raw_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        """Write serialized manifest without holding lock."""

    async def _read_raw_registrations(self) -> list[ParticipantInput]:
        """Read participant registrations from underlying storage (defaults to cached list)."""
        return list(self._cached_registrations or [])

    async def _write_raw_registrations(self, participants: Sequence[ParticipantInput]) -> None:
        """Write participant registrations to underlying storage."""
        self._cached_registrations = list(participants)

    async def fetch_registrations(self) -> list[ParticipantInput]:
        """Fetch collected participant registrations."""
        async with self._lock:
            if self._cached_registrations is None:
                self._cached_registrations = await self._read_raw_registrations()
            return list(self._cached_registrations)

    async def is_registration_open(self) -> bool:
        """Return True if self-service participant registration (/register) is currently open."""
        async with self._lock:
            if self._cached_registrations is None:
                self._cached_registrations = await self._read_raw_registrations()
            return self._registration_open

    async def set_registration_open(self, is_open: bool) -> bool:
        """Open or close self-service participant registration and persist state."""
        async with self._lock:
            if self._cached_registrations is None:
                self._cached_registrations = await self._read_raw_registrations()
            self._registration_open = is_open
            await self._write_raw_registrations(self._cached_registrations)
            return self._registration_open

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
            current = await self._read_raw_registrations()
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
            await self._write_raw_registrations(updated)
            self._cached_registrations = list(updated)
            return list(updated)

    async def _load_into_cache_unlocked(self) -> DrawManifest | None:
        manifest = await self._read_raw_manifest()
        if manifest is not None and not manifest.verify_integrity():
            msg = "Stored DrawManifest failed cryptographic integrity check."
            raise ManifestImmutabilityError(msg)
        self._cached_manifest = manifest.model_copy(deep=True) if manifest is not None else None
        self._cache_loaded = manifest is not None
        self._dirty = False
        return self._cached_manifest

    async def _sync_default_registration_open_unlocked(self) -> None:
        """Default registration to closed when an active draw exists and no state file is stored."""
        if self._cached_manifest is None and not self._cache_loaded:
            await self._load_into_cache_unlocked()
        self._registration_open = self._cached_manifest is None

    async def _write_with_retries_unlocked(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        last_error: ManifestStorageError | None = None
        for attempt in range(self._max_retries):
            try:
                await self._write_raw_manifest(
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
            raise
        self._dirty = False
        return True

    async def flush(self) -> bool:
        """Flush pending in-memory updates to storage in a single grouped write if dirty."""
        async with self._lock:
            return await self._flush_unlocked()

    async def refresh_if_clean(self) -> DrawManifest | None:
        """Refresh cache from underlying storage only when there are no pending dirty updates."""
        async with self._lock:
            if self._dirty and self._cached_manifest is not None:
                return self._cached_manifest.model_copy(deep=True)
            loaded = await self._load_into_cache_unlocked()
            return loaded.model_copy(deep=True) if loaded is not None else None

    async def fetch_manifest(self) -> DrawManifest | None:
        """Fetch active DrawManifest from verified in-memory cache (or load on first access)."""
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
                else await self._read_raw_manifest()
            )
            if existing is not None and not force_reinitialize:
                msg = (
                    f"Active DrawManifest '{existing.draw_id}' already exists. "
                    "Pass force_reinitialize=True to replace it intentionally."
                )
                raise ManifestOverwriteError(msg)
            await self._write_with_retries_unlocked(
                manifest,
                allow_overwrite=force_reinitialize,
            )
            self._cached_manifest = manifest.model_copy(deep=True)
            self._cache_loaded = True
            self._dirty = False
            self._registration_open = False
            if self._cached_registrations is not None:
                try:
                    await self._write_raw_registrations(self._cached_registrations)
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
            current = await self._load_into_cache_unlocked()
            if current != original:
                raise ManifestOverwriteError("The draw changed. Preview again.")
            await self._publish_rotation(original, updated, selected)
            self._cached_manifest = updated.model_copy(deep=True)

    async def _publish_rotation(
        self, original: DrawManifest, updated: DrawManifest, selected: Sequence[str]
    ) -> None:
        await self._write_raw_manifest(
            updated,
            expected_draw_id=original.draw_id,
            expected_manifest_hash=original.manifest_hash,
        )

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
        """Record a participant reveal in memory (<1 ms) and mark dirty for batched sync."""
        async with self._lock:
            return await self._record_reveal_unlocked(giver_id, revealed_at_iso)

    async def _record_reveal_unlocked(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
        if not self._cache_loaded:
            await self._load_into_cache_unlocked()
        if self._cached_manifest is None:
            raise ManifestNotFoundError("No active draw.")
        updated, matched_entry = apply_reveal_mutation(
            self._cached_manifest, giver_id, revealed_at_iso
        )
        self._cached_manifest = updated
        self._dirty = True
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
        """Record participant gift dispatch answer in memory (<1 ms) and mark dirty for sync."""
        async with self._lock:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            if self._cached_manifest is None:
                msg = "No active DrawManifest found in repository."
                raise ManifestNotFoundError(msg)

            updated, matched_entry = apply_dispatch_status_mutation(
                self._cached_manifest,
                giver_id,
                dispatched=dispatched,
                updated_at_iso=updated_at_iso,
                email_draw_id=email_draw_id,
            )
            if updated is self._cached_manifest:
                return matched_entry
            validate_update_preserves_immutability(self._cached_manifest, updated)
            self._cached_manifest = updated
            self._dirty = True
            return matched_entry

    async def mark_fallback_sent(
        self,
        giver_ids: Sequence[str],
        sent_at_iso: str,
    ) -> DrawManifest:
        """Mark unrevealed participants as FALLBACK_SENT and flush immediately for safety."""
        async with self._lock:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            if self._cached_manifest is None:
                msg = "No active DrawManifest found in repository."
                raise ManifestNotFoundError(msg)

            updated = apply_fallback_sent_mutation(
                self._cached_manifest,
                giver_ids,
                sent_at_iso,
            )
            validate_update_preserves_immutability(self._cached_manifest, updated)
            self._cached_manifest = updated
            self._dirty = True
            await self._flush_unlocked()
            return updated.model_copy(deep=True)

    async def reset_status(
        self,
        *,
        giver_ids: Sequence[str] | None = None,
        only_fallback_sent: bool = False,
    ) -> DrawManifest:
        """Reset targeted or FALLBACK_SENT participants back to PENDING (reveal_count=0)."""
        async with self._lock:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            if self._cached_manifest is None:
                msg = "No active DrawManifest found in repository."
                raise ManifestNotFoundError(msg)

            updated = apply_reset_status_mutation(
                self._cached_manifest,
                giver_ids=giver_ids,
                only_fallback_sent=only_fallback_sent,
            )
            validate_update_preserves_immutability(self._cached_manifest, updated)
            self._cached_manifest = updated
            self._dirty = True
            await self._flush_unlocked()
            return updated.model_copy(deep=True)

    async def _periodic_flush_worker(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self._flush_interval_seconds,
                )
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
        """Start periodic write-behind flush background worker."""
        if self._bg_task is not None and not self._bg_task.done():
            return
        stop_event = asyncio.Event()
        self._stop_event = stop_event
        self._bg_task = asyncio.create_task(self._periodic_flush_worker(stop_event))

    async def stop_background_sync(self) -> None:
        """Stop periodic worker, flush dirty state, and guarantee close() in finally."""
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
        """Release any underlying connection pools (no-op by default)."""
        return
