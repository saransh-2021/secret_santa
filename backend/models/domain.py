"""Domain models and cryptographic manifest integrity primitives."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import pairwise
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.constants import (
    DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS,
    DEFAULT_EMAIL_WORKER_POLL_SECONDS,
    DEFAULT_EVENT_BUDGET,
    DEFAULT_EVENT_CURRENCY,
    DEFAULT_EVENT_NAME,
    DEFAULT_EVENT_TIMEZONE,
    DEFAULT_PIN_RECOVERY_MINUTES,
    DEFAULT_RECEIPT_EMAIL_MAX_AGE_SECONDS,
    DEFAULT_RECEIPT_MIN_DISPATCHED_PERCENT,
    DEFAULT_RECOVERY_EMAIL_COOLDOWN_SECONDS,
    DEFAULT_RECOVERY_IP_MAX_REQUESTS,
    MAX_EMAIL_WORKER_POLL_SECONDS,
    MAX_PIN_RECOVERY_MINUTES,
    MAX_RECEIPT_MIN_DISPATCHED_PERCENT,
    MAX_RECOVERY_EMAIL_COOLDOWN_SECONDS,
    MAX_RECOVERY_REQUESTS_PER_CLIENT,
    MAX_THANK_YOU_IMAGES,
    MIN_EMAIL_WORKER_POLL_SECONDS,
    ORGANIZER_PIN_VERIFIER_BYTES,
    ORGANIZER_USER_ID_MAX_LENGTH,
    ORGANIZER_USERNAME_MAX_LENGTH,
    ORGANIZER_USERNAME_MIN_LENGTH,
    ORGANIZER_USERNAME_PATTERN,
    AppEnv,
    AutomationMilestone,
    AutomationStepStatus,
    EmailCampaignKind,
    EmailWorkerPlugin,
    OrganizerRole,
    ParticipantStatus,
    ThankYouImageMediaType,
)

if TYPE_CHECKING:
    from backend.settings import AppSettings


def canonical_storage_datetime(
    value: datetime,
    *,
    require_timezone: bool = False,
) -> datetime:
    """Normalize one database version timestamp to timezone-aware millisecond precision."""
    if value.tzinfo is None or value.utcoffset() is None:
        if require_timezone:
            raise ValueError("Organizer user expected_updated_at must be timezone-aware.")
        normalized = value.replace(tzinfo=UTC)
    else:
        normalized = value
    return normalized.replace(microsecond=(normalized.microsecond // 1000) * 1000)


class OrganizerUser(BaseModel):
    """Validated durable identity and credentials for one organizer account."""

    model_config = ConfigDict(frozen=True)

    user_id: str = Field(min_length=4, max_length=ORGANIZER_USER_ID_MAX_LENGTH)
    username: str = Field(
        min_length=ORGANIZER_USERNAME_MIN_LENGTH,
        max_length=ORGANIZER_USERNAME_MAX_LENGTH,
    )
    role: OrganizerRole
    pin_verifier: bytes = Field(
        min_length=ORGANIZER_PIN_VERIFIER_BYTES,
        max_length=ORGANIZER_PIN_VERIFIER_BYTES,
    )
    sealed_mfa_secret: bytes | None = None
    last_totp_counter: int | None = Field(default=None, ge=0)
    enabled: bool = True
    credential_revision: int = Field(default=1, ge=1)
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at", mode="before")
    @classmethod
    def normalize_timestamps(cls, value: object) -> object:
        """Normalize persisted organizer timestamps to database precision."""
        return canonical_storage_datetime(value) if isinstance(value, datetime) else value

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        """Accept only canonical lowercase organizer usernames."""
        if re.fullmatch(ORGANIZER_USERNAME_PATTERN, value) is None:
            raise ValueError("Organizer username contains unsupported characters or structure.")
        return value

    @model_validator(mode="after")
    def validate_identity_state(self) -> Self:
        """Require role-appropriate MFA state and an ordered version timestamp."""
        if self.role is OrganizerRole.REVEALER:
            if self.sealed_mfa_secret is not None or self.last_totp_counter is not None:
                raise ValueError("Reveal-host users cannot store MFA state.")
        elif self.sealed_mfa_secret is None or len(self.sealed_mfa_secret) == 0:
            raise ValueError("Organizer roles requiring MFA must store a sealed secret.")
        if self.updated_at < self.created_at:
            raise ValueError("Organizer user updated_at must not precede created_at.")
        return self


class RegistrationContact(BaseModel):
    """Signup contact details encrypted in one relational registration row."""

    model_config = ConfigDict(frozen=True)

    address: str
    phone: str
    interests: str = ""
    please_avoid: str = ""

    @classmethod
    def from_participant(cls, participant: ParticipantInput) -> RegistrationContact:
        """Copy only the contact fields that are not stored as readable registration columns."""
        return cls(
            address=participant.address,
            phone=participant.phone,
            interests=participant.interests,
            please_avoid=participant.please_avoid,
        )

    def to_canonical_json(self) -> str:
        """Return deterministic canonical JSON for encryption."""
        return json.dumps(
            self.model_dump(exclude_none=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )


class ParticipantInput(BaseModel):
    """Normalized, validated participant record parsed from the input Excel sheet."""

    model_config = ConfigDict(frozen=True)

    giver_id: str
    name: str
    email: str
    address: str
    phone: str
    interests: str = ""
    please_avoid: str = ""


class RecipientPayload(BaseModel):
    """Plaintext recipient gift-delivery payload encrypted inside each lock."""

    model_config = ConfigDict(frozen=True)

    name: str
    email: str
    address: str
    phone: str
    interests: str = ""
    please_avoid: str = ""

    def to_canonical_json(self) -> str:
        """Return deterministic canonical JSON representation for commitment hashing."""
        payload_dict = {
            "address": self.address,
            "email": self.email,
            "interests": self.interests,
            "name": self.name,
            "phone": self.phone,
            "please_avoid": self.please_avoid,
        }
        return json.dumps(payload_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class EncryptedBlob(BaseModel):
    """AES-256-GCM encrypted payload with unique PBKDF2 salt and 96-bit nonce."""

    model_config = ConfigDict(frozen=True)

    salt_hex: str
    nonce_hex: str
    ciphertext_hex: str


class ProofReport(BaseModel):
    """Zero-Knowledge mathematical self-test verification summary."""

    model_config = ConfigDict(frozen=True)

    participant_count: int
    bijection_verified: bool
    zero_self_matches: bool
    zero_mutual_swaps: bool
    single_cycle_verified: bool
    cycle_length: int
    user_pin_decrypt_verified: bool
    fallback_key_decrypt_verified: bool
    commitment_hashes_verified: bool
    verified_at: str

    @property
    def all_passed(self) -> bool:
        """Return True iff every mathematical and cryptographic invariant passed."""
        return (
            self.participant_count >= 2
            and self.bijection_verified
            and self.zero_self_matches
            and self.zero_mutual_swaps
            and self.single_cycle_verified
            and self.cycle_length == self.participant_count
            and self.user_pin_decrypt_verified
            and self.fallback_key_decrypt_verified
            and self.commitment_hashes_verified
        )


class CheckInRequest(BaseModel, frozen=True):
    """Latest organizer check-in acknowledged by the delivery channel."""

    sent_at: str
    arrival_date_label: str = Field(min_length=1)


class NormalizedThankYouImage(BaseModel, frozen=True):
    """One metadata-free static JPEG ready for authenticated encryption."""

    data: bytes = Field(min_length=1)
    content_type: ThankYouImageMediaType = ThankYouImageMediaType.JPEG


class DecryptedThankYouContent(BaseModel, frozen=True):
    """Private plaintext thank-you content returned only to authorized server code."""

    message: str | None = None
    images: tuple[NormalizedThankYouImage, ...] = Field(default=(), max_length=MAX_THANK_YOU_IMAGES)


class EncryptedThankYouImage(BaseModel, frozen=True):
    """One normalized encrypted thank-you JPEG awaiting durable delivery."""

    ciphertext: bytes = Field(min_length=1)
    content_type: ThankYouImageMediaType


class EncryptedThankYouRecord(BaseModel, frozen=True):
    """Encrypted optional content bound to one recipient in one draw."""

    draw_id: str
    recipient_giver_id: str
    message_ciphertext: bytes | None = None
    images: tuple[EncryptedThankYouImage, ...] = Field(default=(), max_length=MAX_THANK_YOU_IMAGES)
    created_at: str


DispatchRequest = CheckInRequest


class EncryptedEntry(BaseModel):
    """Single participant entry combining immutable pairing locks and reveal status."""

    giver_id: str
    giver_name: str
    giver_email: str
    user_encrypted_blob: EncryptedBlob
    fallback_encrypted_blob: EncryptedBlob
    pin_encrypted_blob: EncryptedBlob | None = Field(default=None)
    commitment_salt_hex: str
    match_commitment_hash: str

    # Mutable status tracking fields (never affect pairing or encrypted blobs)
    status: ParticipantStatus = Field(default=ParticipantStatus.PENDING)
    first_revealed_at: str | None = Field(default=None)
    last_revealed_at: str | None = Field(default=None)
    reveal_count: int = Field(default=0, ge=0)
    previously_disclosed: bool = False
    dispatch_request: CheckInRequest | None = None
    dispatched: bool | None = Field(default=None)
    dispatched_at: str | None = Field(default=None)
    receipt_request: CheckInRequest | None = None
    received: bool | None = Field(default=None)
    received_at: str | None = Field(default=None)

    @property
    def swap_eligible(self) -> bool:
        """A reset does not undo an earlier disclosure."""
        return (
            self.status == ParticipantStatus.PENDING
            and not self.previously_disclosed
            and self.reveal_count == 0
            and not self.first_revealed_at
            and not self.last_revealed_at
            and self.dispatched is not True
            and self.pin_encrypted_blob is not None
        )

    def immutable_fingerprint(
        self,
    ) -> tuple[str, str, str, EncryptedBlob, EncryptedBlob, EncryptedBlob | None, str, str]:
        """Return tuple of all fields that must remain 100% immutable after draw creation."""
        return (
            self.giver_id,
            self.giver_name,
            self.giver_email,
            self.user_encrypted_blob,
            self.fallback_encrypted_blob,
            self.pin_encrypted_blob,
            self.commitment_salt_hex,
            self.match_commitment_hash,
        )


class ThankYouSubmissionResult(BaseModel, frozen=True):
    """Receipt state and whether one atomic thank-you record and queue intent were created."""

    receipt: EncryptedEntry
    created: bool


def compute_manifest_hash(
    *,
    draw_id: str,
    environment: AppEnv,
    created_at: str,
    entries: Sequence[EncryptedEntry],
) -> str:
    """Compute SHA-256 integrity digest over all immutable pairing fields of a DrawManifest."""
    canonical_entries: list[dict[str, object]] = []
    for entry in entries:
        item: dict[str, object] = {
            "giver_id": entry.giver_id,
            "giver_name": entry.giver_name,
            "giver_email": entry.giver_email,
            "user_encrypted_blob": entry.user_encrypted_blob.model_dump(),
            "fallback_encrypted_blob": entry.fallback_encrypted_blob.model_dump(),
            "commitment_salt_hex": entry.commitment_salt_hex,
            "match_commitment_hash": entry.match_commitment_hash,
        }
        if entry.pin_encrypted_blob is not None:
            item["pin_encrypted_blob"] = entry.pin_encrypted_blob.model_dump()
        canonical_entries.append(item)
    envelope = {
        "created_at": created_at,
        "draw_id": draw_id,
        "entries": canonical_entries,
        "environment": environment.value,
    }
    encoded = json.dumps(
        envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class CampaignDelivery(BaseModel, frozen=True):
    """Latest provider results per campaign; no message bodies, addresses or PINs."""

    recorded_at: str
    sent: tuple[str, ...]
    failed: tuple[str, ...]
    arrival_date_label: str = ""


class AutomationStepRecord(BaseModel, frozen=True):
    """Durable state for one attempted or completed automated lifecycle step."""

    scheduled_for: datetime
    draw_id: str | None = None
    status: AutomationStepStatus
    started_at: datetime | None = None
    executed_at: datetime | None = None
    queued_count: int = Field(default=0, ge=0)
    skipped_count: int = Field(default=0, ge=0)
    detail: str = ""

    @field_validator("scheduled_for", "started_at", "executed_at", mode="before")
    @classmethod
    def normalize_step_datetime(cls, value: object) -> object:
        """Treat timezone-less ledger values as UTC before persistence."""
        if not isinstance(value, datetime):
            return value
        return canonical_storage_datetime(value)


class EnvironmentSettings(BaseModel):
    """Validated runtime state stored for one application environment."""

    model_config = ConfigDict(frozen=True, validate_default=True)

    environment: AppEnv
    active_draw_id: str | None = None
    registration_open: bool = True
    email_worker_poll_seconds: int = Field(
        default=DEFAULT_EMAIL_WORKER_POLL_SECONDS,
        ge=MIN_EMAIL_WORKER_POLL_SECONDS,
        le=MAX_EMAIL_WORKER_POLL_SECONDS,
    )
    email_worker_plugin: EmailWorkerPlugin | None = None
    event_name: str = Field(default=DEFAULT_EVENT_NAME, pattern=r"\S")
    event_budget: Decimal = Field(
        default=Decimal(DEFAULT_EVENT_BUDGET), gt=0, max_digits=12, decimal_places=2
    )
    event_currency: str = Field(default=DEFAULT_EVENT_CURRENCY, min_length=3, max_length=3)
    dispatch_date: date | None = None
    arrival_date: date | None = None
    reveal_date: date | None = None
    automation_enabled: bool = False
    event_timezone: str = DEFAULT_EVENT_TIMEZONE
    draw_at: str | None = None
    reveal_reminder_at: str | None = None
    direct_reveal_at: str | None = None
    dispatch_request_at: str | None = None
    dispatch_reminder_at: str | None = None
    receipt_request_at: str | None = None
    receipt_reminder_at: str | None = None
    reveal_day_at: str | None = None
    thank_you_at: str | None = None
    automation_state: dict[AutomationMilestone, AutomationStepRecord] = Field(default_factory=dict)
    dispatch_email_max_age_seconds: int = Field(
        default=DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS, gt=0
    )
    receipt_email_max_age_seconds: int = Field(default=DEFAULT_RECEIPT_EMAIL_MAX_AGE_SECONDS, gt=0)
    receipt_min_dispatched_percent: int = Field(
        default=DEFAULT_RECEIPT_MIN_DISPATCHED_PERCENT,
        ge=0,
        le=MAX_RECEIPT_MIN_DISPATCHED_PERCENT,
    )
    pin_recovery_minutes: int = Field(
        default=DEFAULT_PIN_RECOVERY_MINUTES, gt=0, le=MAX_PIN_RECOVERY_MINUTES
    )
    recovery_email_cooldown_seconds: int = Field(
        default=DEFAULT_RECOVERY_EMAIL_COOLDOWN_SECONDS,
        gt=0,
        le=MAX_RECOVERY_EMAIL_COOLDOWN_SECONDS,
    )
    recovery_ip_max_requests: int = Field(
        default=DEFAULT_RECOVERY_IP_MAX_REQUESTS,
        gt=0,
        le=MAX_RECOVERY_REQUESTS_PER_CLIENT,
    )
    email_worker_checked_at: datetime | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("event_currency")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        """Store event currency codes in canonical uppercase form."""
        return value.strip().upper()

    @field_validator("event_timezone")
    @classmethod
    def normalize_event_timezone(cls, value: str) -> str:
        """Validate and retain one canonical IANA event timezone name."""
        from backend.event import validate_event_timezone

        validate_event_timezone(value)
        return value.strip()

    @field_validator(
        "draw_at",
        "reveal_reminder_at",
        "direct_reveal_at",
        "dispatch_request_at",
        "dispatch_reminder_at",
        "receipt_request_at",
        "receipt_reminder_at",
        "reveal_day_at",
        "thank_you_at",
        mode="before",
    )
    @classmethod
    def normalize_schedule_value(cls, value: object) -> object:
        """Convert blank persisted schedule inputs to the canonical unset value."""
        return None if value is None or value == "" else value

    @field_validator("email_worker_checked_at", "updated_at", mode="before")
    @classmethod
    def normalize_utc_datetime(cls, value: object) -> object:
        """Treat timezone-less database timestamps as UTC."""
        if not isinstance(value, datetime):
            return value
        return canonical_storage_datetime(value)

    @model_validator(mode="after")
    def validate_event_dates(self) -> Self:
        """Require ordered dates and valid, increasing lifecycle timestamps."""
        if (
            self.dispatch_date is not None
            and self.arrival_date is not None
            and self.dispatch_date > self.arrival_date
        ):
            raise ValueError("dispatch_date must be on or before arrival_date.")
        if (
            self.arrival_date is not None
            and self.reveal_date is not None
            and self.arrival_date > self.reveal_date
        ):
            raise ValueError("arrival_date must be on or before reveal_date.")
        if (
            self.dispatch_date is not None
            and self.reveal_date is not None
            and self.dispatch_date > self.reveal_date
        ):
            raise ValueError("dispatch_date must be on or before reveal_date.")

        from backend.event import (
            parse_local_schedule,
            reveal_unlock_at_utc,
            validate_event_timezone,
        )

        scheduled = []
        for milestone in AutomationMilestone:
            raw = getattr(self, milestone.value)
            if raw is not None:
                parsed = parse_local_schedule(raw, self.event_timezone)
                scheduled.append((milestone, parsed))
        if any(current[1] >= following[1] for current, following in pairwise(scheduled)):
            raise ValueError("Configured automation milestones must be chronological.")
        if self.reveal_date is not None:
            reveal_unlock_at_utc(self)
        if self.automation_enabled:
            if self.reveal_date is None:
                raise ValueError("automation_enabled requires reveal_date.")
            if self.active_draw_id is None and self.draw_at is None:
                raise ValueError("draw_at is required when automation starts without a draw.")
        if self.reveal_day_at is not None and self.reveal_date is not None:
            reveal_day_at = parse_local_schedule(self.reveal_day_at, self.event_timezone)
            local_reveal_day = reveal_day_at.astimezone(
                validate_event_timezone(self.event_timezone)
            ).date()
            if local_reveal_day > self.reveal_date:
                raise ValueError("reveal_day_at must be on or before reveal_date.")
        return self

    @classmethod
    def from_app_settings(cls, settings: AppSettings) -> EnvironmentSettings:
        """Build one database row from the current settings defaults and event values."""
        return cls(
            environment=settings.app_env,
            email_worker_poll_seconds=settings.email_worker_poll_seconds,
            email_worker_plugin=settings.email_worker_plugin,
            email_worker_checked_at=settings.email_worker_checked_at,
            event_name=settings.event_name,
            event_budget=settings.event_budget,
            event_currency=settings.event_currency,
            dispatch_date=settings._runtime_environment.dispatch_date,
            arrival_date=settings._runtime_environment.arrival_date,
            reveal_date=settings._runtime_environment.reveal_date,
            automation_enabled=settings.automation_enabled,
            event_timezone=settings.event_timezone,
            draw_at=settings.draw_at,
            reveal_reminder_at=settings.reveal_reminder_at,
            direct_reveal_at=settings.direct_reveal_at,
            dispatch_request_at=settings.dispatch_request_at,
            dispatch_reminder_at=settings.dispatch_reminder_at,
            receipt_request_at=settings.receipt_request_at,
            receipt_reminder_at=settings.receipt_reminder_at,
            reveal_day_at=settings.reveal_day_at,
            thank_you_at=settings.thank_you_at,
            automation_state=settings.automation_state,
            dispatch_email_max_age_seconds=settings.dispatch_email_max_age_seconds,
            receipt_email_max_age_seconds=settings.receipt_email_max_age_seconds,
            receipt_min_dispatched_percent=settings.receipt_min_dispatched_percent,
            pin_recovery_minutes=settings.pin_recovery_minutes,
            recovery_email_cooldown_seconds=settings.recovery_email_cooldown_seconds,
            recovery_ip_max_requests=settings.recovery_ip_max_requests,
        )

    @classmethod
    def defaults(cls, environment: AppEnv) -> EnvironmentSettings:
        """Return the built-in defaults for one application environment."""
        return cls(environment=environment)


class DrawManifest(BaseModel):
    """Top-level immutable Secret Santa draw manifest persisted across encrypted stores."""

    schema_version: int = Field(default=1)
    draw_id: str
    environment: AppEnv
    created_at: str
    event_title: str
    budget_label: str
    dispatch_date_label: str
    arrival_date_label: str = ""
    reveal_date_label: str
    proof_report: ProofReport
    entries: list[EncryptedEntry]
    manifest_hash: str
    initial_manifest_hash: str | None = None
    deliveries: dict[EmailCampaignKind, CampaignDelivery] = Field(default_factory=dict)

    @model_validator(mode="after")
    def default_arrival_date_label(self) -> Self:
        """Use the saved reveal label when loading a draw created before arrival dates."""
        if not self.arrival_date_label:
            self.arrival_date_label = self.reveal_date_label
        return self

    @property
    def recovery_scope(self) -> str:
        """A rotation changes recipients, not participant inboxes or PIN ownership."""
        return self.initial_manifest_hash or self.manifest_hash

    def verify_integrity(self) -> bool:
        """Recompute manifest_hash and verify proof_report invariants in constant time."""
        if not self.proof_report.all_passed:
            return False
        if len(self.entries) != self.proof_report.participant_count:
            return False
        expected_hash = compute_manifest_hash(
            draw_id=self.draw_id,
            environment=self.environment,
            created_at=self.created_at,
            entries=self.entries,
        )
        return hmac.compare_digest(expected_hash, self.manifest_hash)


class UnrevealedExportRow(BaseModel):
    """Typed row exported by Admin Dashboard and consumed by send-unrevealed CLI."""

    model_config = ConfigDict(frozen=True)

    giver_id: str
    name: str
    email: str
    status: ParticipantStatus
    draw_id: str
