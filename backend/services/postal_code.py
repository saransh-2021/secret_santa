"""Bounded Indian postal-code lookup service."""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import httpx

from backend.services.outbound_http import outbound_timeout

INDIA_POSTAL_CODE_URL = "https://api.postalpincode.in/pincode"
_INDIA_PIN_CODE_PATTERN = re.compile(r"^\d{6}$")
_POSTAL_CACHE_TTL_SECONDS = 3600
_POSTAL_CACHE_MAX_ENTRIES = 256
_POSTAL_PROVIDER_READ_TIMEOUT_SECONDS = 3
_POSTAL_CACHE: OrderedDict[str, tuple[float, PostalCodeLocation | None]] = OrderedDict()


class PostalCodeLookupError(RuntimeError):
    """The postal-code provider could not return a usable response."""


@dataclass(frozen=True)
class PostalCodeLocation:
    """State, district and country resolved from a postal code."""

    state: str
    district: str
    country: str


def _read_postal_cache(pin_code: str) -> tuple[bool, PostalCodeLocation | None]:
    cached = _POSTAL_CACHE.get(pin_code)
    if cached is None:
        return False, None
    cached_at, location = cached
    if time.monotonic() - cached_at >= _POSTAL_CACHE_TTL_SECONDS:
        del _POSTAL_CACHE[pin_code]
        return False, None
    _POSTAL_CACHE.move_to_end(pin_code)
    return True, location


def _write_postal_cache(pin_code: str, location: PostalCodeLocation | None) -> None:
    _POSTAL_CACHE[pin_code] = (time.monotonic(), location)
    _POSTAL_CACHE.move_to_end(pin_code)
    while len(_POSTAL_CACHE) > _POSTAL_CACHE_MAX_ENTRIES:
        _POSTAL_CACHE.popitem(last=False)


async def lookup_india_postal_code(
    pin_code: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> PostalCodeLocation | None:
    """Resolve one Indian PIN code through the fixed provider endpoint."""
    if not _INDIA_PIN_CODE_PATTERN.fullmatch(pin_code):
        msg = "PIN code must contain exactly 6 digits."
        raise ValueError(msg)
    cache_hit, cached_location = _read_postal_cache(pin_code)
    if cache_hit:
        return cached_location

    try:
        async with httpx.AsyncClient(
            timeout=outbound_timeout(read=_POSTAL_PROVIDER_READ_TIMEOUT_SECONDS),
            transport=transport,
            follow_redirects=False,
        ) as client:
            response = await client.get(f"{INDIA_POSTAL_CODE_URL}/{pin_code}")
            if response.status_code != HTTPStatus.OK:
                msg = f"Postal-code provider returned HTTP {response.status_code}."
                raise PostalCodeLookupError(msg)
            payload: Any = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        msg = "Postal-code provider request failed."
        raise PostalCodeLookupError(msg) from exc

    if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
        msg = "Postal-code provider returned an invalid response."
        raise PostalCodeLookupError(msg)
    result = payload[0]
    if result.get("Status") != "Success":
        _write_postal_cache(pin_code, None)
        return None
    post_offices = result.get("PostOffice")
    if (
        not isinstance(post_offices, list)
        or not post_offices
        or not isinstance(post_offices[0], dict)
    ):
        msg = "Postal-code provider returned incomplete location data."
        raise PostalCodeLookupError(msg)
    post_office = post_offices[0]
    state = post_office.get("State")
    district = post_office.get("District")
    country = post_office.get("Country")
    if (
        not isinstance(state, str)
        or not state.strip()
        or not isinstance(country, str)
        or not country.strip()
    ):
        msg = "Postal-code provider returned incomplete location data."
        raise PostalCodeLookupError(msg)
    location = PostalCodeLocation(
        state=state.strip(),
        district=district.strip() if isinstance(district, str) else "",
        country=country.strip(),
    )
    _write_postal_cache(pin_code, location)
    return location
