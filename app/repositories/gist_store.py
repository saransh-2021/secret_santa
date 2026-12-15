"""Async GitHub Gist repository storing AES-256-GCM encrypted manifest envelopes."""

from __future__ import annotations

import asyncio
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
)
from app.models.domain import DrawManifest, ParticipantInput
from app.repositories.base import BaseManifestRepository
from app.repositories.exceptions import (
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
    RegistrationClosedError,
    is_retryable_http_status,
)
from app.repositories.factory import build_manifest_repository
from app.repositories.mutations import validate_update_preserves_immutability
from app.security.crypto import (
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
            raise ManifestStorageError(msg, retryable=_is_retryable_httpx_error(exc)) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist GET failed with HTTP {response.status_code}."
            raise ManifestStorageError(
                msg,
                retryable=is_retryable_http_status(response.status_code),
            )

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
            raise ManifestStorageError(msg, retryable=_is_retryable_httpx_error(exc)) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist PATCH failed with HTTP {response.status_code}."
            raise ManifestStorageError(
                msg,
                retryable=is_retryable_http_status(response.status_code),
            )

    async def _read_raw_registrations(self) -> list[ParticipantInput]:
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
            ) as client:
                response = await client.get(self._gist_url(), headers=self._headers())
        except httpx.HTTPError as exc:
            msg = f"Network error reading GitHub Gist registrations ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_httpx_error(exc)) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist GET failed with HTTP {response.status_code}."
            raise ManifestStorageError(
                msg,
                retryable=is_retryable_http_status(response.status_code),
            )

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
            raise ManifestStorageError(msg, retryable=_is_retryable_httpx_error(exc)) from exc

        if response.status_code != HTTPStatus.OK:
            msg = f"GitHub Gist PATCH failed with HTTP {response.status_code}."
            raise ManifestStorageError(
                msg,
                retryable=is_retryable_http_status(response.status_code),
            )
