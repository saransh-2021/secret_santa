"""Preview and verify organizer rotations without publishing participant secrets."""

import asyncio
import hashlib
from dataclasses import dataclass

from app.constants import PAIRING_SWAP_SIZE, PBKDF2_ITERATIONS
from app.models.domain import (
    DrawManifest,
    ParticipantInput,
    RecipientPayload,
    compute_manifest_hash,
)
from app.repositories.base import BaseManifestRepository
from app.repositories.exceptions import ManifestOverwriteError
from app.security.crypto import (
    build_entry_aad,
    compute_match_commitment_hash,
    encrypt_recipient_payload,
    generate_commitment_salt_hex,
)
from app.services.campaigns import (
    decrypt_pairings_map,
    decrypt_verified_fallback_payload_sync,
    resolve_manifest_pins,
)
from app.services.matcher import run_preflight_zk_self_test, verify_pairing_invariants
from app.settings import AppSettings


class SwapError(ValueError):
    """A safe explanation of why an organizer cannot perform the requested swap."""


@dataclass(frozen=True)
class PairingRow:
    giver_id: str
    giver: str
    recipient: str
    eligible: bool


@dataclass(frozen=True)
class SwapPlan:
    rows: tuple[PairingRow, ...]
    order: tuple[str, ...]
    confirmation: str

    @property
    def sources(self) -> dict[str, str]:
        return _rotation(self.order)

    @property
    def changes(self) -> list[tuple[PairingRow, str]]:
        """Return the old and proposed recipients for exactly the affected givers."""
        by_id = {row.giver_id: row for row in self.rows}
        return [(by_id[giver], by_id[source].recipient) for giver, source in self.sources.items()]


def _rotation(order: tuple[str, ...]) -> dict[str, str]:
    return dict(zip(order, order[1:] + order[:1], strict=True))


def _check_enabled(settings: AppSettings, manifest: DrawManifest) -> None:
    if not settings.pairing_swaps_enabled:
        raise SwapError("Pairing changes are disabled.")
    if not manifest.verify_integrity() or manifest.environment != settings.app_env:
        raise SwapError("The active draw could not be verified.")


async def pairing_rows(
    manifest: DrawManifest, settings: AppSettings, *, pbkdf2_iterations: int = PBKDF2_ITERATIONS
) -> tuple[PairingRow, ...]:
    """Expose only the organizer-facing names and eligibility, not private contact details."""
    _check_enabled(settings, manifest)
    names = await decrypt_pairings_map(
        manifest,
        master_key=settings.master_encryption_key.get_secret_value(),
        pbkdf2_iterations=pbkdf2_iterations,
    )
    return tuple(
        PairingRow(entry.giver_id, entry.giver_name, names[entry.giver_id], entry.swap_eligible)
        for entry in manifest.entries
    )


def _confirmation(manifest: DrawManifest, order: tuple[str, ...]) -> str:
    digest = hashlib.sha256(manifest.model_dump_json().encode())
    for giver_id in order:
        digest.update(b"\x00" + giver_id.encode())
    return digest.hexdigest()


