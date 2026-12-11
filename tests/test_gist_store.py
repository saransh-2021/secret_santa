"""TDD tests for domain models and immutable GitHub Gist / local manifest repositories."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.constants import (
    GIST_MANIFEST_FILENAME,
    HTTP_CONNECT_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    AppEnv,
    ParticipantStatus,
)
from app.models.domain import (
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    ProofReport,
    compute_manifest_hash,
)
from app.repositories.gist_store import (
    GitHubGistRepository,
    LocalFileManifestRepository,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    validate_update_preserves_immutability,
)
from app.settings import AppSettings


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
        transport=httpx.MockTransport(handler),
    )
    assert repo.timeout.connect == HTTP_CONNECT_TIMEOUT
    assert repo.timeout.read == HTTP_READ_TIMEOUT
    assert repo.timeout.write == HTTP_WRITE_TIMEOUT

    assert await repo.fetch_manifest() is None

    manifest = _sample_manifest()
    await repo.initialize_manifest(manifest)

    loaded = await repo.fetch_manifest()
    assert loaded is not None
    assert loaded.draw_id == manifest.draw_id
    assert loaded.manifest_hash == manifest.manifest_hash
    assert loaded.verify_integrity() is True


async def test_overwrite_protection_blocks_reinit_without_force(tmp_path: Path) -> None:
    """Refuse overwriting an active manifest unless force_reinitialize=True."""
    repo = LocalFileManifestRepository(file_path=tmp_path / "gist_sandbox.json")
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


async def test_record_reveal_preserves_immutable_cryptographic_fields(tmp_path: Path) -> None:
    """Status updates must never mutate blobs, salts, nonces, commitment hashes, or draw_id."""
    repo = LocalFileManifestRepository(file_path=tmp_path / "gist_sandbox.json")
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
        transport=httpx.MockTransport(handler),
        retry_base_delay=0.01,
    )
    manifest = _sample_manifest(count=5)
    await repo.initialize_manifest(manifest)

    await asyncio.gather(
        *(repo.record_reveal(f"p_{i:03d}", f"2026-12-11T10:0{i}:00+00:00") for i in range(1, 6))
    )

    final_manifest = await repo.fetch_manifest()
    assert final_manifest is not None
    assert all(e.status == ParticipantStatus.REVEALED for e in final_manifest.entries)
    assert all(e.reveal_count == 1 for e in final_manifest.entries)
    validate_update_preserves_immutability(manifest, final_manifest)


async def test_immutability_guard_detects_any_cryptographic_tampering(tmp_path: Path) -> None:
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

    # Tampered local JSON file must fail closed on fetch
    bad_file = tmp_path / "tampered.json"
    bad_file.write_text(tampered_cipher.model_dump_json(), encoding="utf-8")
    repo = LocalFileManifestRepository(file_path=bad_file)
    with pytest.raises(ManifestImmutabilityError):
        await repo.fetch_manifest()


async def test_mark_fallback_sent_only_updates_pending_entries(tmp_path: Path) -> None:
    """Fallback status update marks PENDING as FALLBACK_SENT without overwriting REVEALED."""
    repo = LocalFileManifestRepository(file_path=tmp_path / "fallback.json")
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
    _ = AppSettings(local_gist_path=tmp_path / "fallback.json", admin_pin=SecretStr("123456"))
