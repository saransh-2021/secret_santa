"""Contract tests for intent-only organizer campaign queue services."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from backend.constants import (
    ARRIVAL_CAMPAIGN_KINDS,
    DISPATCH_KINDS,
    RECEIPT_KINDS,
    AppEnv,
    EmailCampaignKind,
    ParticipantStatus,
)
from backend.database import CampaignConflictError
from backend.email import SeedBlocksMailError
from backend.models.domain import DrawManifest, compute_manifest_hash
from backend.services.campaigns import (
    CAMPAIGN_CHANGED_MESSAGE,
    NO_FAILED_RECIPIENTS_MESSAGE,
    CampaignQueueRetryError,
    MissingPinVaultError,
    QueuedCampaignResult,
    ReceiptCampaignGateError,
    enqueue_campaign_for_manifest,
    retry_queued_campaign,
)
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDriver, sample_manifest


def _settings(**updates: object) -> AppSettings:
    values: dict[str, object] = {
        "app_env": AppEnv.TEST,
        "reveal_date": date(2026, 12, 22),
    }
    values.update(updates)
    return AppSettings(**values)


def _manifest_with_updates(
    count: int = 5,
    *,
    entry_updates: dict[str, dict[str, object]] | None = None,
) -> DrawManifest:
    manifest = sample_manifest("draw-campaign-service", count=count)
    updates = entry_updates or {}
    entries = []
    for index, entry in enumerate(manifest.entries, start=1):
        identity = "johndoe" if index == 1 else f"johndoe{index:03d}"
        entry_update: dict[str, object] = {
            "giver_name": identity,
            "giver_email": f"{identity}@example.com",
        }
        entry_update.update(updates.get(entry.giver_id, {}))
        entries.append(entry.model_copy(update=entry_update))
    return manifest.model_copy(
        update={
            "entries": entries,
            "manifest_hash": compute_manifest_hash(
                draw_id=manifest.draw_id,
                environment=manifest.environment,
                created_at=manifest.created_at,
                entries=entries,
            ),
        }
    )


async def _enqueue(
    driver: InMemoryDriver,
    manifest: DrawManifest,
    kind: EmailCampaignKind,
    *,
    settings: AppSettings | None = None,
    include_revealed: bool = False,
    candidate_giver_ids: set[str] | None = None,
    ordered_giver_ids: Sequence[str] | None = None,
    force_early: bool = False,
) -> QueuedCampaignResult:
    return await enqueue_campaign_for_manifest(
        settings=settings or _settings(),
        queue=driver.recovery_queue,
        manifest=manifest,
        kind=kind,
        include_revealed=include_revealed,
        candidate_giver_ids=candidate_giver_ids,
        ordered_giver_ids=ordered_giver_ids,
        force_early=force_early,
    )


async def _fail_first_jobs(
    driver: InMemoryDriver,
    manifest: DrawManifest,
    *,
    count: int = 2,
) -> tuple[str, ...]:
    jobs = await driver.recovery_queue.ready_jobs(manifest, retry_failed=False)
    failed: list[str] = []
    for job in jobs[:count]:
        claim = await driver.recovery_queue.claim(job, retry_failed=False)
        assert claim is not None
        await driver.recovery_queue.finish(claim, sent=False)
        failed.append(job.giver_id)
    return tuple(failed)


@pytest.mark.parametrize("kind", list(EmailCampaignKind))
async def test_all_campaign_kinds_enqueue_as_intent_only(kind: EmailCampaignKind) -> None:
    settings = _settings()
    manifest = _manifest_with_updates()
    driver = InMemoryDriver()

    result = await _enqueue(
        driver,
        manifest,
        kind,
        settings=settings,
        force_early=kind in RECEIPT_KINDS,
    )

    expected_count = 1 if kind == EmailCampaignKind.EVENT_THANK_YOU else 5
    expected_arrival = (
        settings.for_draw(manifest).target_arrival() if kind in ARRIVAL_CAMPAIGN_KINDS else ""
    )
    assert isinstance(result, QueuedCampaignResult)
    assert result.draw_id == manifest.draw_id
    assert result.kind == kind
    assert result.queued_count == expected_count
    assert result.skipped_count == 0
    assert result.arrival_date_label == expected_arrival


@pytest.mark.parametrize("kind", list(EmailCampaignKind))
async def test_enqueue_never_decrypts_pins_or_pairings(
    kind: EmailCampaignKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve_pins = AsyncMock(side_effect=AssertionError("PIN decryption is forbidden"))
    decrypt_fallbacks = Mock(side_effect=AssertionError("pairing decryption is forbidden"))
    monkeypatch.setattr("backend.services.campaigns.resolve_manifest_pins", resolve_pins)
    monkeypatch.setattr(
        "backend.services.campaigns._decrypt_fallback_entries_sync",
        decrypt_fallbacks,
    )

    await _enqueue(
        InMemoryDriver(),
        _manifest_with_updates(),
        kind,
        force_early=kind in RECEIPT_KINDS,
    )

    resolve_pins.assert_not_awaited()
    decrypt_fallbacks.assert_not_called()


async def test_event_thank_you_queues_one_anchor_per_fifty_entry_chunk() -> None:
    manifest = _manifest_with_updates(count=55)
    driver = InMemoryDriver()

    result = await _enqueue(driver, manifest, EmailCampaignKind.EVENT_THANK_YOU)

    jobs = await driver.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert result.queued_count == 2
    assert {job.giver_id for job in jobs} == {"p_001", "p_051"}


@pytest.mark.parametrize(
    ("include_revealed", "queued_count", "skipped_count"),
    [(False, 1, 2), (True, 2, 1)],
)
async def test_reminders_filter_revealed_and_fallback_sent_entries(
    include_revealed: bool,
    queued_count: int,
    skipped_count: int,
) -> None:
    manifest = _manifest_with_updates(
        count=3,
        entry_updates={
            "p_001": {"status": ParticipantStatus.REVEALED},
            "p_002": {"status": ParticipantStatus.FALLBACK_SENT},
        },
    )
    driver = InMemoryDriver()

    result = await _enqueue(
        driver,
        manifest,
        EmailCampaignKind.REMINDERS,
        include_revealed=include_revealed,
    )

    jobs = await driver.recovery_queue.ready_jobs(manifest, retry_failed=False)
    expected = {"p_003", "p_001"} if include_revealed else {"p_003"}
    assert result.queued_count == queued_count
    assert result.skipped_count == skipped_count
    assert {job.giver_id for job in jobs} == expected


async def test_unrevealed_fallback_honors_candidates_order_and_eligibility() -> None:
    manifest = _manifest_with_updates(
        count=3,
        entry_updates={"p_002": {"status": ParticipantStatus.REVEALED}},
    )
    driver = InMemoryDriver()

    result = await _enqueue(
        driver,
        manifest,
        EmailCampaignKind.UNREVEALED_FALLBACK,
        candidate_giver_ids={"p_001", "p_002"},
        ordered_giver_ids=("p_003", "p_001", "p_002"),
    )

    jobs = await driver.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert result.queued_count == 1
    assert result.skipped_count == 1
    assert {job.giver_id for job in jobs} == {"p_001"}


@pytest.mark.parametrize("kind", sorted(DISPATCH_KINDS))
async def test_dispatch_campaigns_skip_confirmed_dispatches(kind: EmailCampaignKind) -> None:
    manifest = _manifest_with_updates(
        entry_updates={"p_002": {"dispatched": True}},
    )
    driver = InMemoryDriver()

    result = await _enqueue(driver, manifest, kind)

    jobs = await driver.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert result.queued_count == 4
    assert result.skipped_count == 1
    assert "p_002" not in {job.giver_id for job in jobs}


async def test_invites_require_an_encrypted_pin_vault() -> None:
    manifest = _manifest_with_updates(
        entry_updates={"p_001": {"pin_encrypted_blob": None}},
    )

    with pytest.raises(MissingPinVaultError):
        await _enqueue(InMemoryDriver(), manifest, EmailCampaignKind.INVITES)


@pytest.mark.parametrize("kind", sorted(RECEIPT_KINDS))
async def test_receipt_campaign_requires_gate_or_force_early(kind: EmailCampaignKind) -> None:
    settings = _settings(receipt_min_dispatched_percent=60)
    manifest = _manifest_with_updates(
        entry_updates={
            "p_001": {"dispatched": True},
            "p_002": {"dispatched": True},
        },
    )
    driver = InMemoryDriver()

    with pytest.raises(ReceiptCampaignGateError):
        await _enqueue(driver, manifest, kind, settings=settings)

    result = await _enqueue(driver, manifest, kind, settings=settings, force_early=True)
    assert result.queued_count == 5


async def test_seed_blocks_campaign_enqueue() -> None:
    driver = InMemoryDriver()
    manifest = _manifest_with_updates()

    with pytest.raises(SeedBlocksMailError):
        await _enqueue(
            driver,
            manifest,
            EmailCampaignKind.INVITES,
            settings=_settings(deterministic_seed=7),
        )

    assert await driver.recovery_queue.ready_jobs(manifest, retry_failed=False) == []


async def test_second_pending_campaign_enqueue_conflicts() -> None:
    driver = InMemoryDriver()
    manifest = _manifest_with_updates()
    await _enqueue(driver, manifest, EmailCampaignKind.INVITES)

    with pytest.raises(CampaignConflictError):
        await _enqueue(driver, manifest, EmailCampaignKind.INVITES)


async def test_live_retry_requeues_only_failed_recipients() -> None:
    driver = InMemoryDriver()
    manifest = _manifest_with_updates()
    kind = EmailCampaignKind.INVITES
    await _enqueue(driver, manifest, kind)
    failed = await _fail_first_jobs(driver, manifest)

    result = await retry_queued_campaign(
        settings=_settings(),
        queue=driver.recovery_queue,
        manifest=manifest,
        kind=kind,
        retry_at=None,
    )

    assert result.queued_count == 2
    assert failed == ("p_001", "p_002")
    assert await driver.recovery_queue.failed_campaign_targets(manifest, kind) == ()


async def test_conditional_retry_accepts_matching_draw_and_token() -> None:
    driver = InMemoryDriver()
    manifest = _manifest_with_updates()
    kind = EmailCampaignKind.INVITES
    await _enqueue(driver, manifest, kind)
    await _fail_first_jobs(driver, manifest)
    retry_at = await driver.recovery_queue.campaign_retry_at(manifest, kind)
    assert retry_at is not None

    result = await retry_queued_campaign(
        settings=_settings(),
        queue=driver.recovery_queue,
        manifest=manifest,
        kind=kind,
        retry_at=retry_at.isoformat(),
        expected_draw_id=manifest.draw_id,
    )

    assert result.queued_count == 2
    assert await driver.recovery_queue.failed_campaign_targets(manifest, kind) == ()


@pytest.mark.parametrize("failure", ["draw", "malformed", "stale"])
async def test_conditional_retry_rejects_changed_campaign_token(failure: str) -> None:
    driver = InMemoryDriver()
    manifest = _manifest_with_updates()
    kind = EmailCampaignKind.INVITES
    await _enqueue(driver, manifest, kind)
    await _fail_first_jobs(driver, manifest, count=1)
    retry_at = await driver.recovery_queue.campaign_retry_at(manifest, kind)
    assert retry_at is not None
    token = retry_at.isoformat()
    expected_draw_id = manifest.draw_id
    if failure == "draw":
        expected_draw_id = "draw-other"
    elif failure == "malformed":
        token = "not-an-iso-timestamp"
    else:
        token = (retry_at - timedelta(microseconds=1)).isoformat()

    with pytest.raises(CampaignQueueRetryError) as exc_info:
        await retry_queued_campaign(
            settings=_settings(),
            queue=driver.recovery_queue,
            manifest=manifest,
            kind=kind,
            retry_at=token,
            expected_draw_id=expected_draw_id,
        )

    assert str(exc_info.value) == CAMPAIGN_CHANGED_MESSAGE


async def test_retry_without_failed_recipients_is_rejected() -> None:
    driver = InMemoryDriver()
    manifest = _manifest_with_updates()
    kind = EmailCampaignKind.INVITES
    await _enqueue(driver, manifest, kind)

    with pytest.raises(CampaignQueueRetryError) as exc_info:
        await retry_queued_campaign(
            settings=_settings(),
            queue=driver.recovery_queue,
            manifest=manifest,
            kind=kind,
            retry_at=None,
        )

    assert str(exc_info.value) == NO_FAILED_RECIPIENTS_MESSAGE


async def test_seed_blocks_campaign_retry() -> None:
    driver = InMemoryDriver()
    manifest = _manifest_with_updates()
    kind = EmailCampaignKind.INVITES
    await _enqueue(driver, manifest, kind)
    await _fail_first_jobs(driver, manifest, count=1)

    with pytest.raises(SeedBlocksMailError):
        await retry_queued_campaign(
            settings=_settings(deterministic_seed=9),
            queue=driver.recovery_queue,
            manifest=manifest,
            kind=kind,
            retry_at=None,
        )


@pytest.mark.parametrize("kind", sorted(RECEIPT_KINDS))
@pytest.mark.parametrize("unlock", ["confirmations", "force_early"])
async def test_receipt_retry_requires_gate_or_explicit_unlock(
    kind: EmailCampaignKind,
    unlock: str,
) -> None:
    settings = _settings(receipt_min_dispatched_percent=100)
    driver = InMemoryDriver()
    manifest = _manifest_with_updates()
    await _enqueue(driver, manifest, kind, settings=settings, force_early=True)
    await _fail_first_jobs(driver, manifest, count=1)

    with pytest.raises(ReceiptCampaignGateError):
        await retry_queued_campaign(
            settings=settings,
            queue=driver.recovery_queue,
            manifest=manifest,
            kind=kind,
            retry_at=None,
        )

    retry_manifest = manifest
    force_early = unlock == "force_early"
    if unlock == "confirmations":
        retry_manifest = _manifest_with_updates(
            entry_updates={entry.giver_id: {"dispatched": True} for entry in manifest.entries},
        )
    result = await retry_queued_campaign(
        settings=settings,
        queue=driver.recovery_queue,
        manifest=retry_manifest,
        kind=kind,
        retry_at=None,
        force_early=force_early,
    )

    assert result.queued_count == 1
