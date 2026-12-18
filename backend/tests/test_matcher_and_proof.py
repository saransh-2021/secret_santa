"""TDD tests for Base62 PINs, dual-lock AES-GCM crypto, Hamiltonian matcher, and ZK self-test."""

from __future__ import annotations

from datetime import datetime

import pytest
from pydantic import SecretStr

from backend.constants import (
    AES_NONCE_BYTES,
    BASE62_ALPHABET,
    BASE62_PIN_LENGTH,
    KDF_SALT_BYTES,
    MANIFEST_ENVELOPE_AAD,
    PBKDF2_ITERATIONS,
    REGISTRATIONS_ENVELOPE_AAD,
    UNIFORM_PAYLOAD_BYTES,
    AppEnv,
)
from backend.models.domain import (
    EncryptedBlob,
    ParticipantInput,
    RecipientPayload,
    compute_manifest_hash,
)
from backend.security.crypto import (
    CryptoDecryptionError,
    compute_match_commitment_hash,
    decrypt_json_envelope,
    decrypt_manifest_envelope,
    decrypt_participant_pin,
    decrypt_recipient_payload,
    decrypt_registration_contact,
    decrypt_registrations_envelope,
    decrypt_registrations_state_envelope,
    encrypt_json_envelope,
    encrypt_participant_pin,
    encrypt_recipient_payload,
    encrypt_registration_contact,
    encrypt_registrations_envelope,
    generate_base62_pin,
    verify_match_commitment_hash,
)
from backend.services.matcher import (
    UnsafeTestSeedError,
    ZeroKnowledgeProofError,
    build_single_cycle_pairs,
    generate_verified_draw,
    run_preflight_zk_self_test,
    verify_pairing_invariants,
)
from backend.settings import AppSettings


def _make_participants(count: int) -> list[ParticipantInput]:
    return [
        ParticipantInput(
            giver_id=f"p_{i:03d}",
            name=f"Participant {i:03d}",
            email=f"person{i:03d}@example.com",
            address=f"{100 + i} Evergreen Terrace, Block {i}",
            phone=f"98765{i:05d}",
            interests=f"Interest {i}" if i % 2 == 0 else "",
            please_avoid=f"Avoid {i}" if i % 3 == 0 else "",
        )
        for i in range(1, count + 1)
    ]


def test_generated_draw_timestamps_round_trip_through_bson_dates() -> None:
    """Generated timestamps use millisecond precision before manifest hashing."""
    settings = AppSettings(deterministic_seed=7)
    bundle = generate_verified_draw(_make_participants(3), settings, pbkdf2_iterations=1_000)
    created = datetime.fromisoformat(bundle.manifest.created_at)
    verified = datetime.fromisoformat(bundle.manifest.proof_report.verified_at)
    assert created.microsecond % 1000 == 0
    assert verified.microsecond % 1000 == 0


def test_registration_contact_is_sealed_and_bound_to_environment_and_giver() -> None:
    """Relational signup contact fields remain opaque and cannot move between row keys."""
    participant = _make_participants(1)[0]
    master_key = "m" * 48
    blob = encrypt_registration_contact(
        participant,
        master_key,
        environment=AppEnv.TEST,
        iterations=1_000,
    )
    packed = bytes.fromhex(blob.salt_hex + blob.nonce_hex + blob.ciphertext_hex)
    for value in (
        participant.address,
        participant.phone,
        participant.interests,
        participant.please_avoid,
        participant.name,
        participant.email,
    ):
        if value:
            assert value.encode() not in packed
    contact = decrypt_registration_contact(
        blob,
        master_key,
        environment=AppEnv.TEST,
        giver_id=participant.giver_id,
        iterations=1_000,
    )
    assert contact.model_dump() == participant.model_dump(exclude={"giver_id", "name", "email"})
    with pytest.raises(CryptoDecryptionError):
        decrypt_registration_contact(
            blob,
            master_key,
            environment=AppEnv.TEST,
            giver_id="p_other",
            iterations=1_000,
        )


