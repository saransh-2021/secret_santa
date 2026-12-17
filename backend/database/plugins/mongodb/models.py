"""Private Beanie documents; never exported outside the mongodb plugin."""

from __future__ import annotations

from typing import ClassVar

from beanie import Document
from pymongo import ASCENDING, IndexModel

from backend.constants import (
    MANIFESTS_TABLE,
    RECOVERY_QUEUE_TABLE,
    RECOVERY_WORKER_TABLE,
    REGISTRATIONS_TABLE,
)


class ManifestDocument(Document):
    """One encrypted active draw per environment (`_id` is the environment)."""

    id: str  # type: ignore[assignment]
    draw_id: str
    manifest_hash: str
    encrypted_envelope: str
    updated_at: str

    class Settings:
        """Beanie collection settings."""

        name = MANIFESTS_TABLE


class RegistrationDocument(Document):
    """Encrypted signups and the open flag (inside the envelope) per environment."""

    id: str  # type: ignore[assignment]
    encrypted_envelope: str
    updated_at: str

    class Settings:
        """Beanie collection settings."""

        name = REGISTRATIONS_TABLE


class RecoveryRequestDocument(Document):
    """A queued participant email request; stores no mailbox, PIN or link."""

    id: str  # type: ignore[assignment]
    scope: str
    giver_id: str
    kind: str
    state: str
    ready_at: int
    expires_at: int
    claim: str | None = None
    pin_digest: str | None = None
    pin_until: int | None = None

    class Settings:
        """Beanie collection settings and indexes."""

        name = RECOVERY_QUEUE_TABLE
        indexes: ClassVar[list[IndexModel]] = [
            IndexModel([("scope", ASCENDING), ("state", ASCENDING), ("ready_at", ASCENDING)]),
            IndexModel([("claim", ASCENDING)]),
            IndexModel([("scope", ASCENDING), ("kind", ASCENDING), ("pin_digest", ASCENDING)]),
        ]


class RecoveryWorkerDocument(Document):
    """Last poll time of the organizer's email worker (`_id` is the draw scope)."""

    id: str  # type: ignore[assignment]
    checked_at: int

    class Settings:
        """Beanie collection settings."""

        name = RECOVERY_WORKER_TABLE


DOCUMENT_MODELS: list[type[Document]] = [
    ManifestDocument,
    RegistrationDocument,
    RecoveryRequestDocument,
    RecoveryWorkerDocument,
]


def request_id(scope: str, giver_id: str, kind: str) -> str:
    """Stable `_id` for one (scope, giver, kind) request."""
    return f"{scope}:{giver_id}:{kind}"
