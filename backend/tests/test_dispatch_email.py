"""Email response links are independent of the participant portal."""

from __future__ import annotations

import secrets
import time
from urllib.parse import urlsplit

import pytest
from itsdangerous import TimestampSigner
from pydantic import SecretStr, ValidationError

from backend.constants import (
    DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS,
    DISPATCH_CLAIM_MAX_AGE_SECONDS,
    MAX_SIGNED_TOKEN_LENGTH,
    ROUTE_DISPATCH_EMAIL,
    AppEnv,
    CheckInPurpose,
    DispatchAnswer,
)
from backend.security.dispatch_email import (
    create_check_in_email_link,
    create_dispatch_email_link,
    verify_check_in_email_token,
    verify_dispatch_email_token,
)
from backend.security.mfa import (
    create_check_in_token,
    create_dispatch_token,
    verify_check_in_token,
    verify_dispatch_token,
)
from backend.settings import AppSettings

DRAW_ID = "draw-1"
GIVER_ID = "p_001"


@pytest.fixture
def settings() -> AppSettings:
    return AppSettings(
        app_env=AppEnv.TEST,
        admin_session_secret=SecretStr(secrets.token_urlsafe()),
        portal_base_url="https://example.com/event/",
        dispatch_email_max_age_seconds=DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS,
    )


def _link(
    settings: AppSettings, answer: DispatchAnswer = DispatchAnswer.YES, giver_id: str = GIVER_ID
) -> str:
    return create_dispatch_email_link(
        settings=settings, draw_id=DRAW_ID, giver_id=giver_id, answer=answer
    )


@pytest.mark.parametrize("answer", list(DispatchAnswer))
@pytest.mark.parametrize("giver_id", [GIVER_ID, "p_002"])
def test_button_authorizes_only_its_giver_and_answer(
    settings: AppSettings, giver_id: str, answer: DispatchAnswer
) -> None:
    link = urlsplit(_link(settings, answer, giver_id))
    expected = f"https://example.com/event{ROUTE_DISPATCH_EMAIL}"
    assert link._replace(fragment="").geturl() == expected
    claim = verify_dispatch_email_token(link.fragment, settings=settings, draw_id=DRAW_ID)
    assert claim is not None
    assert claim.giver_id == giver_id
    assert claim.answer == answer


def test_email_link_is_scoped_to_draw_environment_and_key(settings: AppSettings) -> None:
    token = urlsplit(_link(settings)).fragment
    assert verify_dispatch_email_token(token, settings=settings, draw_id="draw-2") is None
    for changed in (
        settings.model_copy(update={"app_env": AppEnv.LIVE}),
        settings.model_copy(update={"admin_session_secret": SecretStr(secrets.token_urlsafe())}),
    ):
        assert verify_dispatch_email_token(token, settings=changed, draw_id=DRAW_ID) is None


def test_email_link_rejects_altered_or_invalid_tokens(settings: AppSettings) -> None:
    token = urlsplit(_link(settings)).fragment
    other = urlsplit(_link(settings, DispatchAnswer.NO, "p_002")).fragment
    swapped = other.rsplit(".", 1)[0] + "." + token.rsplit(".", 1)[1]
    for invalid in ("", "invalid", token + "!", swapped, "a" * (MAX_SIGNED_TOKEN_LENGTH + 1)):
        assert verify_dispatch_email_token(invalid, settings=settings, draw_id=DRAW_ID) is None


def test_dispatch_and_receipt_email_tokens_are_not_interchangeable(settings: AppSettings) -> None:
    """Receipt and dispatch email links use separate cryptographic domains."""
    dispatch = urlsplit(_link(settings)).fragment
    receipt_link = create_check_in_email_link(
        settings=settings,
        draw_id=DRAW_ID,
        giver_id=GIVER_ID,
        answer=DispatchAnswer.YES,
        purpose=CheckInPurpose.RECEIPT,
    )
    receipt = urlsplit(receipt_link).fragment

    assert (
        verify_check_in_email_token(
            dispatch,
            settings=settings,
            draw_id=DRAW_ID,
            purpose=CheckInPurpose.RECEIPT,
        )
        is None
    )
    assert verify_dispatch_email_token(receipt, settings=settings, draw_id=DRAW_ID) is None


