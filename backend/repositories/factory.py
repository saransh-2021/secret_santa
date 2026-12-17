"""Pluggable manifest repository factory with zero circular imports."""

from __future__ import annotations

import httpx

from backend.constants import StorageBackend
from backend.repositories.base import BaseManifestRepository
from backend.repositories.exceptions import ManifestStorageError
from backend.settings import AppSettings


def build_manifest_repository(
    settings: AppSettings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> BaseManifestRepository:
    """Construct the active repository from typed settings (Gist, SQL, or MongoDB + Redis)."""
    primary: BaseManifestRepository
    master_key = settings.master_encryption_key.get_secret_value()

    if settings.storage_backend == StorageBackend.SQL:
        from backend.repositories.sql_store import SqlManifestRepository

        primary = SqlManifestRepository(
            database_url=settings.database_url.get_secret_value(),
            environment=settings.app_env,
            master_encryption_key=master_key,
            flush_interval_seconds=settings.storage_flush_interval_seconds,
        )
    elif settings.storage_backend == StorageBackend.MONGODB:
        from backend.repositories.mongo_store import MongoManifestRepository

        primary = MongoManifestRepository(
            mongodb_uri=settings.mongodb_uri.get_secret_value(),
            database_name=settings.mongodb_database,
            environment=settings.app_env,
            master_encryption_key=master_key,
            flush_interval_seconds=settings.storage_flush_interval_seconds,
        )
    else:
        from backend.repositories.gist_store import GitHubGistRepository

        gist_id = settings.active_gist_id
        if not gist_id:
            msg = "Active GitHub Gist ID is not configured for the selected environment."
            raise ManifestStorageError(msg, retryable=False)

        primary = GitHubGistRepository(
            gist_id=gist_id,
            github_token=settings.github_token.get_secret_value(),
            master_encryption_key=master_key,
            api_base_url=settings.github_api_base_url,
            transport=transport,
            flush_interval_seconds=settings.storage_flush_interval_seconds,
        )

    redis_url = settings.redis_url.get_secret_value().strip()
    if redis_url:
        from backend.repositories.redis_buffer import RedisBufferedRepository

        return RedisBufferedRepository(
            primary=primary,
            redis_url=redis_url,
            environment=settings.app_env,
            master_encryption_key=master_key,
            flush_interval_seconds=settings.storage_flush_interval_seconds,
        )

    return primary
