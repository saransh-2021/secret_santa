"""Private SQLAlchemy ORM models; never exported outside the postgres plugin."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    CHAR,
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from backend.constants import (
    DRAW_ID_MAX_LENGTH,
    DRAWS_TABLE,
    EMAIL_KIND_VALUES,
    EMAIL_STATE_VALUES,
    EMAILS_TABLE,
    ORGANIZER_ROLE_MAX_LENGTH,
    ORGANIZER_ROLE_VALUES,
    ORGANIZER_USER_ID_MAX_LENGTH,
    ORGANIZER_USERNAME_MAX_LENGTH,
    ORGANIZER_USERS_TABLE,
    PARTICIPANT_STATUS_VALUES,
    PARTICIPANTS_TABLE,
    RECOVERY_QUEUE_TABLE,
    RECOVERY_WORKER_TABLE,
    RELATIONAL_REGISTRATIONS_TABLE,
    SETTINGS_TABLE,
    SHA256_HEX_LENGTH,
    THANK_YOU_TABLE,
    ThankYouImageMediaType,
)


class Base(DeclarativeBase):
    """Declarative base for legacy and target relational tables."""


class EnvironmentRecord(Base):
    """One typed runtime setting stored as a key/value row."""

    __tablename__ = SETTINGS_TABLE

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[object] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DrawRecord(Base):
    """One draw with grouped metadata, proof results and integrity seals."""

    __tablename__ = DRAWS_TABLE

    draw_id: Mapped[str] = mapped_column(String(DRAW_ID_MAX_LENGTH), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    manifest_hash: Mapped[str] = mapped_column(CHAR(SHA256_HEX_LENGTH))
    initial_manifest_hash: Mapped[str | None] = mapped_column(CHAR(SHA256_HEX_LENGTH))
    details: Mapped[dict[str, object]] = mapped_column(JSON)
    proof: Mapped[dict[str, object]] = mapped_column(JSON)


class ParticipantRecord(Base):
    """One giver, pairing lock, reveal state and dispatch state in a draw."""

    __tablename__ = PARTICIPANTS_TABLE
    __table_args__ = (
        UniqueConstraint("draw_id", "email", name="uq_participants_draw_email"),
        CheckConstraint("reveal_count >= 0", name="ck_participants_reveal_count_nonnegative"),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{value}'" for value in PARTICIPANT_STATUS_VALUES) + ")",
            name="ck_participants_status",
        ),
    )

    draw_id: Mapped[str] = mapped_column(
        String(DRAW_ID_MAX_LENGTH), ForeignKey(f"{DRAWS_TABLE}.draw_id"), primary_key=True
    )
    giver_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text)
    pairing_for_giver: Mapped[bytes] = mapped_column(LargeBinary)
    pairing_for_organizer: Mapped[bytes] = mapped_column(LargeBinary)
    sealed_pin: Mapped[bytes | None] = mapped_column(LargeBinary)
    commitment_salt: Mapped[bytes] = mapped_column(LargeBinary)
    commitment_hash: Mapped[str] = mapped_column(CHAR(SHA256_HEX_LENGTH))
    status: Mapped[str] = mapped_column(String)
    reveal_count: Mapped[int] = mapped_column(Integer, default=0)
    first_revealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_revealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    previously_disclosed: Mapped[bool] = mapped_column(Boolean, default=False)
    dispatch_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatch_arrival_label: Mapped[str | None] = mapped_column(Text)
    dispatched: Mapped[bool | None] = mapped_column(Boolean)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    receipt_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    receipt_arrival_label: Mapped[str | None] = mapped_column(Text)
    received: Mapped[bool | None] = mapped_column(Boolean)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ThankYouRecord(Base):
    """One immutable encrypted note and up to two images for a recipient."""

    __tablename__ = THANK_YOU_TABLE
    __table_args__ = (
        ForeignKeyConstraint(
            ["draw_id", "recipient_giver_id"],
            [f"{PARTICIPANTS_TABLE}.draw_id", f"{PARTICIPANTS_TABLE}.giver_id"],
            name="fk_thank_you_recipient",
        ),
        CheckConstraint(
            f"image_1_content_type IS NULL OR image_1_content_type = "
            f"'{ThankYouImageMediaType.JPEG.value}'",
            name="ck_thank_you_image_1_type",
        ),
        CheckConstraint(
            f"image_2_content_type IS NULL OR image_2_content_type = "
            f"'{ThankYouImageMediaType.JPEG.value}'",
            name="ck_thank_you_image_2_type",
        ),
    )

    draw_id: Mapped[str] = mapped_column(
        String(DRAW_ID_MAX_LENGTH), ForeignKey(f"{DRAWS_TABLE}.draw_id"), primary_key=True
    )
    recipient_giver_id: Mapped[str] = mapped_column(Text, primary_key=True)
    message_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    image_1_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    image_1_content_type: Mapped[str | None] = mapped_column(String)
    image_2_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    image_2_content_type: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RelationalRegistrationRecord(Base):
    """One pre-draw signup with encrypted contact details."""

    __tablename__ = RELATIONAL_REGISTRATIONS_TABLE
    __table_args__ = (UniqueConstraint("email", name="uq_registrations_email"),)

    giver_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text)
    sealed_contact: Mapped[bytes] = mapped_column(LargeBinary)
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EmailRecord(Base):
    """One participant email request or campaign outcome."""

    __tablename__ = EMAILS_TABLE
    __table_args__ = (
        ForeignKeyConstraint(
            ["draw_id", "giver_id"],
            [f"{PARTICIPANTS_TABLE}.draw_id", f"{PARTICIPANTS_TABLE}.giver_id"],
            name="fk_emails_participant",
        ),
        CheckConstraint(
            "kind IN (" + ", ".join(f"'{value}'" for value in EMAIL_KIND_VALUES) + ")",
            name="ck_emails_kind",
        ),
        CheckConstraint(
            "state IN (" + ", ".join(f"'{value}'" for value in EMAIL_STATE_VALUES) + ")",
            name="ck_emails_state",
        ),
        Index("ix_emails_draw_state_ready_at", "draw_id", "state", "ready_at"),
        Index("ix_emails_claim", "claim"),
        Index("ix_emails_draw_kind_token_digest", "draw_id", "kind", "token_digest"),
    )

    draw_id: Mapped[str] = mapped_column(
        String(DRAW_ID_MAX_LENGTH), ForeignKey(f"{DRAWS_TABLE}.draw_id"), primary_key=True
    )
    giver_id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    state: Mapped[str] = mapped_column(String)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim: Mapped[str | None] = mapped_column(Text)
    token_digest: Mapped[str | None] = mapped_column(CHAR(SHA256_HEX_LENGTH))
    token_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    arrival_date_label: Mapped[str | None] = mapped_column(Text)
    include_revealed: Mapped[bool] = mapped_column(Boolean, default=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OrganizerUserRecord(Base):
    """One organizer identity and its sealed authentication credentials."""

    __tablename__ = ORGANIZER_USERS_TABLE
    __table_args__ = (
        UniqueConstraint("username", name="uq_organizer_users_username"),
        CheckConstraint(
            "role IN (" + ", ".join(f"'{value}'" for value in ORGANIZER_ROLE_VALUES) + ")",
            name="ck_organizer_users_role",
        ),
        CheckConstraint(
            "credential_revision >= 1",
            name="ck_organizer_users_credential_revision_positive",
        ),
        CheckConstraint(
            "last_totp_counter IS NULL OR last_totp_counter >= 0",
            name="ck_organizer_users_totp_counter_nonnegative",
        ),
        CheckConstraint(
            "(role = 'revealer' AND sealed_mfa_secret is null AND last_totp_counter is null) "
            "OR (role != 'revealer' AND sealed_mfa_secret is not null)",
            name="ck_organizer_users_role_mfa",
        ),
    )

    user_id: Mapped[str] = mapped_column(String(ORGANIZER_USER_ID_MAX_LENGTH), primary_key=True)
    username: Mapped[str] = mapped_column(String(ORGANIZER_USERNAME_MAX_LENGTH))
    role: Mapped[str] = mapped_column(String(ORGANIZER_ROLE_MAX_LENGTH))
    pin_verifier: Mapped[bytes] = mapped_column(LargeBinary)
    sealed_mfa_secret: Mapped[bytes | None] = mapped_column(LargeBinary)
    last_totp_counter: Mapped[int | None] = mapped_column(BigInteger)
    enabled: Mapped[bool] = mapped_column(Boolean)
    credential_revision: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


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
