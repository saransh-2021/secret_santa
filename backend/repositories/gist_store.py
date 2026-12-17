"""Async GitHub Gist repository storing AES-256-GCM encrypted manifest envelopes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from http import HTTPStatus

import httpx

from backend.constants import (
    GIST_MANIFEST_FILENAME,
    GIST_REGISTRATIONS_FILENAME,
    GITHUB_API_ACCEPT_HEADER,
    GITHUB_API_BASE_URL,
    GITHUB_API_VERSION,
    HTTP_CONNECT_TIMEOUT,
    HTTP_POOL_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    PBKDF2_ITERATIONS,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    STORAGE_MAX_RETRIES,
    STORAGE_RETRY_BASE_DELAY_SECONDS,
)
from backend.database.mutations import validate_update_preserves_immutability
from backend.models.domain import DrawManifest, ParticipantInput
from backend.repositories.base import BaseManifestRepository
from backend.repositories.exceptions import (
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
    RegistrationClosedError,
    is_retryable_http_status,
)
from backend.repositories.factory import build_manifest_repository
from backend.security.crypto import (
    CryptoDecryptionError,
    decrypt_manifest_envelope,
    decrypt_registrations_state_envelope,
    encrypt_manifest_envelope,
    encrypt_registrations_envelope,
)

__all__ = [
    "BaseManifestRepository",
    "GitHubGistRepository",
    "ManifestImmutabilityError",
    "ManifestNotFoundError",
    "ManifestOverwriteError",
    "ManifestStorageError",
    "RegistrationClosedError",
    "build_manifest_repository",
    "validate_update_preserves_immutability",
]


def _is_retryable_httpx_error(exc: httpx.HTTPError) -> bool:
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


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
        max_retries: int = STORAGE_MAX_RETRIES,
        retry_base_delay: float = STORAGE_RETRY_BASE_DELAY_SECONDS,
        flush_interval_seconds: float = STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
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
        self._client: httpx.AsyncClient | None = None
        self._last_read_envelope: str | None = None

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

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
            )
        return self._client

    async def _get_gist_file_content(self, filename: str, *, context_label: str) -> str | None:
        client = self._get_client()
        try:
            response = await client.get(self._gist_url(), headers=self._headers())
        except httpx.HTTPError as exc:
            msg = f"Network error reading {context_label} ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_httpx_error(exc)) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist GET failed with HTTP {response.status_code}."
            raise ManifestStorageError(
                msg,
                retryable=is_retryable_http_status(response.status_code),
            )

        try:
            payload = response.json()
        except ValueError as exc:
            msg = "GitHub Gist GET returned invalid JSON."
            raise ManifestStorageError(msg, retryable=False) from exc

        if not isinstance(payload, dict):
            return None
        files = payload.get("files") or {}
        if not isinstance(files, dict):
            return None
        file_obj = files.get(filename)
        if not isinstance(file_obj, dict):
            return None
        raw_content = str(file_obj.get("content") or "").strip()
        return raw_content or None

    async def _patch_gist_file_content(
        self,
        filename: str,
        content: str,
        *,
        context_label: str,
    ) -> None:
        client = self._get_client()
        body = {"files": {filename: {"content": content}}}
        try:
            response = await client.patch(
                self._gist_url(),
                headers=self._headers(),
                json=body,
            )
        except httpx.HTTPError as exc:
            msg = f"Network error updating {context_label} ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_httpx_error(exc)) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist PATCH failed with HTTP {response.status_code}."
            raise ManifestStorageError(
                msg,
                retryable=is_retryable_http_status(response.status_code),
            )

    async def _read_raw_manifest(self) -> DrawManifest | None:
        raw_content = await self._get_gist_file_content(
            self._filename,
            context_label="GitHub Gist",
        )
        self._last_read_envelope = raw_content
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

    async def _write_raw_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        encrypted_envelope = await asyncio.to_thread(
            encrypt_manifest_envelope,
            manifest,
            self._master_encryption_key,
            iterations=self._pbkdf2_iterations,
        )
        if expected_manifest_hash is not None and expected_manifest_hash != manifest.manifest_hash:
            latest = await self._get_gist_file_content(self._filename, context_label="GitHub Gist")
            if not latest or latest != self._last_read_envelope:
                raise ManifestOverwriteError("The draw changed. Preview again.")
        await self._patch_gist_file_content(
            self._filename,
            encrypted_envelope,
            context_label="GitHub Gist",
        )

    async def _read_raw_registrations(self) -> list[ParticipantInput]:
        raw_content = await self._get_gist_file_content(
            GIST_REGISTRATIONS_FILENAME,
            context_label="GitHub Gist registrations",
        )
        if not raw_content or raw_content in {"{}", "[]"}:
            await self._sync_default_registration_open_unlocked()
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
        await self._patch_gist_file_content(
            GIST_REGISTRATIONS_FILENAME,
            encrypted_envelope,
            context_label="GitHub Gist registrations",
        )

    async def close(self) -> None:
        """Close persistent pooled HTTP client if initialized."""
        client = self._client
        if client is not None:
            try:
                await client.aclose()
            finally:
                self._client = None