async def plan_swap(
    manifest: DrawManifest,
    selected: tuple[str, ...],
    settings: AppSettings,
    *,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> SwapPlan:
    """Preview the selected rotation, trying both directions for a three-way change."""
    _check_enabled(settings, manifest)
    if len(selected) != PAIRING_SWAP_SIZE or len(set(selected)) != PAIRING_SWAP_SIZE:
        raise SwapError("Choose exactly three different givers.")
    if any(entry.pin_encrypted_blob is None for entry in manifest.entries):
        raise SwapError("This draw lacks the encrypted PIN records needed for verification.")
    if not set(selected).issubset(
        entry.giver_id for entry in manifest.entries if entry.swap_eligible
    ):
        raise SwapError("Only unopened, pending givers without a confirmed dispatch can change.")
    rows = await pairing_rows(manifest, settings, pbkdf2_iterations=pbkdf2_iterations)
    ids = {row.giver: row.giver_id for row in rows}
    if len(ids) != len(rows) or any(row.recipient not in ids for row in rows):
        raise SwapError("Participant identities are inconsistent.")
    original = {row.giver_id: ids[row.recipient] for row in rows}
    for order in (selected, (selected[0], selected[2], selected[1])):
        mapping = original.copy()
        for giver, source in _rotation(order).items():
            mapping[giver] = original[source]
        unique, no_self, no_mutual, single, _ = verify_pairing_invariants(list(mapping.items()))
        if unique and no_self and no_mutual and single:
            return SwapPlan(rows, order, _confirmation(manifest, order))
    raise SwapError("No valid three-way rotation preserves the single loop.")


def _rebuild(
    manifest: DrawManifest, plan: SwapPlan, pins: dict[str, str], master_key: str, iterations: int
) -> DrawManifest:
    payloads: dict[str, RecipientPayload] = {}
    participants: list[ParticipantInput] = []
    by_name = {entry.giver_name: entry for entry in manifest.entries}
    for entry in manifest.entries:
        payload = decrypt_verified_fallback_payload_sync(
            manifest, entry, master_key=master_key, pbkdf2_iterations=iterations
        )
        person = by_name.get(payload.name)
        if person is None or person.giver_email != payload.email:
            raise SwapError("The recipient roster does not match the draw.")
        participants.append(ParticipantInput(giver_id=person.giver_id, **payload.model_dump()))
        payloads[entry.giver_id] = payload
    updated = manifest.model_copy(deep=True)
    updated.initial_manifest_hash = manifest.recovery_scope
    sources = plan.sources
    for entry in updated.entries:
        if entry.giver_id not in sources:
            continue
        recipient = payloads[sources[entry.giver_id]]
        aad = build_entry_aad(updated.draw_id, entry.giver_id)
        entry.user_encrypted_blob = encrypt_recipient_payload(
            recipient, pins[entry.giver_id], iterations=iterations, associated_data=aad
        )
        entry.fallback_encrypted_blob = encrypt_recipient_payload(
            recipient, master_key, iterations=iterations, associated_data=aad
        )
        entry.commitment_salt_hex = generate_commitment_salt_hex()
        entry.match_commitment_hash = compute_match_commitment_hash(
            draw_id=updated.draw_id,
            giver_id=entry.giver_id,
            payload=recipient,
            salt_hex=entry.commitment_salt_hex,
        )
    updated.proof_report = run_preflight_zk_self_test(
        draw_id=updated.draw_id,
        participants=participants,
        entries=updated.entries,
        pins_by_giver_id=pins,
        master_key=master_key,
        pbkdf2_iterations=iterations,
    )
    updated.manifest_hash = compute_manifest_hash(
        draw_id=updated.draw_id,
        environment=updated.environment,
        created_at=updated.created_at,
        entries=updated.entries,
    )
    return updated


async def prepare_swap(
    manifest: DrawManifest,
    plan: SwapPlan,
    settings: AppSettings,
    *,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> DrawManifest:
    """Rebuild the affected assignments off the event loop and verify the full draw."""
    _check_enabled(settings, manifest)
    if plan.confirmation != _confirmation(manifest, plan.order):
        raise SwapError("Draw changed. Preview again.")
    master_key = settings.master_encryption_key.get_secret_value()
    pins = await resolve_manifest_pins(
        manifest, master_key=master_key, pbkdf2_iterations=pbkdf2_iterations
    )
    if len(pins) != len(manifest.entries):
        raise SwapError("The PIN records are incomplete.")
    return await asyncio.to_thread(_rebuild, manifest, plan, pins, master_key, pbkdf2_iterations)


async def confirm_swap(
    repository: BaseManifestRepository,
    manifest: DrawManifest,
    plan: SwapPlan,
    confirmation: str,
    settings: AppSettings,
    *,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> None:
    """Require the exact reviewed rotation and reject stale or repeated submissions."""
    if not confirmation or confirmation != plan.confirmation:
        raise ManifestOverwriteError("Draw or selection changed. Preview again.")
    updated = await prepare_swap(manifest, plan, settings, pbkdf2_iterations=pbkdf2_iterations)
    await repository.replace_pairings(manifest, updated, plan.order)
