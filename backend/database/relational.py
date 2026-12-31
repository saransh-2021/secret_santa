"""Shared conversion between DrawManifest and readable relational rows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict

from backend.constants import (
    AES_NONCE_BYTES,
    KDF_SALT_BYTES,
    SETTINGS_REVISION_KEY,
    AppEnv,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryState,
)
from backend.database.exceptions import ManifestImmutabilityError
from backend.database.interface import StoredRegistrationAuth
from backend.models.domain import (
    CampaignDelivery,
    CheckInRequest,
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    EncryptedThankYouImage,
    EncryptedThankYouRecord,
    EnvironmentSettings,
    ParticipantInput,
    ProofReport,
    canonical_storage_datetime,
)


def registration_write_participants(
    participants: Sequence[ParticipantInput | StoredRegistrationAuth],
) -> list[ParticipantInput]:
    """Return the domain participants from provider write inputs."""
    return [
        item.participant if isinstance(item, StoredRegistrationAuth) else item
        for item in participants
    ]


def normalize_registration_write_rows(
    participants: Sequence[ParticipantInput | StoredRegistrationAuth],
    *,
    existing_registered_at: Mapping[str, datetime],
    existing_pin_verifiers: Mapping[str, bytes | None],
    now: datetime,
    clear_pin_verifiers: bool,
) -> list[StoredRegistrationAuth]:
    """Normalize signups, preserve auth state, and optionally clear PIN verifiers."""
    canonical_now = canonical_storage_datetime(now)
    normalized: list[StoredRegistrationAuth] = []
    for item in participants:
        if isinstance(item, StoredRegistrationAuth):
            participant = item.participant
            registered_at = canonical_storage_datetime(item.registered_at)
            pin_verifier = item.pin_verifier
        else:
            participant = item
            registered_at = canonical_storage_datetime(
                existing_registered_at.get(participant.giver_id, canonical_now)
            )
            pin_verifier = existing_pin_verifiers.get(participant.giver_id)
        normalized.append(
            StoredRegistrationAuth(
                participant=participant,
                pin_verifier=None if clear_pin_verifiers else pin_verifier,
                registered_at=registered_at,
            )
        )
    return normalized


def _as_datetime(value: object) -> datetime:
    """Return a stored datetime from a native or ISO-8601 value."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    raise ValueError("Stored datetime value is invalid.")


def _iso(value: object) -> str:
    """Render one stored datetime in the domain model's ISO-8601 form."""
    return _as_datetime(value).isoformat()


def sealed_blob(blob: EncryptedBlob) -> bytes:
    """Pack salt, nonce and ciphertext into one opaque binary value."""
    return bytes.fromhex(blob.salt_hex + blob.nonce_hex + blob.ciphertext_hex)


def open_blob(raw: bytes | None) -> EncryptedBlob | None:
    """Unpack one opaque binary value back into a typed encrypted blob."""
    if raw is None:
        return None
    nonce_start = KDF_SALT_BYTES
    ciphertext_start = nonce_start + AES_NONCE_BYTES
    if len(raw) < ciphertext_start:
        raise ValueError("Stored encrypted blob is too short.")
    return EncryptedBlob(
        salt_hex=raw[:nonce_start].hex(),
        nonce_hex=raw[nonce_start:ciphertext_start].hex(),
        ciphertext_hex=raw[ciphertext_start:].hex(),
    )


def require_open_blob(raw: bytes) -> EncryptedBlob:
    """Unpack a required encrypted column or fail closed."""
    blob = open_blob(raw)
    if blob is None:
        raise ValueError("Required encrypted blob cannot be empty.")
    return blob


def thank_you_row(record: EncryptedThankYouRecord) -> dict[str, object]:
    """Map one encrypted aggregate to the identical provider-neutral storage columns."""
    first = record.images[0] if record.images else None
    second = record.images[1] if len(record.images) > 1 else None
    return {
        "draw_id": record.draw_id,
        "recipient_giver_id": record.recipient_giver_id,
        "message_ciphertext": record.message_ciphertext,
        "image_1_ciphertext": first.ciphertext if first is not None else None,
        "image_1_content_type": first.content_type.value if first is not None else None,
        "image_2_ciphertext": second.ciphertext if second is not None else None,
        "image_2_content_type": second.content_type.value if second is not None else None,
        "created_at": _as_datetime(record.created_at),
    }


