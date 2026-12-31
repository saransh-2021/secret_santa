"""Drivers every contract test runs against; live servers join when TEST_*_URL is set.

Live runs never touch the app's real tables: each test gets its own PostgreSQL schema or
MongoDB database named ss_pytest_<unix time>_<12 hex>, dropped when the test ends.
A fresh name per test never meets a drop still running on the server, so nothing is dropped
before the test.
"""

from __future__ import annotations

import os
import re
import secrets
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import OperationFailure
from sqlalchemy import column, select, table
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from backend.constants import (
    DATABASE_COMMAND_TIMEOUT_SECONDS,
    DATABASE_CONNECT_TIMEOUT_SECONDS,
    AppEnv,
)
from backend.database import DatabaseDriver
from backend.database.plugins.mongodb.connection import create_mongodb_client, database_name
from backend.database.plugins.mongodb.repository import MongoDriver
from backend.database.plugins.postgres.connection import (
    create_postgres_engine,
    parse_postgres_url,
)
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
TEST_SANDBOX_PREFIX_ENV = "TEST_SANDBOX_PREFIX"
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

SANDBOX_PREFIX = "ss_pytest_"
SANDBOX_MAX_AGE_SECONDS = 3600
SANDBOX_MAX_NAME_BYTES = 38
_SANDBOX_TOKEN_BYTES = 6
_SANDBOX_PREFIX_PATTERN = re.compile(r"^ss_[a-z0-9]{3,16}_$")
POSTGRES_DEFAULT_SCHEMA = "public"
# MongoDB "database is being dropped" (215) and "namespace not found" (26): already going away.
_MONGO_DROP_IN_PROGRESS_OR_GONE = frozenset({215, 26})


def active_sandbox_prefix() -> str:
    """Return the configured throwaway-prefix, refusing unsafe database names."""
    prefix = os.environ.get(TEST_SANDBOX_PREFIX_ENV, SANDBOX_PREFIX)
    if prefix == POSTGRES_DEFAULT_SCHEMA or not _SANDBOX_PREFIX_PATTERN.fullmatch(prefix):
        raise RuntimeError("Refusing to use an unsafe test sandbox prefix.")
    return prefix


def _sandbox_pattern(prefix: str) -> re.Pattern[str]:
    """Build the exact sandbox-name pattern for a validated prefix."""
    if prefix == POSTGRES_DEFAULT_SCHEMA or not _SANDBOX_PREFIX_PATTERN.fullmatch(prefix):
        raise RuntimeError("Refusing to use an unsafe test sandbox prefix.")
    return re.compile(rf"^{re.escape(prefix)}(\d+)_[0-9a-f]{{{_SANDBOX_TOKEN_BYTES * 2}}}$")


def new_sandbox_name(
    *,
    real_names: set[str],
    now: float | None = None,
    prefix: str | None = None,
) -> str:
    """Unique, recognisable name for one test's schema or database; never a real one."""
    sandbox_prefix = active_sandbox_prefix() if prefix is None else prefix
    stamp = int(time.time() if now is None else now)
    name = f"{sandbox_prefix}{stamp}_{secrets.token_hex(_SANDBOX_TOKEN_BYTES)}"
    if (
        name in real_names
        or len(name.encode()) > SANDBOX_MAX_NAME_BYTES
        or not _sandbox_pattern(sandbox_prefix).fullmatch(name)
    ):
        raise RuntimeError("Refusing to use a non-throwaway schema or database for tests.")
    return name


def is_stale_sandbox(name: str, now: float, *, prefix: str | None = None) -> bool:
    """True only for sandboxes this suite created that a killed run left behind."""
    sandbox_prefix = active_sandbox_prefix() if prefix is None else prefix
    match = _sandbox_pattern(sandbox_prefix).fullmatch(name)
    return match is not None and int(match[1]) < now - SANDBOX_MAX_AGE_SECONDS


