"""TDD tests for async MongoDB Atlas / NoSQL manifest repository."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import SecretStr
from pymongo.errors import DuplicateKeyError, PyMongoError

from backend.constants import AppEnv, ParticipantStatus, StorageBackend
from backend.models.domain import (
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    ProofReport,
    compute_manifest_hash,
)
from backend.repositories.gist_store import (
    ManifestImmutabilityError,
    ManifestOverwriteError,
    ManifestStorageError,
    build_manifest_repository,
)
from backend.repositories.mongo_store import MongoManifestRepository
from backend.settings import AppSettings


@dataclass(frozen=True)
class FakeUpdateResult:
    """Minimal UpdateResult double matching pymongo's matched_count and upserted_id fields."""

    matched_count: int
    upserted_id: str | None = None


def _matches_filter(doc: dict[str, Any], filter_doc: dict[str, Any]) -> bool:
    for key, expected in filter_doc.items():
        if isinstance(expected, dict) and "$exists" in expected:
            want_exists = bool(expected["$exists"])
            if (key in doc) != want_exists:
                return False
        elif doc.get(key) != expected:
            return False
    return True


class InMemoryAsyncMongoCollection:
    """In-memory async MongoDB collection double supporting find_one and atomic update_one."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.fail_reads = False
        self.fail_writes = False

    async def find_one(self, filter_doc: dict[str, Any]) -> dict[str, Any] | None:
        if self.fail_reads:
            msg = "Simulated MongoDB read timeout"
            raise PyMongoError(msg)
        doc_id = str(filter_doc.get("_id", ""))
        found = self.docs.get(doc_id)
        if found is None or not _matches_filter(found, filter_doc):
            return None
        return dict(found)

    async def update_one(
        self,
        filter_doc: dict[str, Any],
        update_doc: dict[str, Any],
        *,
        upsert: bool = False,
    ) -> FakeUpdateResult:
        if self.fail_writes:
            msg = "Simulated MongoDB write timeout"
            raise PyMongoError(msg)
        doc_id = str(filter_doc.get("_id", ""))
        set_fields = dict(update_doc.get("$set", {}))
        existing = self.docs.get(doc_id)
        if existing is not None and _matches_filter(existing, filter_doc):
            existing.update(set_fields)
            return FakeUpdateResult(matched_count=1)
        if upsert:
            if existing is not None:
                msg = f"E11000 duplicate key error collection: _id_ dup key: {{ _id: '{doc_id}' }}"
                raise DuplicateKeyError(msg)
            self.docs[doc_id] = {"_id": doc_id, **set_fields}
            return FakeUpdateResult(matched_count=0, upserted_id=doc_id)
        return FakeUpdateResult(matched_count=0)


def _sample_manifest(draw_id: str = "draw-mongo-001", count: int = 4) -> DrawManifest:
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
                pin_encrypted_blob=EncryptedBlob(
                    salt_hex=f"{idx + 401:032x}",
                    nonce_hex=f"{idx + 401:024x}",
                    ciphertext_hex="cc" * 16,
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


async def test_mongo_manifest_repository_crud_encryption_and_errors() -> None:
    """Verify MongoDB repository stores encrypted envelopes, updates status, and fails closed."""
    collection = InMemoryAsyncMongoCollection()
    master_key = "m" * 40

    repo = MongoManifestRepository(
        mongodb_uri="mongodb://localhost:27017",
        database_name="secret_santa_test",
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        collection=collection,
        pbkdf2_iterations=1_000,
    )

    assert await repo.fetch_manifest() is None

    manifest = _sample_manifest()
    await repo.initialize_manifest(manifest)

    # Verify stored BSON document has zero plaintext participant names or emails
    stored_doc = collection.docs[AppEnv.TEST.value]
    raw_envelope = str(stored_doc["encrypted_envelope"])
    assert "Participant 1" not in raw_envelope
    assert "user1@example.com" not in raw_envelope
    assert '"ciphertext_hex"' in raw_envelope

    # Overwrite without force fails closed
    with pytest.raises(ManifestOverwriteError):
        await repo.initialize_manifest(_sample_manifest("draw-mongo-002"))

    # Reveal + flush + reload from second repository sharing the collection
    await repo.record_reveal("p_001", "2026-12-12T10:00:00+00:00")
    await repo.flush()

    repo2 = MongoManifestRepository(
        mongodb_uri="mongodb://localhost:27017",
        database_name="secret_santa_test",
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        collection=collection,
        pbkdf2_iterations=1_000,
    )
    loaded = await repo2.fetch_manifest()
    assert loaded is not None
    assert loaded.entries[0].status == ParticipantStatus.REVEALED
    assert loaded.entries[0].reveal_count == 1

    # Fallback sent & reset_status
    await repo2.mark_fallback_sent(["p_002"], "2026-12-13T10:00:00+00:00")
    await repo2.reset_status(giver_ids=["p_001", "p_002"])
    reloaded = await repo2.fetch_manifest()
    assert reloaded is not None
    assert reloaded.entries[0].status == ParticipantStatus.PENDING
    assert reloaded.entries[0].reveal_count == 0
    assert reloaded.entries[1].status == ParticipantStatus.PENDING

    # Wrong master key fails closed
    bad_repo = MongoManifestRepository(
        mongodb_uri="mongodb://localhost:27017",
        database_name="secret_santa_test",
        environment=AppEnv.TEST,
        master_encryption_key="wrong-key-" * 4,
        collection=collection,
        pbkdf2_iterations=1_000,
    )
    with pytest.raises(ManifestImmutabilityError):
        await bad_repo.fetch_manifest()

    # Transient PyMongoError surfaces as ManifestStorageError
    collection.fail_reads = True
    err_repo = MongoManifestRepository(
        mongodb_uri="mongodb://localhost:27017",
        database_name="secret_santa_test",
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        collection=collection,
        pbkdf2_iterations=1_000,
        max_retries=1,
    )
    with pytest.raises(ManifestStorageError, match="MongoDB"):
        await err_repo.fetch_manifest()


async def test_build_manifest_repository_selects_mongodb_backend() -> None:
    """Verify build_manifest_repository constructs MongoManifestRepository for mongodb backend."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        storage_backend=StorageBackend.MONGODB,
        mongodb_uri=SecretStr("mongodb://localhost:27017"),
        mongodb_database="secret_santa_test",
        master_encryption_key=SecretStr("m" * 40),
    )
    repo = build_manifest_repository(settings)
    assert isinstance(repo, MongoManifestRepository)
    await repo.close()