def assemble_thank_you_record(row: Mapping[str, object]) -> EncryptedThankYouRecord:
    """Rebuild one encrypted aggregate without exposing binary data as base64 text."""
    images: list[EncryptedThankYouImage] = []
    for ciphertext_field, content_type_field in (
        ("image_1_ciphertext", "image_1_content_type"),
        ("image_2_ciphertext", "image_2_content_type"),
    ):
        ciphertext = row.get(ciphertext_field)
        content_type = row.get(content_type_field)
        if ciphertext is None and content_type is None:
            continue
        if not isinstance(ciphertext, bytes) or not isinstance(content_type, str):
            raise ValueError("Stored thank-you image fields are inconsistent.")
        images.append(EncryptedThankYouImage(ciphertext=ciphertext, content_type=content_type))
    message = row.get("message_ciphertext")
    if message is not None and not isinstance(message, bytes):
        raise ValueError("Stored thank-you message ciphertext is invalid.")
    return EncryptedThankYouRecord(
        draw_id=str(row["draw_id"]),
        recipient_giver_id=str(row["recipient_giver_id"]),
        message_ciphertext=message,
        images=tuple(images),
        created_at=_iso(row["created_at"]),
    )


def canonical_settings_write(
    settings: EnvironmentSettings, expected_updated_at: datetime | None
) -> EnvironmentSettings:
    """Validate settings and ensure a conditional write advances its CAS version."""
    canonical = EnvironmentSettings.model_validate(settings.model_dump())
    if expected_updated_at is None:
        return canonical
    expected = canonical_storage_datetime(expected_updated_at)
    if canonical.updated_at > expected:
        return canonical
    return EnvironmentSettings.model_validate(
        canonical.model_dump() | {"updated_at": expected + timedelta(milliseconds=1)}
    )


class SettingsWriteRow(TypedDict):
    """One provider-neutral serialized runtime setting row."""

    key: str
    value: object
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class PreparedSettingsWrite:
    """Canonical values and versions for one provider-specific CAS write."""

    canonical: EnvironmentSettings
    next_revision: int
    rows: tuple[SettingsWriteRow, ...]
    expected_updated_at: datetime | None


def settings_rows(settings: EnvironmentSettings, revision: int) -> list[SettingsWriteRow]:
    """Map runtime settings to one atomic-save revision plus one row per key."""
    values = settings.model_dump(mode="json", exclude={"environment", "updated_at"})
    rows: list[SettingsWriteRow] = [
        {"key": key, "value": value, "updated_at": settings.updated_at}
        for key, value in values.items()
    ]
    rows.append(
        {
            "key": SETTINGS_REVISION_KEY,
            "value": revision,
            "updated_at": settings.updated_at,
        }
    )
    return rows


def prepare_settings_write(
    settings: EnvironmentSettings,
    existing_rows: Sequence[Mapping[str, object]],
    *,
    expected_updated_at: datetime | None,
) -> PreparedSettingsWrite:
    """Canonicalize one settings save and derive its revision, rows and CAS version."""
    revision_value = next(
        (
            row["value"]
            for row in existing_rows
            if str(row.get("key", row.get("_id"))) == SETTINGS_REVISION_KEY
        ),
        0,
    )
    if not isinstance(revision_value, int):
        raise ValueError("Stored settings revision is invalid.")
    revision = revision_value
    canonical = canonical_settings_write(settings, expected_updated_at)
    expected_version = (
        canonical_storage_datetime(expected_updated_at) if expected_updated_at is not None else None
    )
    return PreparedSettingsWrite(
        canonical=canonical,
        next_revision=revision + 1,
        rows=tuple(settings_rows(canonical, revision + 1)),
        expected_updated_at=expected_version,
    )


def assemble_settings(
    rows: Sequence[Mapping[str, Any]], *, environment: AppEnv
) -> EnvironmentSettings:
    """Restore typed runtime settings, injecting deployment mode only at the boundary."""
    by_key = {
        str(row.get("key", row.get("_id"))): row["value"]
        for row in rows
        if str(row.get("key", row.get("_id"))) != SETTINGS_REVISION_KEY
    }
    revision = next(
        row for row in rows if str(row.get("key", row.get("_id"))) == SETTINGS_REVISION_KEY
    )
    return EnvironmentSettings.model_validate(
        {"environment": environment, **by_key, "updated_at": revision["updated_at"]}
    )


