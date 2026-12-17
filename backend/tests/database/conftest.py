"""Drivers every contract test runs against; live servers join when TEST_*_URL is set."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from pymongo.asynchronous.database import AsyncDatabase
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from backend.constants import AppEnv
from backend.database import DatabaseDriver
from backend.database.plugins.mongodb.connection import create_mongodb_client, database_name
from backend.database.plugins.mongodb.models import DOCUMENT_MODELS
from backend.database.plugins.mongodb.repository import MongoDriver
from backend.database.plugins.postgres.connection import create_postgres_engine
from backend.database.plugins.postgres.models import Base
from backend.database.plugins.postgres.repository import PostgresDriver
from backend.tests.fakes import (
    TEST_COOLDOWN_SECONDS,
    TEST_MASTER_KEY,
    TEST_PBKDF2_ITERATIONS,
    FakeAsyncMongoDatabase,
    InMemoryDriver,
)

TEST_POSTGRES_URL_ENV = "TEST_POSTGRES_URL"
TEST_MONGODB_URL_ENV = "TEST_MONGODB_URL"
MEMORY = "memory"
POSTGRES_OFFLINE = "postgres-sqlite"
POSTGRES_LIVE = "postgres-live"
MONGODB_OFFLINE = "mongodb-fake"
MONGODB_LIVE = "mongodb-live"
DRIVER_KINDS = [MEMORY, POSTGRES_OFFLINE, MONGODB_OFFLINE]
if os.environ.get(TEST_POSTGRES_URL_ENV):
    DRIVER_KINDS.append(POSTGRES_LIVE)
if os.environ.get(TEST_MONGODB_URL_ENV):
    DRIVER_KINDS.append(MONGODB_LIVE)


def postgres_driver(engine: AsyncEngine) -> PostgresDriver:
    """PostgresDriver with fast test key derivation."""
    return PostgresDriver(
        engine,
        environment=AppEnv.TEST,
        master_encryption_key=TEST_MASTER_KEY,
        cooldown_seconds=TEST_COOLDOWN_SECONDS,
        pbkdf2_iterations=TEST_PBKDF2_ITERATIONS,
    )


def sqlite_engine(tmp_path: Path) -> AsyncEngine:
    """Offline stand-in for PostgreSQL using the dev-only aiosqlite driver."""
    return create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'plugin.db').as_posix()}")


async def _live_postgres_engine() -> AsyncEngine:
    engine = create_postgres_engine(os.environ[TEST_POSTGRES_URL_ENV])
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    return engine


def mongo_driver(
    database: AsyncDatabase[dict[str, Any]] | FakeAsyncMongoDatabase,
    *,
    master_key: str = TEST_MASTER_KEY,
) -> MongoDriver:
    """MongoDriver with fast test key derivation; accepts the offline fake database."""
    return MongoDriver(
        cast("AsyncDatabase[dict[str, Any]]", database),
        client=None,
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        cooldown_seconds=TEST_COOLDOWN_SECONDS,
        pbkdf2_iterations=TEST_PBKDF2_ITERATIONS,
    )


async def _live_mongo_driver() -> MongoDriver:
    url = os.environ[TEST_MONGODB_URL_ENV]
    client = create_mongodb_client(url)
    database = client[database_name(url)]
    for model in DOCUMENT_MODELS:
        await database.drop_collection(model.get_collection_name())
    return MongoDriver(
        database,
        client=client,
        environment=AppEnv.TEST,
        master_encryption_key=TEST_MASTER_KEY,
        cooldown_seconds=TEST_COOLDOWN_SECONDS,
        pbkdf2_iterations=TEST_PBKDF2_ITERATIONS,
    )


async def build_test_driver(kind: str, tmp_path: Path) -> DatabaseDriver:
    """Build one unopened driver of the given kind."""
    if kind == POSTGRES_OFFLINE:
        return postgres_driver(sqlite_engine(tmp_path))
    if kind == POSTGRES_LIVE:
        return postgres_driver(await _live_postgres_engine())
    if kind == MONGODB_OFFLINE:
        return mongo_driver(FakeAsyncMongoDatabase())
    if kind == MONGODB_LIVE:
        return await _live_mongo_driver()
    return InMemoryDriver()


@pytest.fixture(params=DRIVER_KINDS)
async def driver(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[DatabaseDriver]:
    built = await build_test_driver(request.param, tmp_path)
    await built.open()
    try:
        yield built
    finally:
        await built.close()
