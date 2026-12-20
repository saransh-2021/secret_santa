"""PostgreSQL URL validation and the plugin's single shared async engine."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from backend.constants import DATABASE_COMMAND_TIMEOUT_SECONDS, DATABASE_CONNECT_TIMEOUT_SECONDS
from backend.database.exceptions import DatabaseConfigurationError

ASYNC_DRIVER = "postgresql+asyncpg"
_ACCEPTED_DRIVERS = frozenset({"postgres", "postgresql", ASYNC_DRIVER})
_SSL_OPTION = "ssl"
# verify-ca/verify-full need a root certificate file on disk, which hosted deploys lack.
_SSL_MODES = ("disable", "allow", "prefer", "require")
_OPTION_HINTS = {
    "sslmode": 'Use "ssl=" instead of "sslmode=" (for example ?ssl=require).',
    "channel_binding": 'Remove "channel_binding"; it is not supported.',
}


def _check_options(query: Mapping[str, str | tuple[str, ...]]) -> None:
    """Accept only ?ssl=<mode>; never echo option values, which may be secret."""
    for option in query:
        if option != _SSL_OPTION:
            hint = _OPTION_HINTS.get(option, 'Only "ssl" is allowed, for example ?ssl=require.')
            msg = f'DATABASE_URL option "{option}" is not supported. {hint}'
            raise DatabaseConfigurationError(msg)
    if _SSL_OPTION in query and query[_SSL_OPTION] not in _SSL_MODES:
        msg = f'DATABASE_URL "ssl" must be one of: {", ".join(_SSL_MODES)}.'
        raise DatabaseConfigurationError(msg)


def parse_postgres_url(raw_url: str) -> URL:
    """Return the asyncpg URL, or raise without echoing the (secret) URL."""
    try:
        url = make_url(raw_url.strip())
    except ArgumentError:
        raise DatabaseConfigurationError("DATABASE_URL is not a valid URL.") from None
    if url.drivername not in _ACCEPTED_DRIVERS or not url.host or not url.database:
        raise DatabaseConfigurationError(
            "DATABASE_URL must be postgres:// or postgresql:// with a host and database name."
        )
    _check_options(url.query)
    return url.set(drivername=ASYNC_DRIVER)


def validate_postgres_url(raw_url: str) -> None:
    """Plugin spec hook: reject anything that is not a usable PostgreSQL URL."""
    parse_postgres_url(raw_url)


def create_postgres_engine(raw_url: str) -> AsyncEngine:
    """Create the one engine this plugin uses, with explicit connect and command timeouts."""
    return create_async_engine(
        parse_postgres_url(raw_url),
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={
            "timeout": DATABASE_CONNECT_TIMEOUT_SECONDS,
            "command_timeout": DATABASE_COMMAND_TIMEOUT_SECONDS,
        },
    )


async def connect_postgres_listener(url: URL) -> Any:
    """Open one dedicated asyncpg connection outside the query pool for LISTEN."""
    ssl_mode = url.query.get(_SSL_OPTION)
    kwargs: dict[str, Any] = {
        "host": url.host,
        "port": url.port or 5432,
        "user": url.username,
        "password": url.password,
        "database": url.database,
        "timeout": DATABASE_CONNECT_TIMEOUT_SECONDS,
    }
    if isinstance(ssl_mode, str):
        kwargs["ssl"] = ssl_mode
    return await asyncpg.connect(**kwargs)
