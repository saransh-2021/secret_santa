"""PostgreSQL URL validation and the plugin's single shared async engine."""

from __future__ import annotations

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from backend.constants import SQL_COMMAND_TIMEOUT_SECONDS, SQL_CONNECT_TIMEOUT_SECONDS
from backend.database.exceptions import DatabaseConfigurationError

ASYNC_DRIVER = "postgresql+asyncpg"
_ACCEPTED_DRIVERS = frozenset({"postgres", "postgresql", ASYNC_DRIVER})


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
            "timeout": SQL_CONNECT_TIMEOUT_SECONDS,
            "command_timeout": SQL_COMMAND_TIMEOUT_SECONDS,
        },
    )
