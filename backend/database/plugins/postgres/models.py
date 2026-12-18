"""Private SQLAlchemy ORM models; never exported outside the postgres plugin."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from backend.constants import (
    DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS,
    DEFAULT_EMAIL_WORKER_POLL_SECONDS,
    DRAW_ID_MAX_LENGTH,
    DRAWS_TABLE,
    EMAIL_KIND_VALUES,
    EMAIL_STATE_VALUES,
    EMAILS_TABLE,
    ENVIRONMENT_KEY_LENGTH,
    ENVIRONMENTS_TABLE,
    MANIFESTS_TABLE,
    MAX_EMAIL_WORKER_POLL_SECONDS,
    MAX_PIN_RECOVERY_MINUTES,
    MAX_RECOVERY_EMAIL_COOLDOWN_SECONDS,
    MAX_RECOVERY_REQUESTS_PER_CLIENT,
    MIN_EMAIL_WORKER_POLL_SECONDS,
    PARTICIPANT_STATUS_VALUES,
    PARTICIPANTS_TABLE,
    RECOVERY_QUEUE_TABLE,
    RECOVERY_WORKER_TABLE,
    REGISTRATIONS_TABLE,
    RELATIONAL_REGISTRATIONS_TABLE,
    SHA256_HEX_LENGTH,
    TIMESTAMP_MAX_LENGTH,
    AppEnv,
    EmailWorkerPlugin,
)


class Base(DeclarativeBase):
    """Declarative base for legacy and target relational tables."""


class EnvironmentRecord(Base):
    """Runtime settings, active draw and worker state for one environment."""

    __tablename__ = ENVIRONMENTS_TABLE
    __table_args__ = (
        CheckConstraint(
            "environment IN (" + ", ".join(f"'{value.value}'" for value in AppEnv) + ")",
            name="ck_environments_environment",
        ),
        CheckConstraint("event_budget > 0", name="ck_environments_event_budget_positive"),
        CheckConstraint(
            "dispatch_email_max_age_seconds > 0",
            name="ck_environments_dispatch_email_max_age_positive",
        ),
        CheckConstraint(
            f"pin_recovery_minutes > 0 AND pin_recovery_minutes <= {MAX_PIN_RECOVERY_MINUTES}",
            name="ck_environments_pin_recovery_minutes_range",
        ),
        CheckConstraint(
            "recovery_email_cooldown_seconds > 0 "
            f"AND recovery_email_cooldown_seconds <= {MAX_RECOVERY_EMAIL_COOLDOWN_SECONDS}",
            name="ck_environments_recovery_email_cooldown_range",
        ),
        CheckConstraint(
            f"recovery_ip_max_requests > 0 "
            f"AND recovery_ip_max_requests <= {MAX_RECOVERY_REQUESTS_PER_CLIENT}",
            name="ck_environments_recovery_ip_requests_range",
        ),
        CheckConstraint(
            f"email_worker_poll_seconds >= {MIN_EMAIL_WORKER_POLL_SECONDS} "
            f"AND email_worker_poll_seconds <= {MAX_EMAIL_WORKER_POLL_SECONDS}",
            name="ck_environments_email_worker_poll_range",
        ),
        CheckConstraint(
            "email_worker_plugin IS NULL OR email_worker_plugin IN ("
            + ", ".join(f"'{plugin.value}'" for plugin in EmailWorkerPlugin)
            + ")",
            name="ck_environments_email_worker_plugin",
        ),
        CheckConstraint(
            "dispatch_date IS NULL OR reveal_date IS NULL OR dispatch_date <= reveal_date",
            name="ck_environments_event_date_order",
        ),
    )

    environment: Mapped[str] = mapped_column(String(ENVIRONMENT_KEY_LENGTH), primary_key=True)
    active_draw_id: Mapped[str | None] = mapped_column(
        ForeignKey(f"{DRAWS_TABLE}.draw_id", use_alter=True, name="fk_environments_active_draw"),
    )
    registration_open: Mapped[bool] = mapped_column(Boolean)
    reveal_day_pairings_enabled: Mapped[bool] = mapped_column(Boolean)
    pairing_swaps_enabled: Mapped[bool] = mapped_column(Boolean)
    email_worker_poll_seconds: Mapped[int] = mapped_column(
        Integer, default=DEFAULT_EMAIL_WORKER_POLL_SECONDS
    )
    email_worker_plugin: Mapped[str | None] = mapped_column(String)
    event_name: Mapped[str] = mapped_column(Text)
    event_budget: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    event_currency: Mapped[str] = mapped_column(CHAR(3))
    dispatch_date: Mapped[date | None] = mapped_column(Date)
    reveal_date: Mapped[date | None] = mapped_column(Date)
    dispatch_email_max_age_seconds: Mapped[int] = mapped_column(
        Integer, default=DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS
    )
    pin_recovery_minutes: Mapped[int] = mapped_column(Integer)
    recovery_email_cooldown_seconds: Mapped[int] = mapped_column(Integer)
    recovery_ip_max_requests: Mapped[int] = mapped_column(Integer)
    email_worker_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DrawRecord(Base):
    """One Secret Santa draw with a proof summary and integrity seal."""

    __tablename__ = DRAWS_TABLE
    __table_args__ = (
        CheckConstraint("schema_version > 0", name="ck_draws_schema_version_positive"),
        CheckConstraint(
            "proof_participant_count >= 0", name="ck_draws_participant_count_nonnegative"
        ),
        CheckConstraint("proof_cycle_length >= 0", name="ck_draws_cycle_length_nonnegative"),
    )

    draw_id: Mapped[str] = mapped_column(String(DRAW_ID_MAX_LENGTH), primary_key=True)
    environment: Mapped[str] = mapped_column(
        String(ENVIRONMENT_KEY_LENGTH), ForeignKey(f"{ENVIRONMENTS_TABLE}.environment")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    schema_version: Mapped[int] = mapped_column(Integer)
    event_title: Mapped[str] = mapped_column(Text)
    budget_label: Mapped[str] = mapped_column(Text)
    dispatch_date_label: Mapped[str] = mapped_column(Text)
    reveal_date_label: Mapped[str] = mapped_column(Text)
    manifest_hash: Mapped[str] = mapped_column(CHAR(SHA256_HEX_LENGTH))
    initial_manifest_hash: Mapped[str | None] = mapped_column(CHAR(SHA256_HEX_LENGTH))
    proof_participant_count: Mapped[int] = mapped_column(Integer)
    proof_cycle_length: Mapped[int] = mapped_column(Integer)
    proof_bijection: Mapped[bool] = mapped_column(Boolean)
    proof_no_self_match: Mapped[bool] = mapped_column(Boolean)
    proof_no_mutual_swap: Mapped[bool] = mapped_column(Boolean)
    proof_single_cycle: Mapped[bool] = mapped_column(Boolean)
    proof_pin_locks_open: Mapped[bool] = mapped_column(Boolean)
    proof_master_locks_open: Mapped[bool] = mapped_column(Boolean)
    proof_commitments_match: Mapped[bool] = mapped_column(Boolean)
    proof_verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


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


class RelationalRegistrationRecord(Base):
    """One pre-draw signup with encrypted contact details."""

    __tablename__ = RELATIONAL_REGISTRATIONS_TABLE
    __table_args__ = (
        UniqueConstraint("environment", "email", name="uq_registrations_environment_email"),
    )

    environment: Mapped[str] = mapped_column(
        String(ENVIRONMENT_KEY_LENGTH),
        ForeignKey(f"{ENVIRONMENTS_TABLE}.environment"),
        primary_key=True,
    )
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
