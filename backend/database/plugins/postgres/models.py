"""Private SQLAlchemy ORM models; never exported outside the postgres plugin."""

from __future__ import annotations

from sqlalchemy import BigInteger, Index, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from backend.constants import (
    DRAW_ID_MAX_LENGTH,
    ENVIRONMENT_KEY_LENGTH,
    MANIFESTS_TABLE,
    RECOVERY_QUEUE_TABLE,
    RECOVERY_WORKER_TABLE,
    REGISTRATIONS_TABLE,
    SHA256_HEX_LENGTH,
    TIMESTAMP_MAX_LENGTH,
)


class Base(DeclarativeBase):
    """Declarative base for the plugin's tables."""


class ManifestRecord(Base):
    """One encrypted active draw per environment."""

    __tablename__ = MANIFESTS_TABLE

    environment: Mapped[str] = mapped_column(String(ENVIRONMENT_KEY_LENGTH), primary_key=True)
    draw_id: Mapped[str] = mapped_column(String(DRAW_ID_MAX_LENGTH))
    manifest_hash: Mapped[str] = mapped_column(String(SHA256_HEX_LENGTH))
    encrypted_envelope: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(String(TIMESTAMP_MAX_LENGTH))


class RegistrationRecord(Base):
    """Encrypted signups and the open flag (inside the envelope) per environment."""

    __tablename__ = REGISTRATIONS_TABLE

    environment: Mapped[str] = mapped_column(String(ENVIRONMENT_KEY_LENGTH), primary_key=True)
    encrypted_envelope: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(String(TIMESTAMP_MAX_LENGTH))


class RecoveryRequestRecord(Base):
    """A queued participant email request; stores no mailbox, PIN or link."""

    __tablename__ = RECOVERY_QUEUE_TABLE
    __table_args__ = (
        Index(f"ix_{RECOVERY_QUEUE_TABLE}_scope_state_ready_at", "scope", "state", "ready_at"),
        Index(f"ix_{RECOVERY_QUEUE_TABLE}_claim", "claim"),
        Index(f"ix_{RECOVERY_QUEUE_TABLE}_scope_kind_pin_digest", "scope", "kind", "pin_digest"),
    )

    scope: Mapped[str] = mapped_column(String(SHA256_HEX_LENGTH), primary_key=True)
    giver_id: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    state: Mapped[str] = mapped_column(String)
    ready_at: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[int] = mapped_column(BigInteger)
    claim: Mapped[str | None] = mapped_column(String)
    pin_digest: Mapped[str | None] = mapped_column(String(SHA256_HEX_LENGTH))
    pin_until: Mapped[int | None] = mapped_column(BigInteger)


class RecoveryWorkerRecord(Base):
    """Last poll time of the organizer's email worker for one draw scope."""

    __tablename__ = RECOVERY_WORKER_TABLE

    scope: Mapped[str] = mapped_column(String(SHA256_HEX_LENGTH), primary_key=True)
    checked_at: Mapped[int] = mapped_column(BigInteger)
