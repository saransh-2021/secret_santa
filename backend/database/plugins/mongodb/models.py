"""Private Beanie documents; never exported outside the mongodb plugin."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar, Self

from beanie import Document
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from pymongo import ASCENDING, IndexModel

from backend.constants import (
    DRAWS_TABLE,
    EMAIL_KIND_VALUES,
    EMAIL_STATE_VALUES,
    EMAILS_TABLE,
    ORGANIZER_ROLE_VALUES,
    ORGANIZER_USERS_TABLE,
    PARTICIPANT_STATUS_VALUES,
    PARTICIPANTS_TABLE,
    RECOVERY_QUEUE_TABLE,
    RECOVERY_WORKER_TABLE,
    RELATIONAL_REGISTRATIONS_TABLE,
    SETTINGS_TABLE,
    THANK_YOU_TABLE,
    OrganizerRole,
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


class ThankYouDocumentId(BaseModel):
    """MongoDB compound primary key for one encrypted recipient thank-you."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    draw_id: str
    recipient_giver_id: str


class EmailDocumentId(BaseModel):
    """MongoDB compound primary key for one participant campaign or recovery email."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    draw_id: str
    giver_id: str
    kind: str


class EnvironmentDocument(Document):
    """One typed runtime setting stored as a key/value document."""

    id: str  # type: ignore[assignment]
    value: object
    updated_at: datetime

    class Settings:
        """Beanie collection settings."""

        name = SETTINGS_TABLE


class DrawDocument(Document):
    """One draw with grouped metadata, proof results and integrity seals."""

    id: str  # type: ignore[assignment]
    created_at: datetime
    manifest_hash: str
    initial_manifest_hash: str | None = None
    details: dict[str, object]
    proof: dict[str, object]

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
    receipt_requested_at: datetime | None = None
    receipt_arrival_label: str | None = None
    received: bool | None = None
    received_at: datetime | None = None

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


class ThankYouDocument(Document):
    """One immutable encrypted note and up to two images for a recipient."""

    id: ThankYouDocumentId  # type: ignore[assignment]
    draw_id: str
    recipient_giver_id: str
    message_ciphertext: bytes | None = None
    image_1_ciphertext: bytes | None = None
    image_1_content_type: str | None = None
    image_2_ciphertext: bytes | None = None
    image_2_content_type: str | None = None
    created_at: datetime

    @model_validator(mode="after")
    def validate_compound_id(self) -> Self:
        """Require the compound _id to match the recipient key."""
        expected = ThankYouDocumentId(
            draw_id=self.draw_id, recipient_giver_id=self.recipient_giver_id
        )
        if self.id != expected:
            raise ValueError("Thank-you compound _id does not match its readable key.")
        return self

    class Settings:
        """Beanie collection settings."""

        name = THANK_YOU_TABLE


class RelationalRegistrationDocument(Document):
    """One pre-draw signup with encrypted contact details."""

    id: str  # type: ignore[assignment]
    name: str
    email: str
    sealed_contact: bytes
    registered_at: datetime

    class Settings:
        """Beanie collection settings and the email invariant."""

        name = RELATIONAL_REGISTRATIONS_TABLE
        indexes: ClassVar[list[IndexModel]] = [IndexModel([("email", ASCENDING)], unique=True)]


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


class OrganizerUserDocument(Document):
    """One organizer identity and its sealed authentication credentials."""

    id: str  # type: ignore[assignment]
    username: str
    role: str
    pin_verifier: bytes
    sealed_mfa_secret: bytes | None = None
    last_totp_counter: int | None = None
    enabled: bool
    credential_revision: int
    created_at: datetime
    updated_at: datetime

    @field_validator("role")
    @classmethod
    def validate_role(cls, value: str) -> str:
        """Accept only supported organizer roles."""
        return _choice(value, ORGANIZER_ROLE_VALUES, "role")

    @field_validator("credential_revision")
    @classmethod
    def validate_credential_revision(cls, value: int) -> int:
        """Require a positive credential version."""
        if value < 1:
            raise ValueError("Invalid credential revision.")
        return value

    @field_validator("last_totp_counter")
    @classmethod
    def validate_last_totp_counter(cls, value: int | None) -> int | None:
        """Reject negative replay counters."""
        if value is not None and value < 0:
            raise ValueError("Invalid last TOTP counter.")
        return value

    @model_validator(mode="after")
    def validate_role_mfa(self) -> Self:
        """Require MFA state that agrees with the organizer role."""
        if self.role == OrganizerRole.REVEALER.value:
            if self.sealed_mfa_secret is not None or self.last_totp_counter is not None:
                raise ValueError("Revealer accounts cannot store MFA state.")
        elif self.sealed_mfa_secret is None or not self.sealed_mfa_secret:
            raise ValueError("Non-revealer accounts require an MFA secret.")
        return self

    class Settings:
        """Beanie collection settings and the username invariant."""

        name = ORGANIZER_USERS_TABLE
        indexes: ClassVar[list[IndexModel]] = [IndexModel([("username", ASCENDING)], unique=True)]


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
    ThankYouDocument,
    RelationalRegistrationDocument,
    EmailDocument,
    OrganizerUserDocument,
    RecoveryRequestDocument,
    RecoveryWorkerDocument,
]


def request_id(scope: str, giver_id: str, kind: str) -> str:
    """Stable `_id` for one (scope, giver, kind) request."""
    return f"{scope}:{giver_id}:{kind}"
