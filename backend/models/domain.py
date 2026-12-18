"""Domain models and cryptographic manifest integrity primitives."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from backend.constants import AppEnv, EmailCampaignKind, ParticipantStatus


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


class DispatchRequest(BaseModel, frozen=True):
    """Latest organizer check-in acknowledged by the delivery channel."""

    sent_at: str
    arrival_date_label: str = Field(min_length=1)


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
    dispatch_request: DispatchRequest | None = None
    dispatched: bool | None = Field(default=None)
    dispatched_at: str | None = Field(default=None)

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


class EnvironmentSettings(BaseModel, frozen=True):
    """Readable runtime state stored for one application environment."""

    environment: AppEnv
    active_draw_id: str | None
    registration_open: bool
    reveal_day_pairings_enabled: bool
    pairing_swaps_enabled: bool
    outlook_recovery_enabled: bool
    event_name: str
    event_budget: Decimal
    event_currency: str
    dispatch_date: date | None
    reveal_date: date | None
    dispatch_email_max_age_seconds: int
    pin_recovery_minutes: int
    recovery_email_cooldown_seconds: int
    recovery_ip_max_requests: int
    email_worker_checked_at: datetime | None
    updated_at: datetime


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
