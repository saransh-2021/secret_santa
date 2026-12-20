"""Single-cycle Hamiltonian matcher and fail-closed Zero-Knowledge Proof self-test."""

from __future__ import annotations

import random
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from backend.constants import MIN_PARTICIPANTS, PBKDF2_ITERATIONS
from backend.models.domain import (
    DrawManifest,
    EncryptedEntry,
    ParticipantInput,
    ProofReport,
    RecipientPayload,
    compute_manifest_hash,
)
from backend.security.crypto import (
    CryptoDecryptionError,
    build_entry_aad,
    compute_match_commitment_hash,
    decrypt_participant_pin,
    decrypt_recipient_payload,
    encrypt_participant_pin,
    encrypt_recipient_payload,
    generate_base62_pin,
    generate_commitment_salt_hex,
    verify_match_commitment_hash,
)
from backend.security.sanitize import is_reserved_test_email
from backend.services.progress import track
from backend.settings import AppSettings


class SingleCyclePairingError(RuntimeError):
    """Raised when participant inputs cannot form a valid single Hamiltonian cycle."""


class ZeroKnowledgeProofError(RuntimeError):
    """Raised when pre-flight zero-knowledge self-test detects any invariant failure."""


class UnsafeTestSeedError(RuntimeError):
    """Raised when DETERMINISTIC_SEED would make a draw of real participants predictable."""


def reject_seed_with_real_participants(
    participants: Sequence[ParticipantInput], settings: AppSettings
) -> None:
    """Refuse a seeded draw unless every address is reserved for testing; report only a count."""
    if settings.deterministic_seed is None:
        return
    real = sum(1 for person in participants if not is_reserved_test_email(person.email))
    if real:
        msg = (
            f"DETERMINISTIC_SEED is set, but {real} participant email address(es) are not test "
            "addresses (example.com, .test). A seeded draw is predictable, so nothing was "
            "saved. Remove DETERMINISTIC_SEED and run the draw again."
        )
        raise UnsafeTestSeedError(msg)


@dataclass(frozen=True)
class DrawGenerationBundle:
    """Immutable output of draw generation containing the verified manifest and private PIN map."""

    manifest: DrawManifest
    pins_by_giver_id: dict[str, str]


def verify_pairing_invariants(
    pairs: Sequence[tuple[str, str]],
) -> tuple[bool, bool, bool, bool, int]:
    """Verify bijection, 0 self-matches, 0 mutual swaps (N>2), and single cycle of length N."""
    total = len(pairs)
    if total < MIN_PARTICIPANTS:
        return (False, False, False, False, 0)

    givers = [g for g, _ in pairs]
    recipients = [r for _, r in pairs]
    unique_givers = set(givers)
    unique_recipients = set(recipients)

    bijection = (
        len(givers) == total
        and len(recipients) == total
        and len(unique_givers) == total
        and len(unique_recipients) == total
        and unique_givers == unique_recipients
    )

    zero_self = all(g != r for g, r in pairs)

    mapping = dict(pairs)
    zero_mutual = total <= 2 or all(mapping.get(r) != g for g, r in pairs)

    if not bijection:
        return (bijection, zero_self, zero_mutual, False, 0)

    start_node = givers[0]
    visited: set[str] = set()
    current = start_node
    for _ in range(total):
        if current in visited:
            break
        visited.add(current)
        next_node = mapping.get(current)
        if next_node is None:
            break
        current = next_node

    cycle_len = len(visited)
    single_cycle = cycle_len == total and current == start_node
    return (bijection, zero_self, zero_mutual, single_cycle, cycle_len)


def build_single_cycle_pairs(
    participants: Sequence[ParticipantInput],
    *,
    seed: int | None = None,
    is_live: bool = False,
) -> list[tuple[ParticipantInput, ParticipantInput]]:
    """Arrange all N participants into a single random Hamiltonian loop."""
    if is_live and seed is not None:
        msg = "Deterministic seed is forbidden in LIVE mode."
        raise ValueError(msg)

    total = len(participants)
    if total < MIN_PARTICIPANTS:
        msg = f"At least {MIN_PARTICIPANTS} participants are required for pairing."
        raise SingleCyclePairingError(msg)

    rng: random.Random | secrets.SystemRandom = (
        random.Random(seed) if seed is not None else secrets.SystemRandom()  # noqa: S311
    )
    shuffled = list(participants)
    rng.shuffle(shuffled)

    raw_pairs = [(shuffled[i], shuffled[(i + 1) % total]) for i in range(total)]
    raw_pairs.sort(key=lambda item: item[0].giver_id)

    id_pairs = [(g.giver_id, r.giver_id) for g, r in raw_pairs]
    bijection, zero_self, zero_mutual, single_cycle, cycle_len = verify_pairing_invariants(id_pairs)
    if not (bijection and zero_self and zero_mutual and single_cycle and cycle_len == total):
        msg = "Generated pairing failed single-cycle Hamiltonian verification."
        raise SingleCyclePairingError(msg)

    return raw_pairs


