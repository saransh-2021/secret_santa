"""Signed, choice-neutral links for one or more unresolved participant check-ins."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, Field, ValidationError

from backend.constants import (
    CHECK_IN_EMAIL_SIGNER_SALT,
    CHECK_IN_SPECS,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_SIGNED_TOKEN_LENGTH,
    ROUTE_CHECK_IN_EMAIL,
    CheckInPurpose,
)
from backend.settings import AppSettings


class CheckInUpdateClaim(BaseModel, frozen=True, extra="forbid"):
    """One participant and the unresolved purposes this update link may expose."""

    giver_id: str = Field(min_length=1, max_length=MAX_CREDENTIAL_INPUT_LENGTH, pattern=r"\S")
    purposes: tuple[CheckInPurpose, ...] = Field(min_length=1)
    expires_at: int


@dataclass(frozen=True)
class ExpiredCheckInUpdateLink:
    """A verified giver destination without permission to save a check-in."""

    giver_id: str
    purposes: tuple[CheckInPurpose, ...]


def _serializer(settings: AppSettings, draw_id: str) -> URLSafeTimedSerializer:
    secret = settings.admin_session_secret.get_secret_value()
    if not secret.strip() or not draw_id.strip():
        raise ValueError("Check-in update links require a signing key and an active draw.")
    return URLSafeTimedSerializer(
        secret,
        salt=f"{CHECK_IN_EMAIL_SIGNER_SALT}:{settings.app_env.value}:{draw_id}",
        signer_kwargs={"digest_method": hashlib.sha256},
    )


def max_age_for_purposes(settings: AppSettings, purposes: tuple[CheckInPurpose, ...]) -> int:
    """Expire a combined link when its shortest included purpose expires."""
    if not purposes:
        raise ValueError("At least one check-in purpose is required.")
    return min(
        int(getattr(settings, CHECK_IN_SPECS[purpose].email_max_age_setting))
        for purpose in purposes
    )


def create_check_in_update_link(
    *,
    settings: AppSettings,
    draw_id: str,
    giver_id: str,
    purposes: tuple[CheckInPurpose, ...],
) -> str:
    """Build one signed fragment link for one or more unresolved check-ins."""
    if not purposes:
        raise ValueError("At least one unresolved check-in is required.")
    unique_purposes = tuple(dict.fromkeys(purposes))
    lifetime = max_age_for_purposes(settings, unique_purposes)
    claim = CheckInUpdateClaim(
        giver_id=giver_id,
        purposes=unique_purposes,
        expires_at=int(time.time()) + lifetime,
    )
    token = _serializer(settings, draw_id).dumps(claim.model_dump(mode="json"))
    if len(token) > MAX_SIGNED_TOKEN_LENGTH:
        raise ValueError("Check-in update link exceeds the allowed token length.")
    return f"{settings.email_portal_url(ROUTE_CHECK_IN_EMAIL)}#{token}"


def read_check_in_update_link(
    token: str,
    *,
    settings: AppSettings,
    draw_id: str,
) -> CheckInUpdateClaim | ExpiredCheckInUpdateLink | None:
    """Verify a combined link and enforce its shortest included stage lifetime."""
    if len(token) > MAX_SIGNED_TOKEN_LENGTH or not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        return None
    try:
        payload, issued_at = _serializer(settings, draw_id).loads(token, return_timestamp=True)
        claim = CheckInUpdateClaim.model_validate(payload)
    except (BadData, ValidationError):
        return None
    now = int(time.time())
    age = now - int(issued_at.timestamp())
    if age < 0:
        return None
    if age > max_age_for_purposes(settings, claim.purposes) or now > claim.expires_at:
        return ExpiredCheckInUpdateLink(claim.giver_id, claim.purposes)
    return claim
