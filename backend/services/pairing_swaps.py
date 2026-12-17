"""Preview and verify organizer rotations without publishing participant secrets."""

import asyncio
import hashlib
from dataclasses import dataclass
from secrets import choice

from itsdangerous import BadData, URLSafeSerializer

from backend.constants import (
    MAX_PARTICIPANTS,
    MAX_SIGNED_TOKEN_LENGTH,
    PAIRING_SWAP_SIZE,
    PBKDF2_ITERATIONS,
)
from backend.database import ManifestOverwriteError, ManifestRepository
from backend.models.domain import (
    DrawManifest,
    ParticipantInput,
    RecipientPayload,
    compute_manifest_hash,
)
from backend.security.crypto import (
    build_entry_aad,
    compute_match_commitment_hash,
    encrypt_recipient_payload,
    generate_commitment_salt_hex,
)
from backend.services.campaigns import (
    decrypt_pairings_map,
    decrypt_verified_fallback_payload_sync,
    resolve_manifest_pins,
)
from backend.services.matcher import run_preflight_zk_self_test, verify_pairing_invariants
from backend.settings import AppSettings


class SwapError(ValueError):
    """A safe explanation of why an organizer cannot perform the requested swap."""


@dataclass(frozen=True)
class PairingRow:
    """One giver's current recipient name and whether the pairing may change."""

    giver_id: str
    giver: str
    recipient: str
    eligible: bool


@dataclass(frozen=True)
class SwapPlan:
    """A previewed three-way rotation with its signed confirmation code."""

    rows: tuple[PairingRow, ...]
    order: tuple[str, ...]
    confirmation: str
    recipients: tuple[str, ...] = ()

    @property
    def sources(self) -> dict[str, str]:
        """Map each affected giver to the giver whose recipient they take over."""
        return _rotation(self.order)

    @property
    def changes(self) -> list[tuple[PairingRow, str]]:
        """Return the old and proposed recipients for exactly the affected givers."""
        by_id = {row.giver_id: row for row in self.rows}
        return [(by_id[giver], by_id[source].recipient) for giver, source in self.sources.items()]


def _rotation(order: tuple[str, ...]) -> dict[str, str]:
    """Map each giver in the order to the next one, wrapping at the end."""
    return dict(zip(order, order[1:] + order[:1], strict=True))


def _check_enabled(settings: AppSettings, manifest: DrawManifest) -> None:
    """Refuse swaps when disabled or when the draw fails integrity or environment checks."""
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


def _preview_signer(
    manifest: DrawManifest, settings: AppSettings, giver: str, recipients: tuple[str, ...]
) -> URLSafeSerializer:
    """Build a signer bound to this draw, giver and shortlist so old previews go stale."""
    scope = hashlib.sha256(manifest.model_dump_json().encode())
    for participant in (giver, *recipients):
        scope.update(b"\x00" + participant.encode())
    return URLSafeSerializer(
        settings.admin_session_secret.get_secret_value(), salt=b"pairing-preview:" + scope.digest()
    )


def _reviewed_order(signer: URLSafeSerializer, code: str) -> tuple[str, ...]:
    """Verify a preview code and return its giver order, or fail as stale."""
    stale = "The draw or selection changed. Preview again."
    if not code or len(code) > MAX_SIGNED_TOKEN_LENGTH:
        raise ManifestOverwriteError(stale)
    try:
        order = signer.loads(code)
    except BadData as exc:
        raise ManifestOverwriteError(stale) from exc
    if (
        not isinstance(order, list)
        or len(order) != PAIRING_SWAP_SIZE
        or not all(isinstance(item, str) for item in order)
    ):
        raise ManifestOverwriteError(stale)
    return tuple(order)


def _assignments(rows: tuple[PairingRow, ...]) -> dict[str, str]:
    """Turn rows into a giver id to recipient id map and check it is one full loop."""
    ids = {row.giver: row.giver_id for row in rows}
    if len(ids) != len(rows) or any(row.recipient not in ids for row in rows):
        raise SwapError("Participant identities are inconsistent.")
    mapping = {row.giver_id: ids[row.recipient] for row in rows}
    if not all(verify_pairing_invariants(list(mapping.items()))[:4]):
        raise SwapError("The draw must contain one complete loop.")
    return mapping


