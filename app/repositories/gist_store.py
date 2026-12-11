"""Async GitHub Gist and local JSON repositories enforcing 100% pairing immutability."""

from __future__ import annotations

import abc
import asyncio
import hmac
import json
from collections.abc import Callable, Sequence
from pathlib import Path

import httpx

from app.constants import (
    GIST_MANIFEST_FILENAME,
    GIST_MAX_RETRIES,
    GIST_RETRY_BASE_DELAY_SECONDS,
    GITHUB_API_ACCEPT_HEADER,
    GITHUB_API_BASE_URL,
    GITHUB_API_VERSION,
    HTTP_CONNECT_TIMEOUT,
    HTTP_POOL_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    ParticipantStatus,
)
from app.models.domain import DrawManifest, EncryptedEntry
from app.settings import AppSettings


class ManifestStorageError(RuntimeError):
    """Raised when reading or writing the underlying manifest store fails."""


class ManifestNotFoundError(ManifestStorageError):
    """Raised when no active DrawManifest exists in storage."""


class ManifestOverwriteError(ManifestStorageError):
    """Raised when attempting to overwrite an active DrawManifest without force flag."""


class ManifestImmutabilityError(ManifestStorageError):
    """Raised when any immutable pairing or cryptographic field is altered or invalid."""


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


