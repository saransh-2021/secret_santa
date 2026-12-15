"""Time-limited, answer-specific links for email dispatch confirmation."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, Field, HttpUrl, ValidationError

from app.constants import (
    DISPATCH_EMAIL_SIGNER_SALT,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_SIGNED_TOKEN_LENGTH,
    ROUTE_DISPATCH_EMAIL,
    DispatchAnswer,
)
from app.settings import AppSettings


class DispatchEmailClaim(BaseModel, frozen=True, extra="forbid"):
    """The participant, answer and UTC deadline authorized by one email button."""

    giver_id: str = Field(min_length=1, max_length=MAX_CREDENTIAL_INPUT_LENGTH, pattern=r"\S")
    answer: DispatchAnswer
    expires_at: int


def _serializer(settings: AppSettings, draw_id: str) -> URLSafeTimedSerializer:
    secret = settings.admin_session_secret.get_secret_value()
    if not secret.strip() or not draw_id.strip():
        raise ValueError("Dispatch email links require a signing key and an active draw.")
    return URLSafeTimedSerializer(
        secret,
        salt=f"{DISPATCH_EMAIL_SIGNER_SALT}:{settings.app_env.value}:{draw_id}",
        signer_kwargs={"digest_method": hashlib.sha256},
    )


def email_portal_base(settings: AppSettings) -> str:
    """Validate the configured origin before composing private participant links."""
    base = HttpUrl(settings.portal_base_url)
    if (
        base.username is not None
        or base.password is not None
        or base.query is not None
        or base.fragment is not None
        or (settings.is_live and base.scheme != "https")
    ):
        raise ValueError("Invalid portal base URL for participant links.")
    return str(base).rstrip("/")


def create_dispatch_email_link(
    *, settings: AppSettings, draw_id: str, giver_id: str, answer: DispatchAnswer
) -> str:
    """Build a link whose signed fragment stays out of the initial HTTP request."""
    base = email_portal_base(settings)
    claim = DispatchEmailClaim(
        giver_id=giver_id,
        answer=answer,
        expires_at=int(time.time()) + settings.dispatch_email_max_age_seconds,
    )
    token = _serializer(settings, draw_id).dumps(claim.model_dump(mode="json"))
    if len(token) > MAX_SIGNED_TOKEN_LENGTH:
        raise ValueError("Dispatch email link exceeds the allowed token length.")
    return f"{base}{ROUTE_DISPATCH_EMAIL}#{token}"


@dataclass(frozen=True)
class ExpiredDispatchLink:
    """A verified destination for redelivery, without permission to submit an answer."""

    giver_id: str


def read_dispatch_link(
    token: str, *, settings: AppSettings, draw_id: str
) -> DispatchEmailClaim | ExpiredDispatchLink | None:
    """Verify the signature once and enforce both the issuer's and host's deadlines."""
    if len(token) > MAX_SIGNED_TOKEN_LENGTH or not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        return None
    serializer = _serializer(settings, draw_id)
    try:
        payload, issued_at = serializer.loads(token, return_timestamp=True)
        claim = DispatchEmailClaim.model_validate(payload)
    except (BadData, ValidationError):
        return None
    now = int(time.time())
    age = now - int(issued_at.timestamp())
    if age < 0:
        return None
    if age > settings.dispatch_email_max_age_seconds or now > claim.expires_at:
        return ExpiredDispatchLink(claim.giver_id)
    return claim


def verify_dispatch_email_token(
    token: str, *, settings: AppSettings, draw_id: str
) -> DispatchEmailClaim | None:
    """Authorize an answer only while both the issuer and server deadlines allow it."""
    claim = read_dispatch_link(token, settings=settings, draw_id=draw_id)
    return claim if isinstance(claim, DispatchEmailClaim) else None