def _valid_rotation(original: dict[str, str], order: tuple[str, ...]) -> bool:
    """Check that applying the rotation still leaves one valid loop."""
    mapping = original.copy()
    for giver, source in _rotation(order).items():
        mapping[giver] = original[source]
    return all(verify_pairing_invariants(list(mapping.items()))[:4])


async def plan_reroll(
    manifest: DrawManifest,
    giver: str,
    settings: AppSettings,
    *,
    recipients: tuple[str, ...] | None = None,
    confirmation: str | None = None,
    previous: str | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> SwapPlan:
    """Choose uniformly among reachable recipients, then among their valid helpers."""
    _check_enabled(settings, manifest)
    if recipients is not None and (not recipients or len(recipients) > MAX_PARTICIPANTS):
        raise SwapError("Choose at least one recipient for the shortlist.")
    allowed = tuple(sorted(set(recipients or ())))
    entries = {entry.giver_id: entry for entry in manifest.entries}
    if giver not in entries or not set(allowed).issubset(entries):
        raise SwapError("Choose a giver and recipients from the current draw.")
    signer = _preview_signer(manifest, settings, giver, allowed)
    if confirmation is not None and previous is not None:
        raise SwapError("Choose either reroll or confirm.")
    code = confirmation if confirmation is not None else previous
    reviewed = _reviewed_order(signer, code) if code is not None else None
    if not entries[giver].swap_eligible:
        raise SwapError("This giver's assignment is locked.")
    if any(entry.pin_encrypted_blob is None for entry in manifest.entries):
        raise SwapError("This draw lacks the encrypted PIN records needed for verification.")
    rows = await pairing_rows(manifest, settings, pbkdf2_iterations=pbkdf2_iterations)
    original = _assignments(rows)

    # Cutting three outgoing edges preserves one cycle only in their order around the loop.
    helpers: list[str] = []
    cursor = giver
    for _ in range(len(original) - 1):
        cursor = original[cursor]
        if entries[cursor].swap_eligible:
            helpers.append(cursor)
    sources = {
        original[source]: index
        for index, source in enumerate(helpers[:-1])
        if not allowed or original[source] in allowed
    }
    if not sources:
        raise SwapError("No eligible three-way rotation matches this selection.")
    if reviewed is not None:
        primary, source, third = reviewed
        index = sources.get(original.get(source, ""))
        if primary != giver or index is None or third not in helpers[index + 1 :]:
            raise ManifestOverwriteError("This preview is no longer valid.")
    if confirmation is not None and reviewed is not None:
        order = reviewed
    else:
        if reviewed is not None and len(sources) > 1:
            del sources[original[reviewed[1]]]
        recipient = choice(tuple(sources))
        index = sources[recipient]
        candidates = helpers[index + 1 :]
        if reviewed is not None and helpers[index] == reviewed[1] and len(candidates) > 1:
            candidates.remove(reviewed[2])
        order = (giver, helpers[index], choice(candidates))
    if not _valid_rotation(original, order):
        raise SwapError("No valid three-way rotation preserves the single loop.")
    return SwapPlan(rows, order, signer.dumps(order), allowed)


def _rebuild(
    manifest: DrawManifest, plan: SwapPlan, pins: dict[str, str], master_key: str, iterations: int
) -> DrawManifest:
    """Copy the manifest with re-encrypted entries, a fresh proof and a new hash."""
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
    if plan.confirmation != _preview_signer(
        manifest, settings, plan.order[0], plan.recipients
    ).dumps(plan.order):
        raise SwapError("Draw changed. Preview again.")
    master_key = settings.master_encryption_key.get_secret_value()
    pins = await resolve_manifest_pins(
        manifest, master_key=master_key, pbkdf2_iterations=pbkdf2_iterations
    )
    if len(pins) != len(manifest.entries):
        raise SwapError("The PIN records are incomplete.")
    return await asyncio.to_thread(_rebuild, manifest, plan, pins, master_key, pbkdf2_iterations)


async def confirm_swap(
    repository: ManifestRepository,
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