async def test_mongo_compare_and_set_blocks_stale_flush_and_duplicate_insert_race() -> None:
    """Verify MongoDB compare-and-set rejects stale status flushes and duplicate _id races."""
    collection = InMemoryAsyncMongoCollection()
    master_key = "m" * 40

    worker_stale = MongoManifestRepository(
        mongodb_uri="mongodb://localhost:27017",
        database_name="secret_santa_test",
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        collection=collection,
        pbkdf2_iterations=1_000,
    )
    worker_admin = MongoManifestRepository(
        mongodb_uri="mongodb://localhost:27017",
        database_name="secret_santa_test",
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        collection=collection,
        pbkdf2_iterations=1_000,
    )

    draw_v1 = _sample_manifest("draw-mongo-v1", count=3)
    draw_v2 = _sample_manifest("draw-mongo-v2", count=4)

    await worker_stale.initialize_manifest(draw_v1)
    await worker_stale.record_reveal("p_001", "2026-12-12T10:00:00+00:00")

    # Admin replaces draw with draw-mongo-v2 concurrently
    await worker_admin.initialize_manifest(draw_v2, force_reinitialize=True)

    # Stale worker flush fails closed instead of overwriting draw-mongo-v2
    with pytest.raises(ManifestOverwriteError, match="refusing stale flush"):
        await worker_stale.flush()

    assert worker_stale.is_dirty is False
    active = await worker_stale.fetch_manifest()
    assert active is not None
    assert active.draw_id == "draw-mongo-v2"

    # Atomic DuplicateKeyError on non-force _write_raw_manifest translates to ManifestOverwriteError
    with pytest.raises(ManifestOverwriteError):
        await worker_admin._write_raw_manifest(
            _sample_manifest("draw-mongo-v3", count=2),
            allow_overwrite=False,
        )