def test_portal_and_email_tokens_are_not_interchangeable(settings: AppSettings) -> None:
    key = settings.admin_session_secret.get_secret_value()
    portal = create_dispatch_token(secret_key=key, draw_id=DRAW_ID, giver_id=GIVER_ID)
    email = urlsplit(_link(settings)).fragment
    assert verify_dispatch_email_token(portal, settings=settings, draw_id=DRAW_ID) is None
    assert not verify_dispatch_token(email, secret_key=key, draw_id=DRAW_ID, giver_id=GIVER_ID)


def test_purpose_aware_helpers_preserve_dispatch_token_fixtures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = AppSettings(
        app_env=AppEnv.TEST,
        admin_session_secret=SecretStr("s" * 40),
        portal_base_url="https://example.com/event/",
        dispatch_email_max_age_seconds=DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS,
    )
    monkeypatch.setattr(time, "time", lambda: 100)
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 100)

    email_link = create_check_in_email_link(
        settings=settings,
        draw_id=DRAW_ID,
        giver_id=GIVER_ID,
        answer=DispatchAnswer.YES,
        purpose=CheckInPurpose.DISPATCH,
    )
    email_token = urlsplit(email_link).fragment
    portal_token = create_check_in_token(
        secret_key="s" * 40,
        draw_id=DRAW_ID,
        giver_id=GIVER_ID,
        purpose=CheckInPurpose.DISPATCH,
    )

    assert email_link == (
        "https://example.com/event/dispatch-confirm#"
        "eyJnaXZlcl9pZCI6InBfMDAxIiwiYW5zd2VyIjoieWVzIiwiZXhwaXJlc19hdCI6NjA0OTAwfQ."
        "ZA.AysH3A3_FCoFfR1coj7pU8LVVW1Imu_ARNKR-bbxGSU"
    )
    assert portal_token == "dispatch:draw-1:p_001.ZA.goj-MmMp1jIexhn58kI_Qowjd_E"
    assert (
        verify_check_in_email_token(
            email_token,
            settings=settings,
            draw_id=DRAW_ID,
            purpose=CheckInPurpose.DISPATCH,
        )
        is not None
    )
    assert verify_check_in_token(
        portal_token,
        secret_key="s" * 40,
        draw_id=DRAW_ID,
        giver_id=GIVER_ID,
        purpose=CheckInPurpose.DISPATCH,
    )


def test_email_lifetime_is_independent_and_configurable(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    token = urlsplit(_link(settings)).fragment
    now += DISPATCH_CLAIM_MAX_AGE_SECONDS + 1
    assert verify_dispatch_email_token(token, settings=settings, draw_id=DRAW_ID) is not None
    shorter = settings.model_copy(update={"dispatch_email_max_age_seconds": 60})
    assert verify_dispatch_email_token(token, settings=shorter, draw_id=DRAW_ID) is None
    now = 100 + DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS + 1
    assert verify_dispatch_email_token(token, settings=settings, draw_id=DRAW_ID) is None


def test_host_cannot_extend_a_drafted_links_lifetime(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    organizer = settings.model_copy(update={"dispatch_email_max_age_seconds": 60})
    token = urlsplit(_link(organizer)).fragment
    now += organizer.dispatch_email_max_age_seconds
    assert verify_dispatch_email_token(token, settings=settings, draw_id=DRAW_ID) is not None
    now += 1
    assert verify_dispatch_email_token(token, settings=settings, draw_id=DRAW_ID) is None


def test_invalid_email_configuration_is_rejected(settings: AppSettings) -> None:
    with pytest.raises(ValidationError):
        AppSettings(dispatch_email_max_age_seconds=0)
    with pytest.raises(ValidationError):
        AppSettings(admin_secret_path=ROUTE_DISPATCH_EMAIL)
    with pytest.raises(ValueError, match="signing key"):
        _link(settings.model_copy(update={"admin_session_secret": SecretStr("")}))
    with pytest.raises(ValueError, match="portal base URL"):
        _link(settings.model_copy(update={"portal_base_url": "https://example.com/#fragment"}))
    insecure = {"app_env": AppEnv.LIVE, "portal_base_url": "http://example.com"}
    with pytest.raises(ValueError, match="portal base URL"):
        _link(settings.model_copy(update=insecure))
