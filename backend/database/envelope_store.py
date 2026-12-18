"""Shared rules for committed stores that keep one sealed draw and signup row per environment."""

from __future__ import annotations

import abc
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from backend.constants import AppEnv
from backend.database.envelopes import EnvelopeCodec
from backend.database.exceptions import ManifestOverwriteError
from backend.database.interface import CommittedManifestStore, LegacyCommittedManifestStore
from backend.models.domain import DrawManifest, ParticipantInput


@dataclass(frozen=True)
class ManifestValues:
    """One stored draw row; the envelope is the only place pairings live."""

    environment: str
    draw_id: str
    manifest_hash: str
    encrypted_envelope: str
    updated_at: str


@dataclass(frozen=True)
class RegistrationValues:
    """One stored signups row; the open flag lives inside the envelope."""

    environment: str
    encrypted_envelope: str
    updated_at: str


class EnvelopeManifestStore(CommittedManifestStore, LegacyCommittedManifestStore):
    """Seals everything it stores and makes conditional writes where the buffer asks.

    Plugins only implement the storage hooks; each hook translates its own driver errors.
    """

    def __init__(self, environment: AppEnv, codec: EnvelopeCodec) -> None:
        """Bind the store to one environment and the codec that seals its rows."""
        self._environment = environment.value
        self._codec = codec
        self._last_read_envelope: str | None = None

    @abc.abstractmethod
    async def _read_manifest_envelope(self) -> str | None:
        """Return the stored draw envelope, or None."""

    @abc.abstractmethod
    async def _insert_manifest(self, values: ManifestValues) -> None:
        """Insert the first draw; raise ManifestOverwriteError if one exists."""

    @abc.abstractmethod
    async def _upsert_manifest(self, values: ManifestValues) -> None:
        """Insert or replace the draw."""

    @abc.abstractmethod
    async def _compare_and_set_manifest(
        self,
        values: ManifestValues,
        *,
        expected_draw_id: str,
        expected_manifest_hash: str,
        expected_envelope: str | None,
    ) -> bool:
        """Write only if the stored draw still matches; return False on a lost race."""

    @abc.abstractmethod
    async def _read_registrations_envelope(self) -> str | None:
        """Return the stored signups envelope, or None."""

    @abc.abstractmethod
    async def _upsert_registrations(self, values: RegistrationValues) -> None:
        """Insert or replace the signups."""

    async def read_committed_manifest(self) -> DrawManifest | None:
        """Read and decrypt the stored draw, remembering the envelope for later checks."""
        envelope = await self._read_manifest_envelope()
        self._last_read_envelope = envelope
        return await self._codec.open_manifest(envelope) if envelope else None

    async def write_committed_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        """Seal the draw, then insert, replace or conditionally update the stored row."""
        values = ManifestValues(
            environment=self._environment,
            draw_id=manifest.draw_id,
            manifest_hash=manifest.manifest_hash,
            encrypted_envelope=await self._codec.seal_manifest(manifest),
            updated_at=_now_iso(),
        )
        if expected_draw_id is not None and expected_manifest_hash is not None:
            # A new hash means new pairings: require the exact row that was read.
            hash_changes = expected_manifest_hash != manifest.manifest_hash
            written = await self._compare_and_set_manifest(
                values,
                expected_draw_id=expected_draw_id,
                expected_manifest_hash=expected_manifest_hash,
                expected_envelope=self._last_read_envelope if hash_changes else None,
            )
            if not written:
                raise ManifestOverwriteError(
                    "Active DrawManifest changed concurrently; refusing stale write."
                )
        elif not allow_overwrite:
            await self._insert_manifest(values)
        else:
            await self._upsert_manifest(values)
        self._last_read_envelope = values.encrypted_envelope

    async def read_committed_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Read and decrypt signups; return no flag when nothing is stored."""
        envelope = await self._read_registrations_envelope()
        if not envelope:
            return [], None
        return await self._codec.open_registrations(envelope)

    async def write_committed_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Seal the signups with the open flag and replace the stored row."""
        envelope = await self._codec.seal_registrations(
            participants, registration_open=registration_open
        )
        await self._upsert_registrations(
            RegistrationValues(
                environment=self._environment, encrypted_envelope=envelope, updated_at=_now_iso()
            )
        )


def _now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string."""
    return datetime.now(UTC).isoformat()
