"""Focused storage contract for relational row implementations."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from backend.constants import AppEnv, EmailCampaignKind, ParticipantStatus
from backend.models.domain import CampaignDelivery, EnvironmentSettings, ParticipantInput
from backend.services import campaigns
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryCommittedStore, sample_manifest


async def test_focused_store_operations_round_trip_through_manifest() -> None:
    """Focused calls update one concern and still assemble one application manifest."""
    store = InMemoryCommittedStore()
    manifest = sample_manifest("draw-interface-001")

    await store.create_draw(manifest)
    revealed = await store.record_reveal(
        manifest.draw_id,
        "p_001",
        "2026-12-10T10:00:00+00:00",
    )
    dispatched = await store.record_dispatch(
        manifest.draw_id,
        "p_002",
        dispatched=True,
        updated_at_iso="2026-12-10T10:05:00+00:00",
    )
    delivery = CampaignDelivery(
        recorded_at="2026-12-10T10:10:00+00:00",
        sent=("p_001",),
        failed=("p_002",),
        arrival_date_label="Dec 22nd",
    )
    await store.record_campaign_result(
        manifest.draw_id,
        EmailCampaignKind.REMINDERS,
        delivery,
    )

    assert revealed.status == ParticipantStatus.REVEALED
    assert dispatched.dispatched is True
    assembled = await store.read_active_draw()
    assert assembled is not None
    assert assembled.entries[0].reveal_count == 1
    assert assembled.entries[1].dispatched is True
    assert assembled.deliveries[EmailCampaignKind.REMINDERS] == delivery


async def test_focused_store_round_trips_registrations_and_environment_settings() -> None:
    """The fake exposes typed settings and signups independently of an active draw."""
    store = InMemoryCommittedStore()
    participant = ParticipantInput(
        giver_id="registration-001",
        name="John Doe",
        email="johndoe@example.com",
        address="1 Test Street",
        phone="",
    )
    await store.write_registrations([participant], registration_open=True)

    settings = EnvironmentSettings(
        environment=AppEnv.TEST,
        active_draw_id=None,
        registration_open=True,
        reveal_day_pairings_enabled=True,
        pairing_swaps_enabled=False,
        email_worker_poll_seconds=60,
        email_worker_plugin=None,
        event_name="Secret Santa",
        event_budget=Decimal("500.00"),
        event_currency="INR",
        dispatch_date=date(2026, 12, 15),
        reveal_date=date(2026, 12, 22),
        dispatch_email_max_age_seconds=604800,
        pin_recovery_minutes=15,
        recovery_email_cooldown_seconds=300,
        recovery_ip_max_requests=10,
        email_worker_checked_at=datetime(2026, 12, 10, 10, tzinfo=UTC),
        updated_at=datetime(2026, 12, 10, 10, tzinfo=UTC),
    )
    await store.write_environment_settings(settings)

    assert await store.read_registrations() == ([participant], True)
    assert await store.read_environment_settings() == settings


async def test_campaign_retry_derives_revealed_eligibility_from_failed_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Campaign rows need no persisted include_revealed campaign-level flag."""
    manifest = sample_manifest()
    manifest.entries[0].status = ParticipantStatus.REVEALED
    manifest.deliveries[EmailCampaignKind.REMINDERS] = CampaignDelivery(
        recorded_at="2026-12-10T10:10:00+00:00",
        sent=("p_002",),
        failed=("p_001",),
    )

    async def pins_for_retry(*args: object, **kwargs: object) -> dict[str, str]:
        """Return the one synthetic PIN needed to render the retry."""
        del args, kwargs
        return {"p_001": "AbCdEf12"}

    monkeypatch.setattr(campaigns, "resolve_manifest_pins", pins_for_retry)
    retry = await campaigns.build_retry_batch(
        manifest,
        EmailCampaignKind.REMINDERS,
        AppSettings(),
        pbkdf2_iterations=1_000,
    )

    assert retry is not None
    assert retry.giver_ids == ("p_001",)
    assert retry.include_revealed is True
    assert not hasattr(manifest.deliveries[EmailCampaignKind.REMINDERS], "include_revealed")