def draw_row(manifest: DrawManifest) -> dict[str, Any]:
    """Map immutable draw metadata and proof results into one readable row."""
    proof = manifest.proof_report
    return {
        "draw_id": manifest.draw_id,
        "created_at": _as_datetime(manifest.created_at),
        "manifest_hash": manifest.manifest_hash,
        "initial_manifest_hash": manifest.initial_manifest_hash,
        "details": {
            "schema_version": manifest.schema_version,
            "event_title": manifest.event_title,
            "budget_label": manifest.budget_label,
            "dispatch_date_label": manifest.dispatch_date_label,
            "arrival_date_label": manifest.arrival_date_label,
            "reveal_date_label": manifest.reveal_date_label,
        },
        "proof": proof.model_dump(mode="json"),
    }


def participant_row(draw_id: str, entry: EncryptedEntry) -> dict[str, Any]:
    """Map one participant identity, sealed pairing, and mutable state into one row."""
    return {
        "draw_id": draw_id,
        "giver_id": entry.giver_id,
        "name": entry.giver_name,
        "email": entry.giver_email,
        "pairing_for_giver": sealed_blob(entry.user_encrypted_blob),
        "pairing_for_organizer": sealed_blob(entry.fallback_encrypted_blob),
        "sealed_pin": sealed_blob(entry.pin_encrypted_blob) if entry.pin_encrypted_blob else None,
        "commitment_salt": bytes.fromhex(entry.commitment_salt_hex),
        "commitment_hash": entry.match_commitment_hash,
        "status": entry.status.value,
        "reveal_count": entry.reveal_count,
        "first_revealed_at": (
            _as_datetime(entry.first_revealed_at) if entry.first_revealed_at else None
        ),
        "last_revealed_at": _as_datetime(entry.last_revealed_at)
        if entry.last_revealed_at
        else None,
        "previously_disclosed": entry.previously_disclosed,
        "dispatch_requested_at": (
            _as_datetime(entry.dispatch_request.sent_at) if entry.dispatch_request else None
        ),
        "dispatch_arrival_label": (
            entry.dispatch_request.arrival_date_label if entry.dispatch_request else None
        ),
        "dispatched": entry.dispatched,
        "dispatched_at": _as_datetime(entry.dispatched_at) if entry.dispatched_at else None,
        "receipt_requested_at": (
            _as_datetime(entry.receipt_request.sent_at) if entry.receipt_request else None
        ),
        "receipt_arrival_label": (
            entry.receipt_request.arrival_date_label if entry.receipt_request else None
        ),
        "received": entry.received,
        "received_at": _as_datetime(entry.received_at) if entry.received_at else None,
    }


def assemble_entry(row: Mapping[str, Any], *, arrival_date_label: str = "") -> EncryptedEntry:
    """Assemble one domain participant from its readable row."""
    user_blob = open_blob(row["pairing_for_giver"])
    fallback_blob = open_blob(row["pairing_for_organizer"])
    if user_blob is None or fallback_blob is None:
        raise ValueError("Participant pairing locks cannot be empty.")
    dispatch_requested_at = row.get("dispatch_requested_at")
    dispatch_arrival_label = str(row.get("dispatch_arrival_label") or arrival_date_label)
    dispatch_request = (
        CheckInRequest(
            sent_at=_iso(dispatch_requested_at),
            arrival_date_label=dispatch_arrival_label,
        )
        if dispatch_requested_at is not None and dispatch_arrival_label
        else None
    )
    receipt_requested_at = row.get("receipt_requested_at")
    receipt_arrival_label = str(row.get("receipt_arrival_label") or arrival_date_label)
    receipt_request = (
        CheckInRequest(
            sent_at=_iso(receipt_requested_at),
            arrival_date_label=receipt_arrival_label,
        )
        if receipt_requested_at is not None and receipt_arrival_label
        else None
    )
    return EncryptedEntry(
        giver_id=str(row["giver_id"]),
        giver_name=str(row["name"]),
        giver_email=str(row["email"]),
        user_encrypted_blob=user_blob,
        fallback_encrypted_blob=fallback_blob,
        pin_encrypted_blob=open_blob(row.get("sealed_pin")),
        commitment_salt_hex=bytes(row["commitment_salt"]).hex(),
        match_commitment_hash=str(row["commitment_hash"]),
        status=ParticipantStatus(str(row["status"])),
        first_revealed_at=_iso(row["first_revealed_at"])
        if row.get("first_revealed_at") is not None
        else None,
        last_revealed_at=_iso(row["last_revealed_at"])
        if row.get("last_revealed_at") is not None
        else None,
        reveal_count=int(row["reveal_count"]),
        previously_disclosed=bool(row["previously_disclosed"]),
        dispatch_request=dispatch_request,
        dispatched=row.get("dispatched"),
        dispatched_at=_iso(row["dispatched_at"]) if row.get("dispatched_at") is not None else None,
        receipt_request=receipt_request,
        received=row.get("received"),
        received_at=_iso(row["received_at"]) if row.get("received_at") is not None else None,
    )


