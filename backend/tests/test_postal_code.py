"""Tests for bounded Indian postal-code lookup behavior."""

from __future__ import annotations

import httpx
import pytest

from backend.services.postal_code import (
    PostalCodeLocation,
    PostalCodeLookupError,
    lookup_india_postal_code,
)


async def test_postal_code_lookup_returns_only_state_and_country() -> None:
    """Resolve a six-digit Indian PIN once and reuse the bounded in-memory cache."""
    request_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        assert request.url.path == "/pincode/560001"
        return httpx.Response(
            200,
            json=[
                {
                    "Status": "Success",
                    "PostOffice": [
                        {
                            "State": "Karnataka",
                            "District": "Bengaluru Urban",
                            "Country": "India",
                        }
                    ],
                }
            ],
        )

    location = await lookup_india_postal_code(
        "560001",
        transport=httpx.MockTransport(handler),
    )
    cached_location = await lookup_india_postal_code("560001")
    assert location == PostalCodeLocation(
        state="Karnataka",
        district="Bengaluru Urban",
        country="India",
    )
    assert cached_location == location
    assert request_count == 1


@pytest.mark.parametrize("pin_code", ["", "56001", "5600011", "560A01"])
async def test_postal_code_lookup_rejects_non_six_digit_values(pin_code: str) -> None:
    """Reject malformed PIN codes before making an outbound request."""
    with pytest.raises(ValueError, match="6 digits"):
        await lookup_india_postal_code(pin_code)


async def test_postal_code_lookup_distinguishes_not_found_from_provider_failure() -> None:
    """Return no location for an unknown PIN and fail visibly for provider errors."""

    def not_found_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"Status": "Error", "Message": "No records found"}])

    location = await lookup_india_postal_code(
        "999999",
        transport=httpx.MockTransport(not_found_handler),
    )
    assert location is None

    def failure_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    with pytest.raises(PostalCodeLookupError, match="HTTP 503"):
        await lookup_india_postal_code(
            "400001",
            transport=httpx.MockTransport(failure_handler),
        )
