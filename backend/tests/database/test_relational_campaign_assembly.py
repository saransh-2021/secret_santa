"""Fail-closed assembly for persisted relational campaign rows."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from backend.constants import AppEnv, EmailCampaignKind, RecoveryState
from backend.database import ManifestImmutabilityError
from backend.database.relational import assemble_manifest, draw_row, participant_row
from backend.tests.fakes import sample_manifest

_RECORDED_AT = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


def _assembly_rows() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build one valid draw and its participant rows for relational assembly."""
    manifest = sample_manifest("draw-campaign-assembly", count=3)
    return draw_row(manifest), [
        participant_row(manifest.draw_id, entry) for entry in manifest.entries
    ]


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("kind", "private-invalid-kind-marker"),
        ("state", "private-invalid-state-marker"),
    ],
)
def test_campaign_assembly_rejects_unknown_persisted_values(field: str, invalid_value: str) -> None:
    """Unknown campaign rows fail generically instead of disappearing from history."""
    stored_draw, participants = _assembly_rows()
    participant_marker = "private-participant-marker"
    arrival_marker = "private-arrival-marker"
    row = {
        "giver_id": participant_marker,
        "kind": EmailCampaignKind.INVITES.value,
        "state": RecoveryState.SENT.value,
        "sent_at": _RECORDED_AT,
        "arrival_date_label": arrival_marker,
    }
    row[field] = invalid_value

    with pytest.raises(ManifestImmutabilityError) as caught:
        assemble_manifest(
            stored_draw,
            participants,
            [row],
            environment=AppEnv.TEST,
        )

    message = str(caught.value)
    assert message == "Stored campaign history is invalid."
    assert invalid_value not in message
    assert participant_marker not in message
    assert arrival_marker not in message


def test_campaign_assembly_keeps_only_valid_completed_rows() -> None:
    """Pending rows stay excluded while sent and failed outcomes remain visible."""
    stored_draw, participants = _assembly_rows()
    participant_ids = [str(row["giver_id"]) for row in participants]
    email_rows = [
        {
            "giver_id": participant_ids[0],
            "kind": EmailCampaignKind.REMINDERS.value,
            "state": RecoveryState.PENDING.value,
            "sent_at": _RECORDED_AT,
            "arrival_date_label": "Pending",
        },
        {
            "giver_id": participant_ids[1],
            "kind": EmailCampaignKind.REMINDERS.value,
            "state": RecoveryState.SENT.value,
            "sent_at": _RECORDED_AT,
            "arrival_date_label": "Dec 22nd",
        },
        {
            "giver_id": participant_ids[2],
            "kind": EmailCampaignKind.REMINDERS.value,
            "state": RecoveryState.FAILED.value,
            "sent_at": _RECORDED_AT,
            "arrival_date_label": "Dec 22nd",
        },
    ]

    manifest = assemble_manifest(
        stored_draw,
        participants,
        email_rows,
        environment=AppEnv.TEST,
    )

    delivery = manifest.deliveries[EmailCampaignKind.REMINDERS]
    assert delivery.sent == (participant_ids[1],)
    assert delivery.failed == (participant_ids[2],)
    assert delivery.arrival_date_label == "Dec 22nd"