def _deliveries(
    email_rows: Sequence[Mapping[str, Any]], participant_ids: Sequence[str]
) -> dict[EmailCampaignKind, CampaignDelivery]:
    """Assemble valid completed outcomes and fail on invalid persisted rows."""
    grouped: dict[EmailCampaignKind, list[Mapping[str, Any]]] = {}
    for row in email_rows:
        try:
            kind = EmailCampaignKind(str(row["kind"]))
            state = RecoveryState(str(row["state"]))
        except ValueError:
            raise ManifestImmutabilityError("Stored campaign history is invalid.") from None
        if state not in {RecoveryState.SENT, RecoveryState.FAILED} or row.get("sent_at") is None:
            continue
        grouped.setdefault(kind, []).append(row)

    deliveries: dict[EmailCampaignKind, CampaignDelivery] = {}
    order = {giver_id: index for index, giver_id in enumerate(participant_ids)}
    for kind, rows in grouped.items():
        sorted_rows = sorted(rows, key=lambda row: order.get(str(row["giver_id"]), len(order)))
        sent = tuple(
            str(row["giver_id"])
            for row in sorted_rows
            if RecoveryState(str(row["state"])) == RecoveryState.SENT
        )
        failed = tuple(
            str(row["giver_id"])
            for row in sorted_rows
            if RecoveryState(str(row["state"])) == RecoveryState.FAILED
        )
        latest = max(_as_datetime(row["sent_at"]) for row in rows)
        arrivals = [str(row["arrival_date_label"]) for row in rows if row.get("arrival_date_label")]
        deliveries[kind] = CampaignDelivery(
            recorded_at=latest.isoformat(),
            sent=sent,
            failed=failed,
            arrival_date_label=arrivals[-1] if arrivals else "",
        )
    return deliveries


def assemble_manifest(
    draw_row: Mapping[str, Any],
    participant_rows: Sequence[Mapping[str, Any]],
    email_rows: Sequence[Mapping[str, Any]],
    *,
    environment: AppEnv,
) -> DrawManifest:
    """Build the DrawManifest, injecting deployment mode only at the repository boundary."""
    ordered = sorted(participant_rows, key=lambda row: str(row["giver_id"]))
    details = draw_row["details"]
    saved_arrival_label = str(details.get("arrival_date_label", details["reveal_date_label"]))
    entries = [assemble_entry(row, arrival_date_label=saved_arrival_label) for row in ordered]
    proof = ProofReport.model_validate(draw_row["proof"])
    return DrawManifest(
        schema_version=int(details["schema_version"]),
        draw_id=str(draw_row.get("draw_id", draw_row.get("_id"))),
        environment=environment,
        created_at=_iso(draw_row["created_at"]),
        event_title=str(details["event_title"]),
        budget_label=str(details["budget_label"]),
        dispatch_date_label=str(details["dispatch_date_label"]),
        arrival_date_label=str(details.get("arrival_date_label", details["reveal_date_label"])),
        reveal_date_label=str(details["reveal_date_label"]),
        proof_report=proof,
        entries=entries,
        manifest_hash=str(draw_row["manifest_hash"]),
        initial_manifest_hash=(
            str(draw_row["initial_manifest_hash"])
            if draw_row.get("initial_manifest_hash") is not None
            else None
        ),
        deliveries=_deliveries(email_rows, [entry.giver_id for entry in entries]),
    )
