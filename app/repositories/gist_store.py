"""Async GitHub Gist repository with AES-256-GCM outer envelopes and 3-min batch flush."""

from __future__ import annotations

import abc
import asyncio
import contextlib
import hmac
import logging
from collections.abc import Sequence
from http import HTTPStatus

import httpx

from app.constants import (
    GIST_BATCH_FLUSH_INTERVAL_SECONDS,
    GIST_MANIFEST_FILENAME,
    GIST_MAX_RETRIES,
    GIST_REGISTRATIONS_FILENAME,
    GIST_RETRY_BASE_DELAY_SECONDS,
    GITHUB_API_ACCEPT_HEADER,
    GITHUB_API_BASE_URL,
    GITHUB_API_VERSION,
    HTTP_CONNECT_TIMEOUT,
    HTTP_POOL_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    PBKDF2_ITERATIONS,
    ParticipantStatus,
    StorageBackend,
)
from app.models.domain import DrawManifest, EncryptedEntry, ParticipantInput
from app.security.crypto import (
    CryptoDecryptionError,
    decrypt_manifest_envelope,
    decrypt_registrations_state_envelope,
    encrypt_manifest_envelope,
    encrypt_registrations_envelope,
)
from app.services.excel_io import validate_and_append_registration
from app.settings import AppSettings

logger = logging.getLogger(__name__)


class ManifestStorageError(RuntimeError):
    """Raised when reading or writing the underlying manifest store fails."""


class ManifestNotFoundError(ManifestStorageError):
    """Raised when no active DrawManifest exists in storage."""


class ManifestOverwriteError(ManifestStorageError):
    """Raised when attempting to overwrite an active DrawManifest without force flag."""


class ManifestImmutabilityError(ManifestStorageError):
    """Raised when any immutable pairing or cryptographic field is altered or invalid."""


class RegistrationClosedError(ManifestStorageError):
    """Raised when attempting to submit a participant registration while signups are closed."""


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


