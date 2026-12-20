"""Domain models and cryptographic manifest integrity primitives."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.constants import (
    DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS,
    DEFAULT_EMAIL_WORKER_POLL_SECONDS,
    DEFAULT_EVENT_BUDGET,
    DEFAULT_EVENT_CURRENCY,
    DEFAULT_EVENT_NAME,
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
    AppEnv,
    EmailCampaignKind,
    EmailWorkerPlugin,
    ParticipantStatus,
    ThankYouImageMediaType,
)

if TYPE_CHECKING:
    from backend.settings import AppSettings


def canonical_storage_datetime(value: datetime) -> datetime:
    """Normalize one database version timestamp to timezone-aware millisecond precision."""
    normalized = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return normalized.replace(microsecond=(normalized.microsecond // 1000) * 1000)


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


class EnvironmentSettings(BaseModel):
    """Validated runtime state stored for one application environment."""

    model_config = ConfigDict(frozen=True, validate_default=True)

    environment: AppEnv
    active_draw_id: str | None = None
    registration_open: bool = True
    reveal_day_pairings_enabled: bool = False
    pairing_swaps_enabled: bool = False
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
    reveal_date: date | None = None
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

    @field_validator("email_worker_checked_at", "updated_at", mode="before")
    @classmethod
    def normalize_utc_datetime(cls, value: object) -> object:
        """Treat timezone-less database timestamps as UTC."""
        if not isinstance(value, datetime):
            return value
        return canonical_storage_datetime(value)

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

    @classmethod
    def from_app_settings(cls, settings: AppSettings) -> EnvironmentSettings:
        """Build one database row from the current settings defaults and event values."""
        return cls(
            environment=settings.app_env,
            reveal_day_pairings_enabled=settings.reveal_day_pairings_enabled,
            pairing_swaps_enabled=settings.pairing_swaps_enabled,
            email_worker_poll_seconds=settings.email_worker_poll_seconds,
            email_worker_plugin=settings.email_worker_plugin,
            email_worker_checked_at=settings.email_worker_checked_at,
            event_name=settings.event_name,
            event_budget=settings.event_budget,
            event_currency=settings.event_currency,
            dispatch_date=settings.dispatch_date,
            reveal_date=settings.reveal_date,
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
    reveal_date_label: str
    proof_report: ProofReport
    entries: list[EncryptedEntry]
    manifest_hash: str
    initial_manifest_hash: str | None = None
    deliveries: dict[EmailCampaignKind, CampaignDelivery] = Field(default_factory=dict)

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
