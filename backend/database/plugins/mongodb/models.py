"""Private Beanie documents; never exported outside the mongodb plugin."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import ClassVar, Self

from beanie import Document
from bson.decimal128 import Decimal128
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)
from pymongo import ASCENDING, IndexModel

from backend.constants import (
    DEFAULT_EMAIL_WORKER_POLL_SECONDS,
    DRAWS_TABLE,
    EMAIL_KIND_VALUES,
    EMAIL_STATE_VALUES,
    EMAILS_TABLE,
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
    AppEnv,
    EmailWorkerPlugin,
)


def _choice(value: str, allowed: tuple[str, ...], field_name: str) -> str:
    """Reject values outside a centralized database domain."""
    if value not in allowed:
        raise ValueError(f"Invalid {field_name}.")
    return value


class ParticipantDocumentId(BaseModel):
    """MongoDB compound primary key for one participant in one draw."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    draw_id: str
    giver_id: str


class RegistrationDocumentId(BaseModel):
    """MongoDB compound primary key for one registration in one environment."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    environment: str
    giver_id: str


class EmailDocumentId(BaseModel):
    """MongoDB compound primary key for one participant campaign or recovery email."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    draw_id: str
    giver_id: str
    kind: str


class EnvironmentDocument(Document):
    """Runtime settings, active draw and worker state for one environment."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str  # type: ignore[assignment]
    active_draw_id: str | None = None
    registration_open: bool
    reveal_day_pairings_enabled: bool
    pairing_swaps_enabled: bool
    email_worker_poll_seconds: int = Field(
        default=DEFAULT_EMAIL_WORKER_POLL_SECONDS,
        ge=MIN_EMAIL_WORKER_POLL_SECONDS,
        le=MAX_EMAIL_WORKER_POLL_SECONDS,
    )
    email_worker_plugin: str | None = None
    event_name: str = Field(min_length=1)
    event_budget: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    event_currency: str = Field(min_length=3, max_length=3)
    dispatch_date: date | None = None
    reveal_date: date | None = None
    dispatch_email_max_age_seconds: int = Field(gt=0)
    pin_recovery_minutes: int = Field(gt=0, le=MAX_PIN_RECOVERY_MINUTES)
    recovery_email_cooldown_seconds: int = Field(gt=0, le=MAX_RECOVERY_EMAIL_COOLDOWN_SECONDS)
    recovery_ip_max_requests: int = Field(gt=0, le=MAX_RECOVERY_REQUESTS_PER_CLIENT)
    email_worker_checked_at: datetime | None = None
    updated_at: datetime

    @field_validator("id")
    @classmethod
    def validate_environment(cls, value: str) -> str:
        """Accept only configured application environments."""
        return _choice(value, tuple(environment.value for environment in AppEnv), "environment")

    @field_validator("email_worker_plugin")
    @classmethod
    def validate_email_worker_plugin(cls, value: str | None) -> str | None:
        """Accept only transports supported by the active CLI worker."""
        if value is not None:
            _choice(
                value,
                tuple(plugin.value for plugin in EmailWorkerPlugin),
                "email_worker_plugin",
            )
        return value

    @field_validator("event_currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        """Store currency codes in their canonical uppercase form."""
        if value != value.upper():
            raise ValueError("event_currency must be uppercase.")
        return value

    @field_validator("event_budget", mode="before")
    @classmethod
    def parse_budget(cls, value: object) -> object:
        """Convert MongoDB's native decimal type back to the domain decimal."""
        return value.to_decimal() if isinstance(value, Decimal128) else value

    @field_serializer("event_budget")
    def serialize_budget(self, value: Decimal) -> Decimal128:
        """Encode the decimal budget in MongoDB's native decimal type."""
        return Decimal128(str(value))

    @field_serializer("dispatch_date", "reveal_date")
    def serialize_event_date(self, value: date | None) -> str | None:
        """Store calendar dates in stable ISO form without a timezone conversion."""
        return value.isoformat() if value is not None else None

    @model_validator(mode="after")
    def validate_event_dates(self) -> Self:
        """Require dispatch to occur no later than reveal day."""
        if (
            self.dispatch_date is not None
            and self.reveal_date is not None
            and self.dispatch_date > self.reveal_date
        ):
            raise ValueError("dispatch_date must be on or before reveal_date.")
        return self

    class Settings:
        """Beanie collection settings."""

        name = ENVIRONMENTS_TABLE


class DrawDocument(Document):
    """One Secret Santa draw with proof results and an integrity seal."""

    id: str  # type: ignore[assignment]
    environment: str
    created_at: datetime
    schema_version: int = Field(gt=0)
    event_title: str
    budget_label: str
    dispatch_date_label: str
    reveal_date_label: str
    manifest_hash: str
    initial_manifest_hash: str | None = None
    proof_participant_count: int = Field(ge=0)
    proof_cycle_length: int = Field(ge=0)
    proof_bijection: bool
    proof_no_self_match: bool
    proof_no_mutual_swap: bool
    proof_single_cycle: bool
    proof_pin_locks_open: bool
    proof_master_locks_open: bool
    proof_commitments_match: bool
    proof_verified_at: datetime

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, value: str) -> str:
        """Accept only configured application environments."""
        return _choice(value, tuple(environment.value for environment in AppEnv), "environment")

    class Settings:
        """Beanie collection settings."""

        name = DRAWS_TABLE


