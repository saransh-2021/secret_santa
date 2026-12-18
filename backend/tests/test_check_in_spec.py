"""Contract tests for shared participant check-in metadata."""

from dataclasses import FrozenInstanceError, asdict

import pytest

from backend.constants import (
    CHECK_IN_SPECS,
    DISPATCH_CLAIM_MAX_AGE_SECONDS,
    DISPATCH_CLAIM_PREFIX,
    DISPATCH_EMAIL_SIGNER_SALT,
    DISPATCH_SIGNER_SALT,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_DISPATCH_STATUS,
    ROUTE_RESEND_DISPATCH,
    UNDISPATCHED_EXPORT_HEADERS,
    UNDISPATCHED_SHEET_NAME,
    BufferTxOp,
    CheckInPurpose,
    DispatchCampaign,
    EmailCampaignKind,
    RecoveryKind,
)
from backend.models.domain import CheckInRequest, DispatchRequest


def test_dispatch_check_in_spec_preserves_existing_values() -> None:
    spec = CHECK_IN_SPECS[CheckInPurpose.DISPATCH]

    assert asdict(spec) == {
        "purpose": CheckInPurpose.DISPATCH,
        "status_attr": "dispatched",
        "status_at_attr": "dispatched_at",
        "request_attr": "dispatch_request",
        "answer_form_field": "dispatched",
        "token_form_field": "dispatch_token",
        "status_route": ROUTE_DISPATCH_STATUS,
        "email_route": ROUTE_DISPATCH_EMAIL,
        "resend_route": ROUTE_RESEND_DISPATCH,
        "portal_signer_salt": DISPATCH_SIGNER_SALT,
        "email_signer_salt": DISPATCH_EMAIL_SIGNER_SALT,
        "claim_prefix": DISPATCH_CLAIM_PREFIX,
        "claim_max_age_seconds": DISPATCH_CLAIM_MAX_AGE_SECONDS,
        "email_max_age_setting": "dispatch_email_max_age_seconds",
        "request_campaign_kind": EmailCampaignKind.DISPATCH_REQUEST,
        "reminder_campaign_kind": EmailCampaignKind.DISPATCH_REMINDERS,
        "recovery_kind": RecoveryKind.DISPATCH,
        "buffer_op": BufferTxOp.DISPATCH_STATUS,
        "export_headers": UNDISPATCHED_EXPORT_HEADERS,
        "export_sheet_name": UNDISPATCHED_SHEET_NAME,
    }
    assert DispatchCampaign.REQUEST.kind is spec.request_campaign_kind
    assert DispatchCampaign.REMINDERS.kind is spec.reminder_campaign_kind

    with pytest.raises(FrozenInstanceError):
        spec.status_attr = "changed"  # type: ignore[misc]


def test_dispatch_request_rename_preserves_legacy_import_and_json_keys() -> None:
    request = CheckInRequest(sent_at="2026-12-18T10:00:00Z", arrival_date_label="Dec 24")

    assert DispatchRequest is CheckInRequest
    assert request.model_dump(mode="json") == {
        "sent_at": "2026-12-18T10:00:00Z",
        "arrival_date_label": "Dec 24",
    }
    assert DispatchRequest.model_validate_json(request.model_dump_json()) == request