def _apply_reveal_mutation(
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


def _apply_fallback_sent_mutation(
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


def _apply_dispatch_status_mutation(
    manifest: DrawManifest,
    giver_id: str,
    *,
    dispatched: bool,
    updated_at_iso: str,
) -> tuple[DrawManifest, EncryptedEntry]:
    """Produce a copy of manifest with updated gift dispatch confirmation for giver_id."""
    updated_manifest = manifest.model_copy(deep=True)
    matched_entry: EncryptedEntry | None = None
    for entry in updated_manifest.entries:
        if entry.giver_id == giver_id:
            entry.dispatched = dispatched
            entry.dispatched_at = updated_at_iso
            matched_entry = entry.model_copy(deep=True)
            break

    if matched_entry is None:
        msg = f"Unknown participant giver_id '{giver_id}'."
        raise KeyError(msg)

    validate_update_preserves_immutability(manifest, updated_manifest)
    return updated_manifest, matched_entry


def _apply_reset_status_mutation(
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
        entry.status = ParticipantStatus.PENDING
        entry.first_revealed_at = None
        entry.last_revealed_at = None
        entry.reveal_count = 0
        if not only_fallback_sent:
            entry.dispatched = None
            entry.dispatched_at = None

    validate_update_preserves_immutability(manifest, updated_manifest)
    return updated_manifest


class BaseManifestRepository(abc.ABC):
    """Async write-behind repository with in-memory cache, 3-min batch flush, and retries."""

    def __init__(
        self,
        *,
        max_retries: int = GIST_MAX_RETRIES,
        retry_base_delay: float = GIST_RETRY_BASE_DELAY_SECONDS,
        flush_interval_seconds: float = GIST_BATCH_FLUSH_INTERVAL_SECONDS,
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
        """Return True when in-memory reveal updates are awaiting Gist flush."""
        return self._dirty

    @abc.abstractmethod
    async def _read_raw_manifest(self) -> DrawManifest | None:
        """Read and parse raw manifest without holding lock."""

    @abc.abstractmethod
    async def _write_raw_manifest(self, manifest: DrawManifest) -> None:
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

    async def _write_with_retries_unlocked(self, manifest: DrawManifest) -> None:
        last_error: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                await self._write_raw_manifest(manifest)
                return
            except ManifestImmutabilityError:
                raise
            except ManifestStorageError as exc:
                last_error = exc
                if attempt + 1 < self._max_retries:
                    await asyncio.sleep(self._retry_base_delay * (2**attempt))
        msg = "Failed to persist DrawManifest after bounded retries."
        raise ManifestStorageError(msg) from last_error

    async def _flush_unlocked(self) -> bool:
        if not self._dirty or self._cached_manifest is None:
            return False
        if not self._cached_manifest.verify_integrity():
            msg = "Cached DrawManifest failed cryptographic integrity check prior to flush."
            raise ManifestImmutabilityError(msg)
        await self._write_with_retries_unlocked(self._cached_manifest)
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
            await self._write_with_retries_unlocked(manifest)
            self._cached_manifest = manifest.model_copy(deep=True)
            self._cache_loaded = True
            self._dirty = False
            self._registration_open = False
            if self._cached_registrations:
                with contextlib.suppress(ManifestStorageError):
                    await self._write_raw_registrations(self._cached_registrations)
            return manifest.model_copy(deep=True)

    async def record_reveal(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
        """Record a participant reveal in memory (<1 ms) and mark dirty for batched Gist sync."""
        async with self._lock:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            if self._cached_manifest is None:
                msg = "No active DrawManifest found in repository."
                raise ManifestNotFoundError(msg)

            updated, matched_entry = _apply_reveal_mutation(
                self._cached_manifest,
                giver_id,
                revealed_at_iso,
            )
            validate_update_preserves_immutability(self._cached_manifest, updated)
            self._cached_manifest = updated
            self._dirty = True
            return matched_entry

    async def record_dispatch_status(
        self,
        giver_id: str,
        *,
        dispatched: bool,
        updated_at_iso: str,
    ) -> EncryptedEntry:
        """Record participant gift dispatch answer in memory (<1 ms) and mark dirty for sync."""
        async with self._lock:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            if self._cached_manifest is None:
                msg = "No active DrawManifest found in repository."
                raise ManifestNotFoundError(msg)

            updated, matched_entry = _apply_dispatch_status_mutation(
                self._cached_manifest,
                giver_id,
                dispatched=dispatched,
                updated_at_iso=updated_at_iso,
            )
            validate_update_preserves_immutability(self._cached_manifest, updated)
            self._cached_manifest = updated
            self._dirty = True
            return matched_entry

    async def mark_fallback_sent(
        self,
        giver_ids: Sequence[str],
        sent_at_iso: str,
    ) -> DrawManifest:
        """Mark unrevealed participants as FALLBACK_SENT and flush immediately for CLI safety."""
        async with self._lock:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            if self._cached_manifest is None:
                msg = "No active DrawManifest found in repository."
                raise ManifestNotFoundError(msg)

            updated = _apply_fallback_sent_mutation(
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

            updated = _apply_reset_status_mutation(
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
                        "Periodic Gist batch flush failed transiently; retaining dirty state."
                    )
            else:
                try:
                    await self.refresh_if_clean()
                except ManifestStorageError:
                    logger.warning(
                        "Periodic Gist cache refresh failed transiently; keeping cached state."
                    )

    async def start_background_sync(self) -> None:
        """Start periodic 3-minute write-behind flush background worker."""
        if self._bg_task is not None and not self._bg_task.done():
            return
        stop_event = asyncio.Event()
        self._stop_event = stop_event
        self._bg_task = asyncio.create_task(self._periodic_flush_worker(stop_event))

    async def stop_background_sync(self) -> None:
        """Stop periodic worker and immediately flush any pending dirty reveals on shutdown."""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._bg_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._bg_task
            self._bg_task = None
        self._stop_event = None
        if self._dirty:
            try:
                await self.flush()
            except ManifestStorageError:
                logger.error("Final shutdown Gist flush failed after bounded retries.")

    async def close(self) -> None:
        """Release any underlying connection pools (no-op for stateless HTTP repositories)."""
        return


class GitHubGistRepository(BaseManifestRepository):
    """Secret GitHub Gist repository storing full AES-256-GCM encrypted manifest envelopes."""

    def __init__(
        self,
        *,
        gist_id: str,
        github_token: str,
        master_encryption_key: str,
        api_base_url: str = GITHUB_API_BASE_URL,
        filename: str = GIST_MANIFEST_FILENAME,
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = GIST_MAX_RETRIES,
        retry_base_delay: float = GIST_RETRY_BASE_DELAY_SECONDS,
        flush_interval_seconds: float = GIST_BATCH_FLUSH_INTERVAL_SECONDS,
        pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        super().__init__(
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
            flush_interval_seconds=flush_interval_seconds,
        )
        if not gist_id.strip():
            msg = "GitHub Gist ID must not be empty."
            raise ValueError(msg)
        if not master_encryption_key:
            msg = "MASTER_ENCRYPTION_KEY must not be empty for GitHub Gist envelope encryption."
            raise ValueError(msg)
        self._gist_id = gist_id.strip()
        self._github_token = github_token.strip()
        self._master_encryption_key = master_encryption_key
        self._pbkdf2_iterations = pbkdf2_iterations
        self._api_base_url = api_base_url.rstrip("/")
        self._filename = filename
        self._transport = transport
        self.timeout = httpx.Timeout(
            connect=HTTP_CONNECT_TIMEOUT,
            read=HTTP_READ_TIMEOUT,
            write=HTTP_WRITE_TIMEOUT,
            pool=HTTP_POOL_TIMEOUT,
        )

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": GITHUB_API_ACCEPT_HEADER,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
        }
        if self._github_token:
            headers["Authorization"] = f"Bearer {self._github_token}"
        return headers

    def _gist_url(self) -> str:
        return f"{self._api_base_url}/gists/{self._gist_id}"

    async def _read_raw_manifest(self) -> DrawManifest | None:
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
            ) as client:
                response = await client.get(self._gist_url(), headers=self._headers())
        except httpx.HTTPError as exc:
            msg = f"Network error reading GitHub Gist ({type(exc).__name__})."
            raise ManifestStorageError(msg) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist GET failed with HTTP {response.status_code}."
            raise ManifestStorageError(msg)

        payload = response.json()
        files = payload.get("files") or {}
        file_obj = files.get(self._filename)
        if not isinstance(file_obj, dict):
            return None
        raw_content = str(file_obj.get("content") or "").strip()
        if not raw_content or raw_content == "{}":
            return None

        try:
            return await asyncio.to_thread(
                decrypt_manifest_envelope,
                raw_content,
                self._master_encryption_key,
                iterations=self._pbkdf2_iterations,
            )
        except CryptoDecryptionError as exc:
            msg = "Stored Gist envelope failed authenticated decryption or schema validation."
            raise ManifestImmutabilityError(msg) from exc

    async def _write_raw_manifest(self, manifest: DrawManifest) -> None:
        encrypted_envelope = await asyncio.to_thread(
            encrypt_manifest_envelope,
            manifest,
            self._master_encryption_key,
            iterations=self._pbkdf2_iterations,
        )
        body = {"files": {self._filename: {"content": encrypted_envelope}}}
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
            ) as client:
                response = await client.patch(
                    self._gist_url(),
                    headers=self._headers(),
                    json=body,
                )
        except httpx.HTTPError as exc:
            msg = f"Network error updating GitHub Gist ({type(exc).__name__})."
            raise ManifestStorageError(msg) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist PATCH failed with HTTP {response.status_code}."
            raise ManifestStorageError(msg)

    async def _read_raw_registrations(self) -> list[ParticipantInput]:
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
            ) as client:
                response = await client.get(self._gist_url(), headers=self._headers())
        except httpx.HTTPError as exc:
            msg = f"Network error reading GitHub Gist registrations ({type(exc).__name__})."
            raise ManifestStorageError(msg) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist GET failed with HTTP {response.status_code}."
            raise ManifestStorageError(msg)

        payload = response.json()
        files = payload.get("files") or {}
        file_obj = files.get(GIST_REGISTRATIONS_FILENAME)
        if not isinstance(file_obj, dict):
            return []
        raw_content = str(file_obj.get("content") or "").strip()
        if not raw_content or raw_content in {"{}", "[]"}:
            return []

        try:
            participants, is_open = await asyncio.to_thread(
                decrypt_registrations_state_envelope,
                raw_content,
                self._master_encryption_key,
                iterations=self._pbkdf2_iterations,
            )
            self._registration_open = is_open
            return participants
        except CryptoDecryptionError as exc:
            msg = "Stored Gist registrations envelope failed authenticated decryption."
            raise ManifestImmutabilityError(msg) from exc

    async def _write_raw_registrations(self, participants: Sequence[ParticipantInput]) -> None:
        encrypted_envelope = await asyncio.to_thread(
            encrypt_registrations_envelope,
            participants,
            self._master_encryption_key,
            registration_open=self._registration_open,
            iterations=self._pbkdf2_iterations,
        )
        body = {"files": {GIST_REGISTRATIONS_FILENAME: {"content": encrypted_envelope}}}
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
            ) as client:
                response = await client.patch(
                    self._gist_url(),
                    headers=self._headers(),
                    json=body,
                )
        except httpx.HTTPError as exc:
            msg = f"Network error updating GitHub Gist registrations ({type(exc).__name__})."
            raise ManifestStorageError(msg) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist PATCH failed with HTTP {response.status_code}."
            raise ManifestStorageError(msg)


def build_manifest_repository(
    settings: AppSettings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> BaseManifestRepository:
    """Construct the active repository from typed settings (Gist, SQL, or MongoDB + Redis)."""
    primary: BaseManifestRepository
    master_key = settings.master_encryption_key.get_secret_value()

    if settings.storage_backend == StorageBackend.SQL:
        from app.repositories.sql_store import SqlManifestRepository

        primary = SqlManifestRepository(
            database_url=settings.database_url.get_secret_value(),
            environment=settings.app_env,
            master_encryption_key=master_key,
            flush_interval_seconds=settings.gist_flush_interval_seconds,
        )
    elif settings.storage_backend == StorageBackend.MONGODB:
        from app.repositories.mongo_store import MongoManifestRepository

        primary = MongoManifestRepository(
            mongodb_uri=settings.mongodb_uri.get_secret_value(),
            database_name=settings.mongodb_database,
            environment=settings.app_env,
            master_encryption_key=master_key,
            flush_interval_seconds=settings.gist_flush_interval_seconds,
        )
    else:
        gist_id = settings.active_gist_id
        if not gist_id:
            msg = "Active GitHub Gist ID is not configured for the selected environment."
            raise ManifestStorageError(msg)

        primary = GitHubGistRepository(
            gist_id=gist_id,
            github_token=settings.github_token.get_secret_value(),
            master_encryption_key=master_key,
            api_base_url=settings.github_api_base_url,
            transport=transport,
            flush_interval_seconds=settings.gist_flush_interval_seconds,
        )

    redis_url = settings.redis_url.get_secret_value().strip()
    if redis_url:
        from app.repositories.redis_buffer import RedisBufferedRepository

        return RedisBufferedRepository(
            primary=primary,
            redis_url=redis_url,
            environment=settings.app_env,
            master_encryption_key=master_key,
            flush_interval_seconds=settings.gist_flush_interval_seconds,
        )

    return primary
