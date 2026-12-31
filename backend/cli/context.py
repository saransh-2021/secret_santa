"""Async database and manifest access with explicit resource ownership."""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager

from backend.database import DatabasePlugin, ManifestRepository, build_database
from backend.models.domain import DrawManifest
from backend.services.environment_settings import refresh_runtime_settings
from backend.settings import AppSettings

DatabaseBuilder = Callable[[AppSettings], DatabasePlugin]


class NoActiveDrawError(RuntimeError):
    """Raised when an organizer command requires a missing active draw."""


@asynccontextmanager
async def managed_database(
    settings: AppSettings,
    database: DatabasePlugin | None = None,
    *,
    database_builder: DatabaseBuilder | None = None,
) -> AsyncGenerator[DatabasePlugin, None]:
    """Yield a supplied database unchanged or connect and close a configured one."""
    if database is not None:
        yield database
        return

    built = (database_builder or build_database)(settings)
    await built.connect()
    try:
        await refresh_runtime_settings(settings, built)
        yield built
    finally:
        await built.disconnect()


@asynccontextmanager
async def managed_repository(
    settings: AppSettings,
    repository: ManifestRepository | None = None,
    *,
    database: DatabasePlugin | None = None,
    database_builder: DatabaseBuilder | None = None,
) -> AsyncGenerator[ManifestRepository, None]:
    """Yield a supplied repository or the repository owned by a managed database."""
    if repository is not None:
        yield repository
        return

    async with managed_database(
        settings,
        database,
        database_builder=database_builder,
    ) as active_db:
        yield active_db.manifests


async def require_manifest(
    repository: ManifestRepository,
    *,
    refresh: bool = False,
) -> DrawManifest:
    """Return the active draw, optionally refreshing, or raise when none exists."""
    manifest = await repository.refresh_if_clean() if refresh else await repository.fetch_manifest()
    if manifest is None:
        raise NoActiveDrawError("No active DrawManifest found in repository.")
    return manifest
