"""Time-limited, answer-specific links for email dispatch confirmation."""

from __future__ import annotations

import hashlib
import re
import time

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, Field, HttpUrl, ValidationError

from app.constants import (
    DISPATCH_EMAIL_SIGNER_SALT,
    MAX_DISPATCH_TOKEN_LENGTH,
    MAX_PARTICIPANT_INPUT_LENGTH,
    ROUTE_DISPATCH_EMAIL,
    DispatchAnswer,
)
from app.settings import AppSettings


class DispatchEmailClaim(BaseModel, frozen=True, extra="forbid"):
    """The participant, answer and UTC deadline authorized by one email button."""

    giver_id: str = Field(min_length=1, max_length=MAX_PARTICIPANT_INPUT_LENGTH, pattern=r"\S")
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


def create_dispatch_email_link(
    *, settings: AppSettings, draw_id: str, giver_id: str, answer: DispatchAnswer
) -> str:
    """Build a link whose signed fragment stays out of the initial HTTP request."""
    base = HttpUrl(settings.portal_base_url)
    if (
        base.username is not None
        or base.password is not None
        or base.query is not None
        or base.fragment is not None
        or (settings.is_live and base.scheme != "https")
    ):
        raise ValueError("Invalid portal base URL for dispatch email links.")
    claim = DispatchEmailClaim(
        giver_id=giver_id,
        answer=answer,
        expires_at=int(time.time()) + settings.dispatch_email_max_age_seconds,
    )
    token = _serializer(settings, draw_id).dumps(claim.model_dump(mode="json"))
    if len(token) > MAX_DISPATCH_TOKEN_LENGTH:
        raise ValueError("Dispatch email link exceeds the allowed token length.")
    return f"{str(base).rstrip('/')}{ROUTE_DISPATCH_EMAIL}#{token}"


def verify_dispatch_email_token(
    token: str, *, settings: AppSettings, draw_id: str
) -> DispatchEmailClaim | None:
    """Return only the signed answer and giver for this environment and active draw."""
    if len(token) > MAX_DISPATCH_TOKEN_LENGTH or not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        return None
    serializer = _serializer(settings, draw_id)
    try:
        payload = serializer.loads(token, max_age=settings.dispatch_email_max_age_seconds)
        claim = DispatchEmailClaim.model_validate(payload)
    except (BadData, ValidationError):
        return None
    return claim if int(time.time()) <= claim.expires_at else None
