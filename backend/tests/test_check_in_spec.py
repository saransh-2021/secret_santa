"""Contract tests for shared participant check-in metadata."""

from dataclasses import FrozenInstanceError, asdict

import pytest

from backend.constants import (
    CHECK_IN_RECOVERY_KIND_BY_PURPOSE,
    CHECK_IN_RECOVERY_KINDS,
    CHECK_IN_SPECS,
    DISPATCH_CLAIM_MAX_AGE_SECONDS,
    DISPATCH_CLAIM_PREFIX,
    DISPATCH_EMAIL_SIGNER_SALT,
    DISPATCH_KINDS,
    DISPATCH_SIGNER_SALT,
    RECEIPT_CLAIM_MAX_AGE_SECONDS,
    RECEIPT_CLAIM_PREFIX,
    RECEIPT_EMAIL_SIGNER_SALT,
    RECEIPT_KINDS,
    RECEIPT_SIGNER_SALT,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_DISPATCH_STATUS,
    ROUTE_RECEIPT_EMAIL,
    ROUTE_RECEIPT_STATUS,
    ROUTE_RESEND_DISPATCH,
    ROUTE_RESEND_RECEIPT,
    UNDISPATCHED_EXPORT_HEADERS,
    UNDISPATCHED_SHEET_NAME,
    UNRECEIVED_EXPORT_HEADERS,
    UNRECEIVED_SHEET_NAME,
    CheckInPurpose,
    DispatchCampaign,
    EmailCampaignKind,
    ReceiptCampaign,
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
        "export_headers": UNDISPATCHED_EXPORT_HEADERS,
        "export_sheet_name": UNDISPATCHED_SHEET_NAME,
    }
    assert DispatchCampaign.REQUEST.kind is spec.request_campaign_kind
    assert DispatchCampaign.REMINDERS.kind is spec.reminder_campaign_kind
    assert (
        frozenset({EmailCampaignKind.DISPATCH_REQUEST, EmailCampaignKind.DISPATCH_REMINDERS})
        == DISPATCH_KINDS
    )

    with pytest.raises(FrozenInstanceError):
        spec.status_attr = "changed"  # type: ignore[misc]


def test_receipt_check_in_spec_has_separate_storage_and_security_values() -> None:
    spec = CHECK_IN_SPECS[CheckInPurpose.RECEIPT]

    assert asdict(spec) == {
        "purpose": CheckInPurpose.RECEIPT,
        "status_attr": "received",
        "status_at_attr": "received_at",
        "request_attr": "receipt_request",
        "answer_form_field": "received",
        "token_form_field": "receipt_token",
        "status_route": ROUTE_RECEIPT_STATUS,
        "email_route": ROUTE_RECEIPT_EMAIL,
        "resend_route": ROUTE_RESEND_RECEIPT,
        "portal_signer_salt": RECEIPT_SIGNER_SALT,
        "email_signer_salt": RECEIPT_EMAIL_SIGNER_SALT,
        "claim_prefix": RECEIPT_CLAIM_PREFIX,
        "claim_max_age_seconds": RECEIPT_CLAIM_MAX_AGE_SECONDS,
        "email_max_age_setting": "receipt_email_max_age_seconds",
        "request_campaign_kind": EmailCampaignKind.RECEIPT_REQUEST,
        "reminder_campaign_kind": EmailCampaignKind.RECEIPT_REMINDERS,
        "recovery_kind": RecoveryKind.RECEIPT,
        "export_headers": UNRECEIVED_EXPORT_HEADERS,
        "export_sheet_name": UNRECEIVED_SHEET_NAME,
    }
    assert ReceiptCampaign.REQUEST.kind is spec.request_campaign_kind
    assert ReceiptCampaign.REMINDERS.kind is spec.reminder_campaign_kind
    assert (
        frozenset({EmailCampaignKind.RECEIPT_REQUEST, EmailCampaignKind.RECEIPT_REMINDERS})
        == RECEIPT_KINDS
    )


def test_combined_recovery_has_one_queue_kind_per_purpose() -> None:
    assert CHECK_IN_RECOVERY_KIND_BY_PURPOSE == {
        CheckInPurpose.DISPATCH: RecoveryKind.CHECK_IN_DISPATCH,
        CheckInPurpose.RECEIPT: RecoveryKind.CHECK_IN_RECEIPT,
    }
    assert (
        frozenset(
            {
                RecoveryKind.CHECK_IN,
                RecoveryKind.CHECK_IN_DISPATCH,
                RecoveryKind.CHECK_IN_RECEIPT,
            }
        )
        == CHECK_IN_RECOVERY_KINDS
    )


def test_dispatch_request_rename_preserves_legacy_import_and_json_keys() -> None:
    request = CheckInRequest(sent_at="2026-12-18T10:00:00Z", arrival_date_label="Dec 24")

    assert DispatchRequest is CheckInRequest
    assert request.model_dump(mode="json") == {
        "sent_at": "2026-12-18T10:00:00Z",
        "arrival_date_label": "Dec 24",
    }
    assert DispatchRequest.model_validate_json(request.model_dump_json()) == request