def test_base62_pin_and_full_210k_dual_lock_uniform_ciphertext() -> None:
    """Verify 210,000-iteration PBKDF2 + AES-GCM uniform 512-byte padding and AAD binding."""
    pin = generate_base62_pin()
    assert len(pin) == BASE62_PIN_LENGTH
    assert all(ch in BASE62_ALPHABET for ch in pin)

    short_payload = RecipientPayload(
        name="Jo",
        email="jo@example.com",
        address="1 A St",
        phone="9876543210",
    )
    long_payload = RecipientPayload(
        name="Participant With A Much Longer Display Name",
        email="longer.participant.name@example.com",
        address="742 Evergreen Terrace, Apartment 12B, Building North-West, Pin 560001",
        phone="+91 98765-43210",
        interests="Mechanical keyboards, fountain pens, sci-fi novels, specialty coffee",
        please_avoid="Scented candles, mugs",
    )

    aad = b"draw-2026:p_001"
    blob_short = encrypt_recipient_payload(
        short_payload,
        pin,
        iterations=PBKDF2_ITERATIONS,
        associated_data=aad,
    )
    blob_long = encrypt_recipient_payload(
        long_payload,
        "master-encryption-secret-key-2026-xyz",
        iterations=PBKDF2_ITERATIONS,
        associated_data=aad,
    )

    # Traffic-analysis resistance: both ciphertexts have identical byte length (512 + 16 GCM tag)
    assert len(bytes.fromhex(blob_short.ciphertext_hex)) == UNIFORM_PAYLOAD_BYTES + 16
    assert len(bytes.fromhex(blob_long.ciphertext_hex)) == UNIFORM_PAYLOAD_BYTES + 16
    assert len(bytes.fromhex(blob_short.salt_hex)) == KDF_SALT_BYTES
    assert len(bytes.fromhex(blob_short.nonce_hex)) == AES_NONCE_BYTES
    assert blob_short.salt_hex != blob_long.salt_hex
    assert blob_short.nonce_hex != blob_long.nonce_hex

    assert (
        decrypt_recipient_payload(
            blob_short,
            pin,
            iterations=PBKDF2_ITERATIONS,
            associated_data=aad,
        )
        == short_payload
    )

    # Wrong PIN or swapped giver AAD fails closed
    with pytest.raises(CryptoDecryptionError):
        decrypt_recipient_payload(
            blob_short,
            "WrongPin1",
            iterations=PBKDF2_ITERATIONS,
            associated_data=aad,
        )
    with pytest.raises(CryptoDecryptionError):
        decrypt_recipient_payload(
            blob_short,
            pin,
            iterations=PBKDF2_ITERATIONS,
            associated_data=b"draw-2026:p_002",
        )


def test_commitment_hash_constant_time_verification() -> None:
    """Verify SHA-256 commitment hash matches exact canonical specification."""
    payload = RecipientPayload(
        name="johndoe",
        email="johndoe@example.com",
        address="101 Oak St",
        phone="9876543210",
        interests="Chess",
        please_avoid="Nuts",
    )
    digest = compute_match_commitment_hash(
        draw_id="draw-001",
        giver_id="p_001",
        payload=payload,
        salt_hex="ab" * 16,
    )
    assert verify_match_commitment_hash(
        expected_hash=digest,
        draw_id="draw-001",
        giver_id="p_001",
        payload=payload,
        salt_hex="ab" * 16,
    )
    assert not verify_match_commitment_hash(
        expected_hash=digest,
        draw_id="draw-001",
        giver_id="p_002",
        payload=payload,
        salt_hex="ab" * 16,
    )


def test_500_randomized_property_runs_satisfy_single_cycle_invariants() -> None:
    """Property test: 500 randomized runs across N=3..35 satisfy all Hamiltonian invariants."""
    for run_idx in range(500):
        size = 3 + (run_idx % 33)
        participants = _make_participants(size)
        pairs = build_single_cycle_pairs(participants)
        pair_ids = [(giver.giver_id, recipient.giver_id) for giver, recipient in pairs]

        bijection, no_self, no_mutual, single_cycle, cycle_len = verify_pairing_invariants(pair_ids)
        assert bijection is True
        assert no_self is True
        assert no_mutual is True
        assert single_cycle is True
        assert cycle_len == size