def _verify_entry_pin_blob(
    *,
    entry: EncryptedEntry,
    expected_pin: str,
    draw_id: str,
    master_key: str,
    pbkdf2_iterations: int,
    seen_salts: set[str],
    seen_nonces: set[str],
) -> None:
    """Verify optional pin_encrypted_blob uniqueness and roundtrip decryption."""
    pin_blob = entry.pin_encrypted_blob
    if pin_blob is None:
        return
    if pin_blob.salt_hex in seen_salts:
        msg = "Cryptographic salt reuse detected on PIN vault blob."
        raise ZeroKnowledgeProofError(msg)
    seen_salts.add(pin_blob.salt_hex)
    if pin_blob.nonce_hex in seen_nonces:
        msg = "AES-GCM nonce reuse detected on PIN vault blob."
        raise ZeroKnowledgeProofError(msg)
    seen_nonces.add(pin_blob.nonce_hex)

    try:
        decrypted_pin = decrypt_participant_pin(
            pin_blob,
            master_key,
            draw_id=draw_id,
            giver_id=entry.giver_id,
            iterations=pbkdf2_iterations,
        )
    except CryptoDecryptionError as exc:
        msg = f"PIN vault lock self-test failed for giver '{entry.giver_id}'."
        raise ZeroKnowledgeProofError(msg) from exc
    if decrypted_pin != expected_pin:
        msg = f"PIN vault decrypted mismatch for giver '{entry.giver_id}'."
        raise ZeroKnowledgeProofError(msg)