class ParticipantDocument(Document):
    """One giver, pairing lock, reveal state and dispatch state in a draw."""

    id: ParticipantDocumentId  # type: ignore[assignment]
    draw_id: str
    giver_id: str
    name: str
    email: str
    pairing_for_giver: bytes
    pairing_for_organizer: bytes
    sealed_pin: bytes | None = None
    commitment_salt: bytes
    commitment_hash: str
    status: str
    reveal_count: int = Field(ge=0)
    first_revealed_at: datetime | None = None
    last_revealed_at: datetime | None = None
    previously_disclosed: bool
    dispatch_requested_at: datetime | None = None
    dispatch_arrival_label: str | None = None
    dispatched: bool | None = None
    dispatched_at: datetime | None = None

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str) -> str:
        """Accept only reveal lifecycle states."""
        return _choice(value, PARTICIPANT_STATUS_VALUES, "status")

    @model_validator(mode="after")
    def validate_compound_id(self) -> Self:
        """Require the compound _id to match the readable participant key."""
        expected = ParticipantDocumentId(draw_id=self.draw_id, giver_id=self.giver_id)
        if self.id != expected:
            raise ValueError("Participant compound _id does not match its readable key.")
        return self

    class Settings:
        """Beanie collection settings and the draw-local email invariant."""

        name = PARTICIPANTS_TABLE
        indexes: ClassVar[list[IndexModel]] = [
            IndexModel([("draw_id", ASCENDING), ("email", ASCENDING)], unique=True)
        ]


class RelationalRegistrationDocument(Document):
    """One pre-draw signup with encrypted contact details."""

    id: RegistrationDocumentId  # type: ignore[assignment]
    environment: str
    giver_id: str
    name: str
    email: str
    sealed_contact: bytes
    registered_at: datetime

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, value: str) -> str:
        """Accept only configured application environments."""
        return _choice(value, tuple(environment.value for environment in AppEnv), "environment")

    @model_validator(mode="after")
    def validate_compound_id(self) -> Self:
        """Require the compound _id to match the readable registration key."""
        expected = RegistrationDocumentId(environment=self.environment, giver_id=self.giver_id)
        if self.id != expected:
            raise ValueError("Registration compound _id does not match its readable key.")
        return self

    class Settings:
        """Beanie collection settings and the environment-local email invariant."""

        name = RELATIONAL_REGISTRATIONS_TABLE
        indexes: ClassVar[list[IndexModel]] = [
            IndexModel([("environment", ASCENDING), ("email", ASCENDING)], unique=True)
        ]


class EmailDocument(Document):
    """One participant email request or campaign outcome."""

    id: EmailDocumentId  # type: ignore[assignment]
    draw_id: str
    giver_id: str
    kind: str
    state: str
    queued_at: datetime
    ready_at: datetime | None = None
    expires_at: datetime | None = None
    claim: str | None = None
    token_digest: str | None = None
    token_until: datetime | None = None
    arrival_date_label: str | None = None
    include_revealed: bool = False
    sent_at: datetime | None = None
    updated_at: datetime

    @field_validator("kind")
    @classmethod
    def validate_kind(cls, value: str) -> str:
        """Accept only supported recovery and campaign kinds."""
        return _choice(value, EMAIL_KIND_VALUES, "kind")

    @field_validator("state")
    @classmethod
    def validate_state(cls, value: str) -> str:
        """Accept only supported email delivery states."""
        return _choice(value, EMAIL_STATE_VALUES, "state")

    @model_validator(mode="after")
    def validate_compound_id(self) -> Self:
        """Require the compound _id to match the readable email key."""
        expected = EmailDocumentId(
            draw_id=self.draw_id,
            giver_id=self.giver_id,
            kind=self.kind,
        )
        if self.id != expected:
            raise ValueError("Email compound _id does not match its readable key.")
        return self

    class Settings:
        """Beanie collection settings and queue lookup indexes."""

        name = EMAILS_TABLE
        indexes: ClassVar[list[IndexModel]] = [
            IndexModel([("draw_id", ASCENDING), ("state", ASCENDING), ("ready_at", ASCENDING)]),
            IndexModel([("claim", ASCENDING)]),
            IndexModel([("draw_id", ASCENDING), ("kind", ASCENDING), ("token_digest", ASCENDING)]),
        ]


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
    EnvironmentDocument,
    DrawDocument,
    ParticipantDocument,
    RelationalRegistrationDocument,
    EmailDocument,
    ManifestDocument,
    RegistrationDocument,
    RecoveryRequestDocument,
    RecoveryWorkerDocument,
]


def request_id(scope: str, giver_id: str, kind: str) -> str:
    """Stable `_id` for one (scope, giver, kind) request."""
    return f"{scope}:{giver_id}:{kind}"
