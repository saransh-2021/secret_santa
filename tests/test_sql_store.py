"""TDD tests for RDBMS / PostgreSQL (Neon, Supabase, SQLite) manifest repository."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.constants import (
    SQL_COMMAND_TIMEOUT_SECONDS,
    SQL_CONNECT_TIMEOUT_SECONDS,
    AppEnv,
    ParticipantStatus,
    StorageBackend,
)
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
    build_manifest_repository,
)
from backend.repositories.sql_store import (
    SqlManifestRepository,
    build_sql_connect_args,
    normalize_sql_database_url,
)
from backend.settings import AppSettings


def _sample_manifest(draw_id: str = "draw-sql-001", count: int = 4) -> DrawManifest:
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


def test_normalize_sql_database_url_converts_neon_and_supabase_schemes() -> None:
    """Verify raw postgres:// and postgresql:// URLs auto-convert to postgresql+asyncpg://."""
    assert (
        normalize_sql_database_url("postgres://u:p@ep-xyz.neon.tech/neondb")
        == "postgresql+asyncpg://u:p@ep-xyz.neon.tech/neondb"
    )
    assert (
        normalize_sql_database_url("postgresql://u:p@db.supabase.co:5432/postgres")
        == "postgresql+asyncpg://u:p@db.supabase.co:5432/postgres"
    )
    assert normalize_sql_database_url("sqlite:///local.db") == "sqlite+aiosqlite:///local.db"
    assert build_sql_connect_args("postgresql+asyncpg://u:p@ep-xyz.neon.tech/neondb") == {
        "timeout": SQL_CONNECT_TIMEOUT_SECONDS,
        "command_timeout": SQL_COMMAND_TIMEOUT_SECONDS,
    }
    assert build_sql_connect_args("sqlite+aiosqlite:///local.db") == {
        "timeout": SQL_CONNECT_TIMEOUT_SECONDS,
    }
    with pytest.raises(ValueError, match="DATABASE_URL"):
        normalize_sql_database_url("   ")


async def test_sql_manifest_repository_crud_encryption_and_immutability(
    tmp_path: Path,
) -> None:
    """Verify SQL repository encrypts outer envelope, enforces immutability, and updates status."""
    db_file = tmp_path / "santa_test.sqlite3"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    master_key = "m" * 40

    repo = SqlManifestRepository(
        database_url=db_url,
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        pbkdf2_iterations=1_000,
    )

    assert await repo.fetch_manifest() is None

    manifest = _sample_manifest()
    await repo.initialize_manifest(manifest)

    # Verify raw SQL table contains zero plaintext participant names/emails
    engine = create_async_engine(db_url)
    async with engine.connect() as conn:
        result = await conn.execute(
            text("SELECT encrypted_envelope FROM secret_santa_manifests WHERE environment = :env"),
            {"env": AppEnv.TEST.value},
        )
        raw_envelope = str(result.scalar_one())
    await engine.dispose()

    assert "Participant 1" not in raw_envelope
    assert "user1@example.com" not in raw_envelope
    assert '"ciphertext_hex"' in raw_envelope

    # Overwrite without force fails closed
    with pytest.raises(ManifestOverwriteError):
        await repo.initialize_manifest(_sample_manifest("draw-sql-002"))

    # Reveal + flush + reload from a fresh SQL repository instance
    await repo.record_reveal("p_001", "2026-12-12T10:00:00+00:00")
    await repo.flush()
    await repo.close()

    repo2 = SqlManifestRepository(
        database_url=db_url,
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        pbkdf2_iterations=1_000,
    )
    loaded = await repo2.fetch_manifest()
    assert loaded is not None
    assert loaded.entries[0].status == ParticipantStatus.REVEALED
    assert loaded.entries[0].reveal_count == 1

    # Fallback sent & reset_status
    await repo2.mark_fallback_sent(["p_002", "p_003"], "2026-12-13T10:00:00+00:00")
    after_fb = await repo2.fetch_manifest()
    assert after_fb is not None
    assert after_fb.entries[1].status == ParticipantStatus.FALLBACK_SENT

    await repo2.reset_status(only_fallback_sent=True)
    after_reset = await repo2.fetch_manifest()
    assert after_reset is not None
    assert after_reset.entries[0].status == ParticipantStatus.REVEALED
    assert after_reset.entries[1].status == ParticipantStatus.PENDING
    await repo2.close()

    # Wrong master key fails closed with ManifestImmutabilityError
    bad_repo = SqlManifestRepository(
        database_url=db_url,
        environment=AppEnv.TEST,
        master_encryption_key="wrong-key-" * 4,
        pbkdf2_iterations=1_000,
    )
    with pytest.raises(ManifestImmutabilityError):
        await bad_repo.fetch_manifest()
    await bad_repo.close()


async def test_build_manifest_repository_selects_sql_backend(tmp_path: Path) -> None:
    """Verify build_manifest_repository constructs SqlManifestRepository for sql backend."""
    db_file = tmp_path / "factory_test.sqlite3"
    settings = AppSettings(
        app_env=AppEnv.TEST,
        storage_backend=StorageBackend.SQL,
        database_url=SecretStr(f"sqlite+aiosqlite:///{db_file.as_posix()}"),
        master_encryption_key=SecretStr("m" * 40),
    )
    repo = build_manifest_repository(settings)
    assert isinstance(repo, SqlManifestRepository)
    await repo.close()


async def test_sql_compare_and_set_blocks_stale_worker_flush_and_atomic_insert_race(
    tmp_path: Path,
) -> None:
    """Stale worker flush must never overwrite a newer draw_id; atomic INSERT blocks races."""
    db_file = tmp_path / "cas_test.sqlite3"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    master_key = "m" * 40

    worker_stale = SqlManifestRepository(
        database_url=db_url,
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        pbkdf2_iterations=1_000,
    )
    worker_admin = SqlManifestRepository(
        database_url=db_url,
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        pbkdf2_iterations=1_000,
    )
    try:
        draw_v1 = _sample_manifest("draw-sql-v1", count=3)
        draw_v2 = _sample_manifest("draw-sql-v2", count=4)

        await worker_stale.initialize_manifest(draw_v1)
        await worker_stale.record_reveal("p_001", "2026-12-12T10:00:00+00:00")
        assert worker_stale.is_dirty is True

        # Admin force-reinitializes a brand-new draw before worker_stale flushes
        await worker_admin.initialize_manifest(draw_v2, force_reinitialize=True)

        # Compare-and-set rejects the stale flush instead of clobbering draw-sql-v2
        with pytest.raises(ManifestOverwriteError, match="refusing stale flush"):
            await worker_stale.flush()

        # Stale worker drops obsolete dirty cache and loads draw-sql-v2 on next read
        assert worker_stale.is_dirty is False
        reloaded = await worker_stale.fetch_manifest()
        assert reloaded is not None
        assert reloaded.draw_id == "draw-sql-v2"
        assert len(reloaded.entries) == 4

        # Atomic DB primary-key check rejects non-force _write_raw_manifest even if pre-check raced
        with pytest.raises(ManifestOverwriteError):
            await worker_admin._write_raw_manifest(
                _sample_manifest("draw-sql-v3", count=2),
                allow_overwrite=False,
            )
    finally:
        await worker_stale.close()
        await worker_admin.close()