async def drop_mongo_database_quietly(client: AsyncMongoClient[dict[str, Any]], name: str) -> None:
    """Drop once; a drop already running or a database already gone is not an error."""
    try:
        await client.drop_database(name)
    except OperationFailure as exc:
        if exc.code not in _MONGO_DROP_IN_PROGRESS_OR_GONE:
            raise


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


async def _drop_stale_postgres_schemas(engine: AsyncEngine) -> None:
    """Drop test schemas left behind by an earlier run that was killed."""
    schemata = table("schemata", column("schema_name"), schema="information_schema")
    async with engine.begin() as conn:
        names = await conn.scalars(select(schemata.c.schema_name))
        for name in [name for name in names if is_stale_sandbox(name, time.time())]:
            await conn.execute(DropSchema(name, cascade=True, if_exists=True))


@asynccontextmanager
async def _live_postgres_driver() -> AsyncGenerator[PostgresDriver, None]:
    """Yield a driver bound to a throwaway schema on the live server, then drop it."""
    url = os.environ[TEST_POSTGRES_URL_ENV]
    admin = create_postgres_engine(url)
    schema = new_sandbox_name(real_names={POSTGRES_DEFAULT_SCHEMA, make_url(url).database or ""})
    assert schema != POSTGRES_DEFAULT_SCHEMA
    try:
        await _drop_stale_postgres_schemas(admin)
        async with admin.begin() as conn:
            await conn.execute(CreateSchema(schema))
        sandboxed = create_async_engine(
            parse_postgres_url(url),
            pool_pre_ping=True,
            hide_parameters=True,
            connect_args={
                "timeout": DATABASE_CONNECT_TIMEOUT_SECONDS,
                "command_timeout": DATABASE_COMMAND_TIMEOUT_SECONDS,
                "server_settings": {"search_path": schema},
            },
        ).execution_options(schema_translate_map={None: schema})
        yield postgres_driver(sandboxed)
    finally:
        async with admin.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        await admin.dispose()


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


async def _drop_stale_mongo_databases(client: AsyncMongoClient[dict[str, Any]]) -> None:
    """Drop test databases left behind by an earlier run that was killed."""
    for name in await client.list_database_names():
        if is_stale_sandbox(name, time.time()):
            await drop_mongo_database_quietly(client, name)


@asynccontextmanager
async def _live_mongo_driver() -> AsyncGenerator[MongoDriver, None]:
    """Yield a driver bound to a throwaway database on the live server, then drop it."""
    url = os.environ[TEST_MONGODB_URL_ENV]
    client = create_mongodb_client(url)
    sandbox = new_sandbox_name(real_names={database_name(url)})
    try:
        await _drop_stale_mongo_databases(client)
        yield MongoDriver(
            client[sandbox],
            client=None,
            environment=AppEnv.TEST,
            master_encryption_key=TEST_MASTER_KEY,
            cooldown_seconds=TEST_COOLDOWN_SECONDS,
            pbkdf2_iterations=TEST_PBKDF2_ITERATIONS,
        )
    finally:
        await drop_mongo_database_quietly(client, sandbox)
        await client.close()


@asynccontextmanager
async def sandboxed_driver(kind: str, tmp_path: Path) -> AsyncGenerator[DatabaseDriver, None]:
    """Yield one unopened driver of the given kind and remove any live sandbox afterwards."""
    if kind == POSTGRES_LIVE:
        async with _live_postgres_driver() as live_postgres:
            yield live_postgres
    elif kind == MONGODB_LIVE:
        async with _live_mongo_driver() as live_mongo:
            yield live_mongo
    elif kind == POSTGRES_OFFLINE:
        yield postgres_driver(sqlite_engine(tmp_path))
    elif kind == MONGODB_OFFLINE:
        yield mongo_driver(FakeAsyncMongoDatabase())
    else:
        yield InMemoryDriver()


@pytest.fixture(params=DRIVER_KINDS)
async def driver(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[DatabaseDriver]:
    """Run each test once per driver kind, with the driver opened and closed around it."""
    async with sandboxed_driver(request.param, tmp_path) as built:
        await built.open()
        try:
            yield built
        finally:
            await built.close()
