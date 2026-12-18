"""Time-limited, answer-specific links for email dispatch confirmation."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, Field, ValidationError

from backend.constants import (
    CHECK_IN_SPECS,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_SIGNED_TOKEN_LENGTH,
    CheckInPurpose,
    DispatchAnswer,
)
from backend.settings import AppSettings


class DispatchEmailClaim(BaseModel, frozen=True, extra="forbid"):
    """The participant, answer and UTC deadline authorized by one email button."""

    giver_id: str = Field(min_length=1, max_length=MAX_CREDENTIAL_INPUT_LENGTH, pattern=r"\S")
    answer: DispatchAnswer
    expires_at: int


def _serializer(
    settings: AppSettings, draw_id: str, purpose: CheckInPurpose
) -> URLSafeTimedSerializer:
    spec = CHECK_IN_SPECS[purpose]
    secret = settings.admin_session_secret.get_secret_value()
    if not secret.strip() or not draw_id.strip():
        raise ValueError("Check-in email links require a signing key and an active draw.")
    return URLSafeTimedSerializer(
        secret,
        salt=f"{spec.email_signer_salt}:{settings.app_env.value}:{draw_id}",
        signer_kwargs={"digest_method": hashlib.sha256},
    )


def create_check_in_email_link(
    *,
    settings: AppSettings,
    draw_id: str,
    giver_id: str,
    answer: DispatchAnswer,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
) -> str:
    """Build a purpose-scoped link whose signed fragment stays out of the request."""
    spec = CHECK_IN_SPECS[purpose]
    link = settings.email_portal_url(spec.email_route)
    max_age_seconds = int(getattr(settings, spec.email_max_age_setting))
    claim = DispatchEmailClaim(
        giver_id=giver_id,
        answer=answer,
        expires_at=int(time.time()) + max_age_seconds,
    )
    token = _serializer(settings, draw_id, purpose).dumps(claim.model_dump(mode="json"))
    if len(token) > MAX_SIGNED_TOKEN_LENGTH:
        raise ValueError("Check-in email link exceeds the allowed token length.")
    return f"{link}#{token}"


def create_dispatch_email_link(
    *, settings: AppSettings, draw_id: str, giver_id: str, answer: DispatchAnswer
) -> str:
    """Build a dispatch link whose signed fragment stays out of the initial request."""
    return create_check_in_email_link(
        settings=settings,
        draw_id=draw_id,
        giver_id=giver_id,
        answer=answer,
        purpose=CheckInPurpose.DISPATCH,
    )


@dataclass(frozen=True)
class ExpiredCheckInLink:
    """A verified destination for redelivery, without permission to submit an answer."""

    giver_id: str


ExpiredDispatchLink = ExpiredCheckInLink


def read_check_in_link(
    token: str,
    *,
    settings: AppSettings,
    draw_id: str,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
) -> DispatchEmailClaim | ExpiredCheckInLink | None:
    """Verify a purpose-scoped signature and enforce both signed and host deadlines."""
    if len(token) > MAX_SIGNED_TOKEN_LENGTH or not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        return None
    serializer = _serializer(settings, draw_id, purpose)
    try:
        payload, issued_at = serializer.loads(token, return_timestamp=True)
        claim = DispatchEmailClaim.model_validate(payload)
    except (BadData, ValidationError):
        return None
    now = int(time.time())
    age = now - int(issued_at.timestamp())
    if age < 0:
        return None
    spec = CHECK_IN_SPECS[purpose]
    max_age_seconds = int(getattr(settings, spec.email_max_age_setting))
    if age > max_age_seconds or now > claim.expires_at:
        return ExpiredCheckInLink(claim.giver_id)
    return claim


def read_dispatch_link(
    token: str, *, settings: AppSettings, draw_id: str
) -> DispatchEmailClaim | ExpiredDispatchLink | None:
    """Verify a dispatch signature and enforce both signed and host deadlines."""
    return read_check_in_link(
        token,
        settings=settings,
        draw_id=draw_id,
        purpose=CheckInPurpose.DISPATCH,
    )


def verify_check_in_email_token(
    token: str,
    *,
    settings: AppSettings,
    draw_id: str,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
) -> DispatchEmailClaim | None:
    """Authorize a check-in answer only while both deadlines allow it."""
    claim = read_check_in_link(token, settings=settings, draw_id=draw_id, purpose=purpose)
    return claim if isinstance(claim, DispatchEmailClaim) else None


def verify_dispatch_email_token(
    token: str, *, settings: AppSettings, draw_id: str
) -> DispatchEmailClaim | None:
    """Authorize a dispatch answer only while both deadlines allow it."""
    return verify_check_in_email_token(
        token,
        settings=settings,
        draw_id=draw_id,
        purpose=CheckInPurpose.DISPATCH,
    )