def test_disjoint_subcycles_and_mutual_swaps_rejected_by_verifier() -> None:
    """Verify two disjoint sub-cycles (e.g., 2+3=5) or self-matches fail cycle verification."""
    # Two disjoint cycles: (p_1 <-> p_2) and (p_3 -> p_4 -> p_5 -> p_3)
    disjoint = [
        ("p_1", "p_2"),
        ("p_2", "p_1"),
        ("p_3", "p_4"),
        ("p_4", "p_5"),
        ("p_5", "p_3"),
    ]
    bijection, no_self, no_mutual, single_cycle, cycle_len = verify_pairing_invariants(disjoint)
    assert bijection is True
    assert no_self is True
    assert no_mutual is False
    assert single_cycle is False
    assert cycle_len == 2

    # Two disjoint 3-cycles (no mutual swaps, yet NOT a single Hamiltonian cycle of N=6!)
    two_triangles = [
        ("p_1", "p_2"),
        ("p_2", "p_3"),
        ("p_3", "p_1"),
        ("p_4", "p_5"),
        ("p_5", "p_6"),
        ("p_6", "p_4"),
    ]
    bijection6, no_self6, no_mutual6, single_cycle6, cycle_len6 = verify_pairing_invariants(
        two_triangles
    )
    assert bijection6 is True
    assert no_self6 is True
    assert no_mutual6 is True
    assert single_cycle6 is False
    assert cycle_len6 == 3


def test_seeded_draw_refuses_non_test_addresses_without_naming_them() -> None:
    """A seed with real-looking addresses stops the draw; reserved test domains still work."""
    participants = _make_participants(4)
    participants[1] = participants[1].model_copy(update={"email": "johndoe@mail.santa"})
    seeded = AppSettings(app_env=AppEnv.TEST, deterministic_seed=7)

    with pytest.raises(UnsafeTestSeedError, match="1 participant") as refused:
        generate_verified_draw(participants, seeded, pbkdf2_iterations=1_000)
    assert "johndoe" not in str(refused.value)

    participants[1] = participants[1].model_copy(update={"email": "johndoe@santa.test"})
    assert generate_verified_draw(participants, seeded, pbkdf2_iterations=1_000).manifest
    unseeded = AppSettings(app_env=AppEnv.TEST)
    participants[1] = participants[1].model_copy(update={"email": "johndoe@mail.santa"})
    assert generate_verified_draw(participants, unseeded, pbkdf2_iterations=1_000).manifest


def test_generate_verified_draw_and_fail_closed_preflight_self_test() -> None:
    """End-to-end draw generation verifies dual locks, unique salts/nonces, and fail-closed test."""
    participants = _make_participants(8)
    master_key = "m" * 40
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=12345,
    )

    bundle = generate_verified_draw(
        participants,
        settings,
        pbkdf2_iterations=1_000,
    )
    assert bundle.manifest.verify_integrity() is True
    assert bundle.manifest.proof_report.all_passed is True
    assert bundle.manifest.proof_report.cycle_length == 8
    assert len(bundle.pins_by_giver_id) == 8

    # Ensure zero salt or nonce reuse across all user and fallback blobs
    all_salts: set[str] = set()
    all_nonces: set[str] = set()
    for entry in bundle.manifest.entries:
        all_salts.add(entry.user_encrypted_blob.salt_hex)
        all_salts.add(entry.fallback_encrypted_blob.salt_hex)
        all_salts.add(entry.commitment_salt_hex)
        all_nonces.add(entry.user_encrypted_blob.nonce_hex)
        all_nonces.add(entry.fallback_encrypted_blob.nonce_hex)
    assert len(all_salts) == 8 * 3
    assert len(all_nonces) == 8 * 2

    # Corrupting 1 PIN or 1 fallback blob causes pre-flight ZK self-test to abort (fail-closed)
    bad_pins = dict(bundle.pins_by_giver_id)
    bad_pins["p_001"] = "00000000"
    with pytest.raises(ZeroKnowledgeProofError):
        run_preflight_zk_self_test(
            draw_id=bundle.manifest.draw_id,
            participants=participants,
            entries=bundle.manifest.entries,
            pins_by_giver_id=bad_pins,
            master_key=master_key,
            pbkdf2_iterations=1_000,
        )

    tampered_entries = [e.model_copy(deep=True) for e in bundle.manifest.entries]
    tampered_entries[2] = tampered_entries[2].model_copy(
        update={
            "fallback_encrypted_blob": EncryptedBlob(
                salt_hex=tampered_entries[2].fallback_encrypted_blob.salt_hex,
                nonce_hex=tampered_entries[2].fallback_encrypted_blob.nonce_hex,
                ciphertext_hex="00" * (UNIFORM_PAYLOAD_BYTES + 16),
            )
        }
    )
    with pytest.raises(ZeroKnowledgeProofError):
        run_preflight_zk_self_test(
            draw_id=bundle.manifest.draw_id,
            participants=participants,
            entries=tampered_entries,
            pins_by_giver_id=bundle.pins_by_giver_id,
            master_key=master_key,
            pbkdf2_iterations=1_000,
        )


