"""TDD tests for domain models and immutable GitHub Gist / local manifest repositories."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from backend.constants import (
    GIST_MANIFEST_FILENAME,
    HTTP_CONNECT_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    AppEnv,
    ParticipantStatus,
)
from backend.models.domain import (
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    ProofReport,
    compute_manifest_hash,
)
from backend.repositories.exceptions import is_retryable_http_status
from backend.repositories.gist_store import (
    GitHubGistRepository,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    ManifestStorageError,
    validate_update_preserves_immutability,
)
from backend.security.crypto import (
    CryptoDecryptionError,
    decrypt_manifest_envelope,
    encrypt_manifest_envelope,
)
from backend.settings import AppSettings
from backend.tests.conftest import MockGistBackend

TEST_GIST_MASTER_KEY = "m" * 40


def _sample_manifest(draw_id: str = "draw-2026-001", count: int = 5) -> DrawManifest:
    entries: list[EncryptedEntry] = []
    for idx in range(count):
        gid = f"p_{idx + 1:03d}"
        entries.append(
            EncryptedEntry(
                giver_id=gid,
                giver_name=f"Participant {idx + 1}",
                giver_email=f"user{idx + 1}@example.com",
                user_encrypted_blob=EncryptedBlob(
                    salt_hex=f"{idx + 1:032x}",
                    nonce_hex=f"{idx + 1:024x}",
                    ciphertext_hex="aa" * 64,
                ),
                fallback_encrypted_blob=EncryptedBlob(
                    salt_hex=f"{idx + 101:032x}",
                    nonce_hex=f"{idx + 101:024x}",
                    ciphertext_hex="bb" * 64,
                ),
                commitment_salt_hex=f"{idx + 201:032x}",
                match_commitment_hash=f"{idx + 301:064x}",
            )
        )
    proof = ProofReport(
        participant_count=count,
        bijection_verified=True,
        zero_self_matches=True,
        zero_mutual_swaps=True,
        single_cycle_verified=True,
        cycle_length=count,
        user_pin_decrypt_verified=True,
        fallback_key_decrypt_verified=True,
        commitment_hashes_verified=True,
        verified_at="2026-12-01T10:00:00+00:00",
    )
    manifest_hash = compute_manifest_hash(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at="2026-12-01T10:00:00+00:00",
        entries=entries,
    )
    return DrawManifest(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at="2026-12-01T10:00:00+00:00",
        event_title="Secret Santa 2026",
        budget_label="Rs 500/-",
        dispatch_date_label="Dec 15th",
        reveal_date_label="Dec 22nd",
        proof_report=proof,
        entries=entries,
        manifest_hash=manifest_hash,
    )


def test_dispatch_answer_is_compatible_with_existing_manifests() -> None:
    """Keep old manifests readable and dispatch answers outside pairing integrity."""
    manifest = _sample_manifest()
    legacy = manifest.model_dump(mode="json")
    for entry in legacy["entries"]:
        del entry["dispatched"]
    restored = DrawManifest.model_validate(legacy)
    assert restored.entries[0].dispatched is None
    restored.entries[0].dispatched = True
    assert restored.verify_integrity()
    assert (
        DrawManifest.model_validate_json(restored.model_dump_json()).entries[0].dispatched is True
    )


async def test_github_gist_repository_timeouts_and_roundtrip() -> None:
    """Verify explicit HTTP timeouts and clean Gist read/write roundtrip."""
    gist_state: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            files_payload = (
                {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}}
                if "content" in gist_state
                else {}
            )
            return httpx.Response(200, json={"id": "gist_123", "files": files_payload})
        if request.method == "PATCH":
            body = json.loads(request.content.decode("utf-8"))
            gist_state["content"] = body["files"][GIST_MANIFEST_FILENAME]["content"]
            return httpx.Response(
                200,
                json={
                    "id": "gist_123",
                    "files": {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}},
                },
            )
        return httpx.Response(405)

    repo = GitHubGistRepository(
        gist_id="gist_123",
        github_token="ghp_mock_token",
        master_encryption_key=TEST_GIST_MASTER_KEY,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(handler),
    )
    assert repo.timeout.connect == HTTP_CONNECT_TIMEOUT
    assert repo.timeout.read == HTTP_READ_TIMEOUT
    assert repo.timeout.write == HTTP_WRITE_TIMEOUT

    assert await repo.fetch_manifest() is None

    manifest = _sample_manifest()
    await repo.initialize_manifest(manifest)

    # Verify raw Gist content is strictly an encrypted envelope with zero plaintext PII/metadata
    raw_gist_text = gist_state["content"]
    envelope_json = json.loads(raw_gist_text)
    assert set(envelope_json.keys()) == {"v", "salt_hex", "nonce_hex", "ciphertext_hex"}
    assert envelope_json["v"] == 1
    for forbidden_plaintext in (
        "Participant 1",
        "user1@example.com",
        manifest.draw_id,
        manifest.manifest_hash,
        "PENDING",
        "REVEALED",
        "Secret Santa 2026",
    ):
        assert forbidden_plaintext not in raw_gist_text

    loaded = await repo.fetch_manifest()
    assert loaded is not None
    assert loaded.draw_id == manifest.draw_id
    assert loaded.manifest_hash == manifest.manifest_hash
    assert loaded.verify_integrity() is True

    # Wrong master key fails closed when reading the encrypted Gist
    wrong_key_repo = GitHubGistRepository(
        gist_id="gist_123",
        github_token="ghp_mock_token",
        master_encryption_key="w" * 40,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ManifestImmutabilityError):
        await wrong_key_repo.fetch_manifest()


def test_manifest_envelope_encryption_unique_nonces_and_tamper_rejection() -> None:
    """Envelope encryption uses unique random salt/nonce and rejects wrong keys or tampering."""
    manifest = _sample_manifest(draw_id="draw-env-001", count=3)
    env_1 = encrypt_manifest_envelope(manifest, TEST_GIST_MASTER_KEY, iterations=1_000)
    env_2 = encrypt_manifest_envelope(manifest, TEST_GIST_MASTER_KEY, iterations=1_000)

    parsed_1 = json.loads(env_1)
    parsed_2 = json.loads(env_2)
    assert parsed_1["salt_hex"] != parsed_2["salt_hex"]
    assert parsed_1["nonce_hex"] != parsed_2["nonce_hex"]
    assert parsed_1["ciphertext_hex"] != parsed_2["ciphertext_hex"]

    restored = decrypt_manifest_envelope(env_1, TEST_GIST_MASTER_KEY, iterations=1_000)
    assert restored == manifest

    # Wrong key rejected
    with pytest.raises(CryptoDecryptionError):
        decrypt_manifest_envelope(env_1, "wrong-master-key-value", iterations=1_000)

    # Tampered ciphertext rejected
    tampered_obj = dict(parsed_1)
    tampered_obj["ciphertext_hex"] = "00" * 64
    with pytest.raises(CryptoDecryptionError):
        decrypt_manifest_envelope(
            json.dumps(tampered_obj),
            TEST_GIST_MASTER_KEY,
            iterations=1_000,
        )

    # Unsupported version rejected
    bad_ver_obj = dict(parsed_1)
    bad_ver_obj["v"] = 99
    with pytest.raises(CryptoDecryptionError):
        decrypt_manifest_envelope(
            json.dumps(bad_ver_obj),
            TEST_GIST_MASTER_KEY,
            iterations=1_000,
        )


async def test_overwrite_protection_blocks_reinit_without_force() -> None:
    """Refuse overwriting an active manifest unless force_reinitialize=True."""
    repo = MockGistBackend().make_repo(master_key=TEST_GIST_MASTER_KEY)
    first = _sample_manifest(draw_id="draw-001")
    second = _sample_manifest(draw_id="draw-002")

    await repo.initialize_manifest(first)

    with pytest.raises(ManifestOverwriteError):
        await repo.initialize_manifest(second, force_reinitialize=False)

    # Active draw remains untouched
    current = await repo.fetch_manifest()
    assert current is not None
    assert current.draw_id == "draw-001"

    # Explicit force flag permits intentional reinitialization
    await repo.initialize_manifest(second, force_reinitialize=True)
    replaced = await repo.fetch_manifest()
    assert replaced is not None
    assert replaced.draw_id == "draw-002"


async def test_record_reveal_preserves_immutable_cryptographic_fields() -> None:
    """Status updates must never mutate blobs, salts, nonces, commitment hashes, or draw_id."""
    repo = MockGistBackend().make_repo(master_key=TEST_GIST_MASTER_KEY)
    manifest = _sample_manifest()
    await repo.initialize_manifest(manifest)

    before_entry = manifest.entries[0].model_copy(deep=True)

    e1 = await repo.record_reveal("p_001", "2026-12-11T09:00:00+00:00")
    assert e1.status == ParticipantStatus.REVEALED
    assert e1.first_revealed_at == "2026-12-11T09:00:00+00:00"
    assert e1.last_revealed_at == "2026-12-11T09:00:00+00:00"
    assert e1.reveal_count == 1
    assert e1.immutable_fingerprint() == before_entry.immutable_fingerprint()

    e2 = await repo.record_reveal("p_001", "2026-12-11T11:30:00+00:00")
    assert e2.status == ParticipantStatus.REVEALED
    assert e2.first_revealed_at == "2026-12-11T09:00:00+00:00"
    assert e2.last_revealed_at == "2026-12-11T11:30:00+00:00"
    assert e2.reveal_count == 2
    assert e2.immutable_fingerprint() == before_entry.immutable_fingerprint()

    after_manifest = await repo.fetch_manifest()
    assert after_manifest is not None
    assert after_manifest.manifest_hash == manifest.manifest_hash
    validate_update_preserves_immutability(manifest, after_manifest)


async def test_concurrent_reveals_and_transient_gist_retry_merge_cleanly() -> None:
    """Concurrent reveals with transient 502 error must retry and preserve all 5 reveals."""
    gist_state: dict[str, str] = {}
    patch_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal patch_calls
        if request.method == "GET":
            files_payload = (
                {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}}
                if "content" in gist_state
                else {}
            )
            return httpx.Response(200, json={"id": "gist_concurrent", "files": files_payload})
        if request.method == "PATCH":
            patch_calls += 1
            if patch_calls == 2:
                return httpx.Response(502, json={"message": "Bad Gateway"})
            body = json.loads(request.content.decode("utf-8"))
            gist_state["content"] = body["files"][GIST_MANIFEST_FILENAME]["content"]
            return httpx.Response(
                200,
                json={
                    "id": "gist_concurrent",
                    "files": {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}},
                },
            )
        return httpx.Response(405)

    repo = GitHubGistRepository(
        gist_id="gist_concurrent",
        github_token="ghp_mock_token",
        master_encryption_key=TEST_GIST_MASTER_KEY,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(handler),
        retry_base_delay=0.01,
    )
    manifest = _sample_manifest(count=5)
    await repo.initialize_manifest(manifest)

    await asyncio.gather(
        *(repo.record_reveal(f"p_{i:03d}", f"2026-12-11T10:0{i}:00+00:00") for i in range(1, 6))
    )
    # Flush batched reveals (PATCH #2 hits 502 Bad Gateway, retries as PATCH #3 and succeeds)
    assert await repo.flush() is True
    assert patch_calls == 3

    fresh_reader = GitHubGistRepository(
        gist_id="gist_concurrent",
        github_token="ghp_mock_token",
        master_encryption_key=TEST_GIST_MASTER_KEY,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(handler),
    )
    final_manifest = await fresh_reader.fetch_manifest()
    assert final_manifest is not None
    assert all(e.status == ParticipantStatus.REVEALED for e in final_manifest.entries)
    assert all(e.reveal_count == 1 for e in final_manifest.entries)
    validate_update_preserves_immutability(manifest, final_manifest)


async def test_10_rapid_reveals_batch_into_zero_immediate_patches_and_single_flush() -> None:
    """10 rapid reveals produce 0 immediate PATCH calls and 1 grouped PATCH when flushed."""
    gist_state: dict[str, str] = {}
    patch_calls = 0
    get_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal patch_calls, get_calls
        if request.method == "GET":
            get_calls += 1
            files_payload = (
                {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}}
                if "content" in gist_state
                else {}
            )
            return httpx.Response(200, json={"id": "gist_batch10", "files": files_payload})
        if request.method == "PATCH":
            patch_calls += 1
            body = json.loads(request.content.decode("utf-8"))
            gist_state["content"] = body["files"][GIST_MANIFEST_FILENAME]["content"]
            return httpx.Response(
                200,
                json={
                    "id": "gist_batch10",
                    "files": {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}},
                },
            )
        return httpx.Response(405)

    repo = GitHubGistRepository(
        gist_id="gist_batch10",
        github_token="ghp_mock_token",
        master_encryption_key=TEST_GIST_MASTER_KEY,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(handler),
    )
    manifest = _sample_manifest(count=10)
    await repo.initialize_manifest(manifest)

    # Reset counters after initialization
    patch_calls = 0
    get_calls = 0

    for i in range(1, 11):
        await repo.record_reveal(f"p_{i:03d}", f"2026-12-11T12:{i:02d}:00+00:00")

    # Zero immediate PATCH or GET calls during the 10 reveals
    assert patch_calls == 0
    assert get_calls == 0
    assert repo.is_dirty is True

    # Single grouped PATCH when flush runs
    assert await repo.flush() is True
    assert patch_calls == 1
    assert repo.is_dirty is False

    # Idle flush makes 0 API calls
    assert await repo.flush() is False
    assert patch_calls == 1


async def test_periodic_background_sync_and_dirty_retention_on_failure() -> None:
    """Background worker flushes on interval and retains _dirty=True if all retries fail."""
    gist_state: dict[str, str] = {}
    patch_calls = 0
    should_fail = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal patch_calls
        if request.method == "GET":
            files_payload = (
                {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}}
                if "content" in gist_state
                else {}
            )
            return httpx.Response(200, json={"id": "gist_bg", "files": files_payload})
        if request.method == "PATCH":
            patch_calls += 1
            if should_fail:
                return httpx.Response(503, json={"message": "Unavailable"})
            body = json.loads(request.content.decode("utf-8"))
            gist_state["content"] = body["files"][GIST_MANIFEST_FILENAME]["content"]
            return httpx.Response(
                200,
                json={
                    "id": "gist_bg",
                    "files": {GIST_MANIFEST_FILENAME: {"content": gist_state["content"]}},
                },
            )
        return httpx.Response(405)

    repo = GitHubGistRepository(
        gist_id="gist_bg",
        github_token="ghp_mock_token",
        master_encryption_key=TEST_GIST_MASTER_KEY,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(handler),
        max_retries=1,
        retry_base_delay=0.005,
        flush_interval_seconds=0.04,
    )
    await repo.initialize_manifest(_sample_manifest(count=3))
    patch_calls = 0

    # If Gist is down during flush, _dirty remains True so zero reveals are lost
    should_fail = True
    await repo.record_reveal("p_001", "2026-12-11T10:00:00+00:00")
    with pytest.raises(ManifestStorageError):
        await repo.flush()
    assert repo.is_dirty is True

    # Recover Gist and verify periodic background worker flushes automatically
    should_fail = False
    patch_calls = 0
    await repo.start_background_sync()
    try:
        for _ in range(20):
            if not repo.is_dirty:
                break
            await asyncio.sleep(0.02)
        assert repo.is_dirty is False
        assert patch_calls == 1
    finally:
        await repo.stop_background_sync()


async def test_periodic_background_sync_refreshes_clean_cache_on_external_reinit() -> None:
    """When clean (_dirty=False), periodic worker picks up external --force-reinitialize draws."""
    sim = MockGistBackend(gist_id="gist_ext_reinit")
    server_repo = GitHubGistRepository(
        gist_id=sim.gist_id,
        github_token="ghp_mock",
        master_encryption_key=TEST_GIST_MASTER_KEY,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(sim.handler),
        flush_interval_seconds=0.03,
    )
    await server_repo.initialize_manifest(_sample_manifest(draw_id="draw-old", count=2))
    first = await server_repo.fetch_manifest()
    assert first is not None
    assert first.draw_id == "draw-old"

    # External CLI replaces draw with 5 participants
    cli_repo = sim.make_repo(master_key=TEST_GIST_MASTER_KEY)
    await cli_repo.initialize_manifest(
        _sample_manifest(draw_id="draw-new-5", count=5),
        force_reinitialize=True,
    )

    await server_repo.start_background_sync()
    try:
        for _ in range(25):
            current = await server_repo.fetch_manifest()
            if current is not None and current.draw_id == "draw-new-5":
                break
            await asyncio.sleep(0.02)
        refreshed = await server_repo.fetch_manifest()
        assert refreshed is not None
        assert refreshed.draw_id == "draw-new-5"
        assert len(refreshed.entries) == 5
    finally:
        await server_repo.stop_background_sync()


async def test_immutability_guard_detects_any_cryptographic_tampering() -> None:
    """Detect tampering of encrypted blobs, hashes, salts, nonces, or failed proof reports."""
    original = _sample_manifest()

    # Mutate ciphertext
    tampered_cipher = original.model_copy(deep=True)
    tampered_cipher.entries[0] = tampered_cipher.entries[0].model_copy(
        update={
            "user_encrypted_blob": EncryptedBlob(
                salt_hex=original.entries[0].user_encrypted_blob.salt_hex,
                nonce_hex=original.entries[0].user_encrypted_blob.nonce_hex,
                ciphertext_hex="ff" * 64,
            )
        }
    )
    with pytest.raises(ManifestImmutabilityError):
        validate_update_preserves_immutability(original, tampered_cipher)
    assert tampered_cipher.verify_integrity() is False

    # Mutate commitment hash
    tampered_hash = original.model_copy(deep=True)
    tampered_hash.entries[1] = tampered_hash.entries[1].model_copy(
        update={"match_commitment_hash": "0" * 64}
    )
    with pytest.raises(ManifestImmutabilityError):
        validate_update_preserves_immutability(original, tampered_hash)

    # Tampered manifest encrypted inside Gist envelope still fails closed on fetch_manifest()
    sim = MockGistBackend()
    sim.content = encrypt_manifest_envelope(
        tampered_cipher,
        TEST_GIST_MASTER_KEY,
        iterations=1_000,
    )
    repo = sim.make_repo(master_key=TEST_GIST_MASTER_KEY)
    with pytest.raises(ManifestImmutabilityError):
        await repo.fetch_manifest()


async def test_mark_fallback_sent_only_updates_pending_entries() -> None:
    """Fallback status update marks PENDING as FALLBACK_SENT without overwriting REVEALED."""
    repo = MockGistBackend().make_repo(master_key=TEST_GIST_MASTER_KEY)
    manifest = _sample_manifest(count=3)
    await repo.initialize_manifest(manifest)
    await repo.record_reveal("p_001", "2026-12-11T10:00:00+00:00")

    updated = await repo.mark_fallback_sent(
        giver_ids=["p_001", "p_002"],
        sent_at_iso="2026-12-14T18:00:00+00:00",
    )
    statuses = {e.giver_id: e.status for e in updated.entries}
    assert statuses["p_001"] == ParticipantStatus.REVEALED
    assert statuses["p_002"] == ParticipantStatus.FALLBACK_SENT
    assert statuses["p_003"] == ParticipantStatus.PENDING
    validate_update_preserves_immutability(manifest, updated)
    _ = AppSettings(github_gist_id_test="gist_test_1", admin_pin=SecretStr("123456"))


async def test_non_retryable_4xx_fails_fast_while_429_retries_and_shutdown_closes() -> None:
    """Permanent 401/403/404 errors fail on attempt 1; 429 retries; shutdown always closes."""
    assert is_retryable_http_status(401) is False
    assert is_retryable_http_status(403) is False
    assert is_retryable_http_status(404) is False
    assert is_retryable_http_status(408) is True
    assert is_retryable_http_status(429) is True
    assert is_retryable_http_status(503) is True

    patch_calls = 0
    mode = "401"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal patch_calls
        if request.method == "GET":
            return httpx.Response(200, json={"id": "gist_cls", "files": {}})
        patch_calls += 1
        if mode == "401":
            return httpx.Response(401, json={"message": "Bad credentials"})
        if mode == "429" and patch_calls == 1:
            return httpx.Response(429, json={"message": "Rate limit"})
        return httpx.Response(200, json={"id": "gist_cls", "files": {}})

    repo = GitHubGistRepository(
        gist_id="gist_cls",
        github_token="ghp_bad",
        master_encryption_key=TEST_GIST_MASTER_KEY,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(handler),
        max_retries=3,
        retry_base_delay=0.01,
    )
    manifest = _sample_manifest(count=2)

    # 401 fails fast on first attempt without retrying
    with pytest.raises(ManifestStorageError, match="HTTP 401") as exc_info:
        await repo.initialize_manifest(manifest)
    assert exc_info.value.retryable is False
    assert patch_calls == 1

    # 429 retries and succeeds on attempt 2
    mode = "429"
    patch_calls = 0
    await repo.initialize_manifest(manifest)
    assert patch_calls == 2

    # Cancellation during final flush in stop_background_sync still invokes close() in finally
    closed_flag = False

    class ClosingTrackingRepo(GitHubGistRepository):
        async def flush(self) -> bool:
            raise asyncio.CancelledError

        async def close(self) -> None:
            nonlocal closed_flag
            closed_flag = True

    cancelling_repo = ClosingTrackingRepo(
        gist_id="gist_cls",
        github_token="ghp_ok",
        master_encryption_key=TEST_GIST_MASTER_KEY,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(handler),
    )
    await cancelling_repo.initialize_manifest(manifest, force_reinitialize=True)
    await cancelling_repo.record_reveal("p_001", "2026-12-12T10:00:00+00:00")
    with pytest.raises(asyncio.CancelledError):
        await cancelling_repo.stop_background_sync()
    assert closed_flag is True

    # Pooled httpx.AsyncClient is reused across multiple Gist calls and closed on repo.close()
    first_client = repo._get_client()
    await repo.fetch_registrations()
    assert repo._get_client() is first_client
    assert first_client.is_closed is False
    await repo.close()
    assert first_client.is_closed is True


async def test_existing_gist_manifest_defaults_registration_closed_until_reopened() -> None:
    """A Gist with an existing draw and no registrations file defaults registration_open=False."""
    mock_gist = MockGistBackend()
    empty_repo = mock_gist.make_repo()
    try:
        assert await empty_repo.is_registration_open() is True
    finally:
        await empty_repo.close()

    writer = mock_gist.make_repo()
    try:
        await writer.initialize_manifest(_sample_manifest(count=3))
    finally:
        await writer.close()

    assert "secret_santa_registrations.json" not in mock_gist.files

    restarted_repo = mock_gist.make_repo()
    try:
        assert await restarted_repo.is_registration_open() is False
        await restarted_repo.set_registration_open(True)
    finally:
        await restarted_repo.close()

    reopened_repo = mock_gist.make_repo()
    try:
        assert await reopened_repo.is_registration_open() is True
    finally:
        await reopened_repo.close()
