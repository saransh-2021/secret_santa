"""MongoDB URL validation and client construction with explicit timeouts."""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote, urlsplit

from pymongo import AsyncMongoClient

from backend.constants import (
    DATABASE_COMMAND_TIMEOUT_SECONDS,
    DATABASE_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_DATABASE_NAME,
)
from backend.database.exceptions import DatabaseConfigurationError

_SCHEMES = frozenset({"mongodb", "mongodb+srv"})
_MILLISECONDS = 1000


def database_name(raw_url: str) -> str:
    """Return the database named in the URL path, or the default; never resolves DNS."""
    try:
        parts = urlsplit(raw_url.strip())
        host = parts.hostname
    except ValueError:
        raise DatabaseConfigurationError("DATABASE_URL is not a valid URL.") from None
    if parts.scheme not in _SCHEMES or not host:
        raise DatabaseConfigurationError(
            "DATABASE_URL must be mongodb:// or mongodb+srv:// with a host."
        )
    name = unquote(parts.path.lstrip("/"))
    if any(char in name for char in '/\\. "$'):
        raise DatabaseConfigurationError("DATABASE_URL names an invalid MongoDB database.")
    return name or DEFAULT_DATABASE_NAME


def validate_mongodb_url(raw_url: str) -> None:
    """Plugin spec hook: reject anything that is not a usable MongoDB URL."""
    database_name(raw_url)


def create_mongodb_client(raw_url: str) -> AsyncMongoClient[dict[str, Any]]:
    """Create the one lazy client this plugin uses; it connects on first operation."""
    timeout_ms = int(DATABASE_CONNECT_TIMEOUT_SECONDS * _MILLISECONDS)
    return AsyncMongoClient(
        raw_url.strip(),
        connectTimeoutMS=timeout_ms,
        serverSelectionTimeoutMS=timeout_ms,
        socketTimeoutMS=int(DATABASE_COMMAND_TIMEOUT_SECONDS * _MILLISECONDS),
        tz_aware=True,
    )