def run_preflight_zk_self_test(
    *,
    draw_id: str,
    participants: Sequence[ParticipantInput],
    entries: Sequence[EncryptedEntry],
    pins_by_giver_id: dict[str, str],
    master_key: str,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> ProofReport:
    """Decrypt all user & fallback locks in memory and verify all 6 mathematical invariants."""
    total = len(participants)
    if len(entries) != total or len(pins_by_giver_id) != total:
        msg = "Entry count or PIN count does not match participant count."
        raise ZeroKnowledgeProofError(msg)

    participant_by_name = {p.name: p for p in participants}
    if len(participant_by_name) != total:
        msg = "Participant display names must be unique for bijection verification."
        raise ZeroKnowledgeProofError(msg)

    seen_salts: set[str] = set()
    seen_nonces: set[str] = set()
    decrypted_id_pairs: list[tuple[str, str]] = []

    for entry in track("Verifying matches", entries):
        for salt_val in (
            entry.user_encrypted_blob.salt_hex,
            entry.fallback_encrypted_blob.salt_hex,
            entry.commitment_salt_hex,
        ):
            if salt_val in seen_salts:
                msg = "Cryptographic salt reuse detected during pre-flight check."
                raise ZeroKnowledgeProofError(msg)
            seen_salts.add(salt_val)

        for nonce_val in (
            entry.user_encrypted_blob.nonce_hex,
            entry.fallback_encrypted_blob.nonce_hex,
        ):
            if nonce_val in seen_nonces:
                msg = "AES-GCM nonce reuse detected during pre-flight check."
                raise ZeroKnowledgeProofError(msg)
            seen_nonces.add(nonce_val)

        pin = pins_by_giver_id.get(entry.giver_id)
        if not pin:
            msg = f"Missing Base62 PIN for giver '{entry.giver_id}'."
            raise ZeroKnowledgeProofError(msg)

        _verify_entry_pin_blob(
            entry=entry,
            expected_pin=pin,
            draw_id=draw_id,
            master_key=master_key,
            pbkdf2_iterations=pbkdf2_iterations,
            seen_salts=seen_salts,
            seen_nonces=seen_nonces,
        )

        aad = build_entry_aad(draw_id, entry.giver_id)
        try:
            user_payload = decrypt_recipient_payload(
                entry.user_encrypted_blob,
                pin,
                iterations=pbkdf2_iterations,
                associated_data=aad,
            )
        except CryptoDecryptionError as exc:
            msg = f"User PIN lock self-test failed for giver '{entry.giver_id}'."
            raise ZeroKnowledgeProofError(msg) from exc

        try:
            fallback_payload = decrypt_recipient_payload(
                entry.fallback_encrypted_blob,
                master_key,
                iterations=pbkdf2_iterations,
                associated_data=aad,
            )
        except CryptoDecryptionError as exc:
            msg = f"Master fallback lock self-test failed for giver '{entry.giver_id}'."
            raise ZeroKnowledgeProofError(msg) from exc

        if user_payload != fallback_payload:
            msg = f"Dual-lock payload mismatch detected for giver '{entry.giver_id}'."
            raise ZeroKnowledgeProofError(msg)

        if not verify_match_commitment_hash(
            expected_hash=entry.match_commitment_hash,
            draw_id=draw_id,
            giver_id=entry.giver_id,
            payload=user_payload,
            salt_hex=entry.commitment_salt_hex,
        ):
            msg = f"Commitment hash verification failed for giver '{entry.giver_id}'."
            raise ZeroKnowledgeProofError(msg)

        matched_participant = participant_by_name.get(user_payload.name)
        if matched_participant is None:
            msg = "Decrypted recipient does not correspond to a registered participant."
            raise ZeroKnowledgeProofError(msg)
        if (
            user_payload.email != matched_participant.email
            or user_payload.address != matched_participant.address
            or user_payload.phone != matched_participant.phone
        ):
            msg = "Decrypted recipient mandatory contact fields do not match input record."
            raise ZeroKnowledgeProofError(msg)

        decrypted_id_pairs.append((entry.giver_id, matched_participant.giver_id))

    bijection, zero_self, zero_mutual, single_cycle, cycle_len = verify_pairing_invariants(
        decrypted_id_pairs
    )
    report = ProofReport(
        participant_count=total,
        bijection_verified=bijection,
        zero_self_matches=zero_self,
        zero_mutual_swaps=zero_mutual,
        single_cycle_verified=single_cycle,
        cycle_length=cycle_len,
        user_pin_decrypt_verified=True,
        fallback_key_decrypt_verified=True,
        commitment_hashes_verified=True,
        verified_at=_storage_now_iso(),
    )
    if not report.all_passed:
        msg = f"Pre-flight Zero-Knowledge self-test failed invariants: {report.model_dump()}"
        raise ZeroKnowledgeProofError(msg)

    return report


def _storage_now_iso() -> str:
    """Return a UTC timestamp that round-trips through Postgres and BSON dates."""
    now = datetime.now(UTC)
    return now.replace(microsecond=(now.microsecond // 1000) * 1000).isoformat()


def generate_verified_draw(
    participants: Sequence[ParticipantInput],
    settings: AppSettings,
    *,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> DrawGenerationBundle:
    """Create a dual-encrypted single-cycle DrawManifest verified by pre-flight ZK self-test."""
    reject_seed_with_real_participants(participants, settings)
    pairs = build_single_cycle_pairs(
        participants,
        seed=settings.deterministic_seed,
        is_live=settings.is_live,
    )

    now_iso = _storage_now_iso()
    draw_id = f"ss-{datetime.now(UTC).strftime('%Y%m%d')}-{secrets.token_hex(6)}"
    master_key = settings.master_encryption_key.get_secret_value()

    pin_rng: random.Random | secrets.SystemRandom = (
        random.Random(settings.deterministic_seed + 1)  # noqa: S311
        if settings.deterministic_seed is not None and not settings.is_live
        else secrets.SystemRandom()
    )

    entries: list[EncryptedEntry] = []
    pins_by_giver_id: dict[str, str] = {}

    for giver, recipient in track("Encrypting matches", pairs):
        pin = generate_base62_pin(rng=pin_rng)
        pins_by_giver_id[giver.giver_id] = pin

        payload = RecipientPayload(
            name=recipient.name,
            email=recipient.email,
            address=recipient.address,
            phone=recipient.phone,
            interests=recipient.interests,
            please_avoid=recipient.please_avoid,
        )
        aad = build_entry_aad(draw_id, giver.giver_id)

        user_blob = encrypt_recipient_payload(
            payload,
            pin,
            iterations=pbkdf2_iterations,
            associated_data=aad,
        )
        fallback_blob = encrypt_recipient_payload(
            payload,
            master_key,
            iterations=pbkdf2_iterations,
            associated_data=aad,
        )
        pin_blob = encrypt_participant_pin(
            pin,
            master_key,
            draw_id=draw_id,
            giver_id=giver.giver_id,
            iterations=pbkdf2_iterations,
        )
        commitment_salt_hex = generate_commitment_salt_hex()
        commitment_hash = compute_match_commitment_hash(
            draw_id=draw_id,
            giver_id=giver.giver_id,
            payload=payload,
            salt_hex=commitment_salt_hex,
        )

        entries.append(
            EncryptedEntry(
                giver_id=giver.giver_id,
                giver_name=giver.name,
                giver_email=giver.email,
                user_encrypted_blob=user_blob,
                fallback_encrypted_blob=fallback_blob,
                pin_encrypted_blob=pin_blob,
                commitment_salt_hex=commitment_salt_hex,
                match_commitment_hash=commitment_hash,
            )
        )

    proof_report = run_preflight_zk_self_test(
        draw_id=draw_id,
        participants=participants,
        entries=entries,
        pins_by_giver_id=pins_by_giver_id,
        master_key=master_key,
        pbkdf2_iterations=pbkdf2_iterations,
    )

    manifest_hash = compute_manifest_hash(
        draw_id=draw_id,
        environment=settings.app_env,
        created_at=now_iso,
        entries=entries,
    )
    manifest = DrawManifest(
        draw_id=draw_id,
        environment=settings.app_env,
        created_at=now_iso,
        event_title=settings.event_title,
        budget_label=settings.budget_label,
        dispatch_date_label=settings.dispatch_date_label,
        arrival_date_label=settings.arrival_date_label,
        reveal_date_label=settings.reveal_date_label,
        proof_report=proof_report,
        entries=entries,
        manifest_hash=manifest_hash,
    )
    if not manifest.verify_integrity():
        msg = "Generated DrawManifest failed final integrity hash verification."
        raise ZeroKnowledgeProofError(msg)

    return DrawGenerationBundle(manifest=manifest, pins_by_giver_id=pins_by_giver_id)
