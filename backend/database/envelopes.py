"""AES-256-GCM envelopes for everything a plugin or buffer stores; never stores plaintext."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from backend.constants import PBKDF2_ITERATIONS
from backend.database.exceptions import ManifestImmutabilityError
from backend.models.domain import DrawManifest, ParticipantInput
from backend.security.crypto import (
    CryptoDecryptionError,
    decrypt_manifest_envelope,
    decrypt_registrations_state_envelope,
    encrypt_manifest_envelope,
    encrypt_registrations_envelope,
)


class EnvelopeCodec:
    """Seal and open stored draws and signups off the event loop."""

    def __init__(self, master_key: str, *, iterations: int = PBKDF2_ITERATIONS) -> None:
        """Keep the master key and key-derivation rounds; refuse an empty key."""
        if not master_key:
            raise ValueError("MASTER_ENCRYPTION_KEY must not be empty for envelope encryption.")
        self._master_key = master_key
        self._iterations = iterations

    async def seal_manifest(self, manifest: DrawManifest) -> str:
        """Encrypt a draw."""
        return await asyncio.to_thread(
            encrypt_manifest_envelope, manifest, self._master_key, iterations=self._iterations
        )

    async def open_manifest(self, envelope: str) -> DrawManifest:
        """Decrypt a draw; tampering or a wrong key raises ManifestImmutabilityError."""
        try:
            return await asyncio.to_thread(
                decrypt_manifest_envelope, envelope, self._master_key, iterations=self._iterations
            )
        except CryptoDecryptionError as exc:
            raise ManifestImmutabilityError("Stored draw failed authenticated decryption.") from exc

    async def seal_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> str:
        """Encrypt signups together with the open flag."""
        return await asyncio.to_thread(
            encrypt_registrations_envelope,
            participants,
            self._master_key,
            registration_open=registration_open,
            iterations=self._iterations,
        )

    async def open_registrations(self, envelope: str) -> tuple[list[ParticipantInput], bool]:
        """Decrypt signups and the open flag."""
        try:
            return await asyncio.to_thread(
                decrypt_registrations_state_envelope,
                envelope,
                self._master_key,
                iterations=self._iterations,
            )
        except CryptoDecryptionError as exc:
            msg = "Stored registrations failed authenticated decryption."
            raise ManifestImmutabilityError(msg) from exc