class BaseManifestRepository(abc.ABC):
    """Abstract async repository coordinating concurrency locks and optimistic retries."""

    def __init__(
        self,
        *,
        max_retries: int = GIST_MAX_RETRIES,
        retry_base_delay: float = GIST_RETRY_BASE_DELAY_SECONDS,
    ) -> None:
        self._lock = asyncio.Lock()
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay

    @abc.abstractmethod
    async def _read_raw_manifest(self) -> DrawManifest | None:
        """Read and parse raw manifest without holding lock."""

    @abc.abstractmethod
    async def _write_raw_manifest(self, manifest: DrawManifest) -> None:
        """Write serialized manifest without holding lock."""

    async def fetch_manifest(self) -> DrawManifest | None:
        """Fetch active DrawManifest and verify its cryptographic integrity."""
        manifest = await self._read_raw_manifest()
        if manifest is None:
            return None
        if not manifest.verify_integrity():
            msg = "Stored DrawManifest failed cryptographic integrity check."
            raise ManifestImmutabilityError(msg)
        return manifest

    async def initialize_manifest(
        self,
        manifest: DrawManifest,
        *,
        force_reinitialize: bool = False,
    ) -> DrawManifest:
        """Persist a newly generated DrawManifest, refusing accidental overwrites."""
        if not manifest.verify_integrity():
            msg = "Cannot initialize DrawManifest: proof report or manifest hash invalid."
            raise ManifestImmutabilityError(msg)

        async with self._lock:
            existing = await self._read_raw_manifest()
            if existing is not None and not force_reinitialize:
                msg = (
                    f"Active DrawManifest '{existing.draw_id}' already exists. "
                    "Pass force_reinitialize=True to replace it intentionally."
                )
                raise ManifestOverwriteError(msg)
            await self._write_raw_manifest(manifest)
            return manifest

    async def _optimistic_update(
        self,
        mutator: Callable[[DrawManifest], DrawManifest],
    ) -> DrawManifest:
        """Execute serialized read-merge-write with bounded exponential backoff retries."""
        async with self._lock:
            last_error: Exception | None = None
            for attempt in range(self._max_retries):
                try:
                    current = await self.fetch_manifest()
                    if current is None:
                        msg = "No active DrawManifest found in repository."
                        raise ManifestNotFoundError(msg)
                    updated = mutator(current)
                    validate_update_preserves_immutability(current, updated)
                    await self._write_raw_manifest(updated)
                    return updated
                except (
                    ManifestImmutabilityError,
                    ManifestNotFoundError,
                    KeyError,
                ):
                    raise
                except ManifestStorageError as exc:
                    last_error = exc
                    if attempt + 1 < self._max_retries:
                        await asyncio.sleep(self._retry_base_delay * (2**attempt))
            msg = "Failed to update DrawManifest after bounded retries."
            raise ManifestStorageError(msg) from last_error

    async def record_reveal(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
        """Atomically record a participant reveal and return the updated entry."""
        captured_entry: list[EncryptedEntry] = []

        def _mutate(current: DrawManifest) -> DrawManifest:
            updated, entry = _apply_reveal_mutation(current, giver_id, revealed_at_iso)
            captured_entry.clear()
            captured_entry.append(entry)
            return updated

        await self._optimistic_update(_mutate)
        return captured_entry[0]

    async def mark_fallback_sent(
        self,
        giver_ids: Sequence[str],
        sent_at_iso: str,
    ) -> DrawManifest:
        """Atomically mark unrevealed participants as FALLBACK_SENT."""
        return await self._optimistic_update(
            lambda current: _apply_fallback_sent_mutation(current, giver_ids, sent_at_iso)
        )


class GitHubGistRepository(BaseManifestRepository):
    """Secret GitHub Gist repository using async httpx with explicit timeouts."""

    def __init__(
        self,
        *,
        gist_id: str,
        github_token: str,
        api_base_url: str = GITHUB_API_BASE_URL,
        filename: str = GIST_MANIFEST_FILENAME,
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = GIST_MAX_RETRIES,
        retry_base_delay: float = GIST_RETRY_BASE_DELAY_SECONDS,
    ) -> None:
        super().__init__(max_retries=max_retries, retry_base_delay=retry_base_delay)
        if not gist_id.strip():
            msg = "GitHub Gist ID must not be empty."
            raise ValueError(msg)
        self._gist_id = gist_id.strip()
        self._github_token = github_token.strip()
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

        if response.status_code != 200:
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
            return DrawManifest.model_validate_json(raw_content)
        except ValueError as exc:
            msg = "Stored Gist JSON does not match DrawManifest schema."
            raise ManifestImmutabilityError(msg) from exc

    async def _write_raw_manifest(self, manifest: DrawManifest) -> None:
        serialized = json.dumps(
            manifest.model_dump(mode="json"),
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        body = {"files": {self._filename: {"content": serialized}}}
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

        if response.status_code != 200:
            msg = f"GitHub Gist PATCH failed with HTTP {response.status_code}."
            raise ManifestStorageError(msg)


class LocalFileManifestRepository(BaseManifestRepository):
    """Non-blocking local JSON sandbox repository for offline TEST environments."""

    def __init__(
        self,
        *,
        file_path: Path,
        max_retries: int = GIST_MAX_RETRIES,
        retry_base_delay: float = GIST_RETRY_BASE_DELAY_SECONDS,
    ) -> None:
        super().__init__(max_retries=max_retries, retry_base_delay=retry_base_delay)
        self._file_path = file_path

    def _sync_read(self) -> str | None:
        if not self._file_path.exists():
            return None
        content = self._file_path.read_text(encoding="utf-8").strip()
        return content if content and content != "{}" else None

    def _sync_write(self, content: str) -> None:
        self._file_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._file_path.with_suffix(f"{self._file_path.suffix}.tmp")
        temp_path.write_text(content, encoding="utf-8")
        temp_path.replace(self._file_path)

    async def _read_raw_manifest(self) -> DrawManifest | None:
        raw = await asyncio.to_thread(self._sync_read)
        if raw is None:
            return None
        try:
            return DrawManifest.model_validate_json(raw)
        except ValueError as exc:
            msg = "Local manifest JSON failed schema validation."
            raise ManifestImmutabilityError(msg) from exc

    async def _write_raw_manifest(self, manifest: DrawManifest) -> None:
        serialized = json.dumps(
            manifest.model_dump(mode="json"),
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        await asyncio.to_thread(self._sync_write, serialized)


def build_manifest_repository(
    settings: AppSettings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> BaseManifestRepository:
    """Construct the active repository from typed settings (Local JSON in TEST or GitHub Gist)."""
    if settings.is_test and settings.local_gist_path is not None:
        return LocalFileManifestRepository(file_path=settings.local_gist_path)

    gist_id = settings.active_gist_id
    if not gist_id:
        msg = "Active GitHub Gist ID is not configured for the selected environment."
        raise ManifestStorageError(msg)

    return GitHubGistRepository(
        gist_id=gist_id,
        github_token=settings.github_token.get_secret_value(),
        api_base_url=settings.github_api_base_url,
        transport=transport,
    )