def test_encrypted_pin_vault_and_backward_compatibility() -> None:
    """Verify PINs are encrypted in DrawManifest via MASTER_ENCRYPTION_KEY & backward-compatible."""
    participants = _make_participants(5)
    master_key = "m" * 40
    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=999,
    )

    bundle = generate_verified_draw(
        participants,
        settings,
        pbkdf2_iterations=1_000,
    )

    for entry in bundle.manifest.entries:
        assert entry.pin_encrypted_blob is not None
        decrypted_pin = decrypt_participant_pin(
            entry.pin_encrypted_blob,
            master_key,
            draw_id=bundle.manifest.draw_id,
            giver_id=entry.giver_id,
            iterations=1_000,
        )
        assert decrypted_pin == bundle.pins_by_giver_id[entry.giver_id]

        # Wrong master key or wrong giver_id AAD fails closed
        with pytest.raises(CryptoDecryptionError):
            decrypt_participant_pin(
                entry.pin_encrypted_blob,
                "wrong-master-key",
                draw_id=bundle.manifest.draw_id,
                giver_id=entry.giver_id,
                iterations=1_000,
            )
        with pytest.raises(CryptoDecryptionError):
            decrypt_participant_pin(
                entry.pin_encrypted_blob,
                master_key,
                draw_id=bundle.manifest.draw_id,
                giver_id="p_999",
                iterations=1_000,
            )

    # Roundtrip direct helper
    custom_pin_blob = encrypt_participant_pin(
        "Ab12Cd34",
        master_key,
        draw_id="draw-x",
        giver_id="p_001",
        iterations=1_000,
    )
    assert (
        decrypt_participant_pin(
            custom_pin_blob,
            master_key,
            draw_id="draw-x",
            giver_id="p_001",
            iterations=1_000,
        )
        == "Ab12Cd34"
    )

    # Backward compatibility: legacy entries with pin_encrypted_blob=None verify cleanly
    legacy_entries = [
        e.model_copy(update={"pin_encrypted_blob": None}) for e in bundle.manifest.entries
    ]
    legacy_hash = compute_manifest_hash(
        draw_id=bundle.manifest.draw_id,
        environment=bundle.manifest.environment,
        created_at=bundle.manifest.created_at,
        entries=legacy_entries,
    )
    legacy_manifest = bundle.manifest.model_copy(
        update={"entries": legacy_entries, "manifest_hash": legacy_hash}
    )
    assert legacy_manifest.verify_integrity() is True


def test_json_envelope_aad_isolation_and_legacy_registrations_compatibility() -> None:
    """Shared JSON envelope helpers enforce domain AAD separation and legacy list formats."""
    participants = _make_participants(3)
    master_key = "k" * 40

    reg_env = encrypt_registrations_envelope(
        participants,
        master_key,
        registration_open=False,
        iterations=1_000,
    )
    restored_list, is_open = decrypt_registrations_state_envelope(
        reg_env,
        master_key,
        iterations=1_000,
    )
    assert restored_list == participants
    assert is_open is False
    assert decrypt_registrations_envelope(reg_env, master_key, iterations=1_000) == participants

    # Cross-domain AAD swap (trying to decrypt registrations envelope as a manifest) fails closed
    with pytest.raises(CryptoDecryptionError):
        decrypt_manifest_envelope(reg_env, master_key, iterations=1_000)
    with pytest.raises(CryptoDecryptionError):
        decrypt_json_envelope(
            reg_env,
            master_key,
            associated_data=MANIFEST_ENVELOPE_AAD,
            iterations=1_000,
        )

    # Legacy registrations envelope storing a bare JSON list defaults registration_open=True
    legacy_list_env = encrypt_json_envelope(
        [p.model_dump(mode="json") for p in participants],
        master_key,
        associated_data=REGISTRATIONS_ENVELOPE_AAD,
        iterations=1_000,
    )
    legacy_restored, legacy_open = decrypt_registrations_state_envelope(
        legacy_list_env,
        master_key,
        iterations=1_000,
    )
    assert legacy_restored == participants
    assert legacy_open is True
