"""Contracts for resolving and executing organizer CLI mail delivery."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from backend.cli.context import managed_database, managed_repository, require_manifest
from backend.cli.delivery import (
    CliUsageError,
    DirectDeliveryCounts,
    ResolvedCliDelivery,
    consumer_readiness_hint,
    deliver_campaign_batch,
    resolve_init_draw_delivery,
    resolve_mail_delivery,
)
from backend.constants import (
    CAMPAIGN_DRAFT_DIRS,
    RETRY_DRAFTS_DIR,
    CliInitDrawAction,
    CliMailAction,
    CliMailTransport,
    EmailCampaignKind,
    EmailWorkerPlugin,
    OutlookMode,
)
from backend.email import PartialDeliveryError
from backend.models.domain import EnvironmentSettings
from backend.services.campaigns import CampaignBatch
from backend.services.mailer import PreparedEmail, SeedBlocksMailError
from backend.settings import AppSettings
from backend.tests.fakes import (
    InMemoryDatabasePlugin,
    InMemoryEmailPlugin,
    sample_manifest,
)


def _settings(
    *,
    outlook_mode: OutlookMode = OutlookMode.NONE,
    deterministic_seed: int | None = None,
) -> AppSettings:
    """Build isolated test settings without reading process or dotenv values."""
    return AppSettings(
        _env_file=None,
        outlook_mode=outlook_mode,
        deterministic_seed=deterministic_seed,
    )


def _campaign_batch(*, count: int = 1) -> CampaignBatch:
    """Build a synthetic direct-delivery batch with stable participant IDs."""
    giver_ids = tuple(f"p_{index:03d}" for index in range(1, count + 1))
    named_emails = [
        (
            f"{giver_id}.eml",
            PreparedEmail(
                to="johndoe@example.com",
                subject=f"Synthetic {giver_id} subject",
                plain_body=f"Synthetic message for {giver_id}",
                html_body=f"<p>Synthetic message for {giver_id}</p>",
            ),
        )
        for giver_id in giver_ids
    ]
    return CampaignBatch(
        kind=EmailCampaignKind.INVITES,
        zip_filename="invites.zip",
        named_emails=named_emails,
        giver_ids=giver_ids,
    )


def _eml_files(directory: Path) -> list[Path]:
    """Return all audit files below one delivery directory."""
    return list(directory.rglob("*.eml"))


def _assert_draft_local(
    resolved: ResolvedCliDelivery,
    *,
    expected_action: CliMailAction | CliInitDrawAction,
) -> None:
    """Assert the fail-safe local drafting shape."""
    assert resolved.action == expected_action
    assert resolved.via == CliMailTransport.LOCAL
    assert resolved.outlook_mode == OutlookMode.NONE
    assert resolved.is_queue is False
    assert resolved.smtp_send is False


def test_campaign_draft_directories_cover_every_campaign_kind() -> None:
    """Every campaign has one Path below drafts, with retries in its own namespace."""
    assert set(CAMPAIGN_DRAFT_DIRS) == set(EmailCampaignKind)
    assert len(CAMPAIGN_DRAFT_DIRS) == 9
    for directory in CAMPAIGN_DRAFT_DIRS.values():
        assert isinstance(directory, Path)
        assert directory.parts
        assert directory.parts[0] == "drafts"
        assert directory != Path("drafts")
    assert Path("drafts/retries") == RETRY_DRAFTS_DIR


@pytest.mark.parametrize(
    ("outlook_mode", "expected_via", "expected_is_queue"),
    [
        (OutlookMode.NONE, CliMailTransport.LOCAL, False),
        (OutlookMode.DRAFTS, CliMailTransport.OUTLOOK, False),
    ],
)
def test_resolve_mail_delivery_defaults_allow_non_sending_modes_with_seed(
    outlook_mode: OutlookMode,
    expected_via: CliMailTransport,
    expected_is_queue: bool,
) -> None:
    """Implicit local and Outlook drafting remain allowed for seeded test draws."""
    resolved = resolve_mail_delivery(
        action=None,
        via=None,
        settings=_settings(outlook_mode=outlook_mode, deterministic_seed=42),
    )

    assert resolved.action == CliInitDrawAction.DRAFT
    assert resolved.via == expected_via
    assert resolved.outlook_mode == outlook_mode
    assert resolved.is_queue is expected_is_queue
    assert resolved.smtp_send is False


def test_resolve_mail_delivery_defaults_to_outlook_send() -> None:
    """An implicit Outlook send mode selects Outlook as the real transport."""
    resolved = resolve_mail_delivery(
        action=None,
        via=None,
        settings=_settings(outlook_mode=OutlookMode.SEND),
    )

    assert resolved.action == CliInitDrawAction.SEND
    assert resolved.via == CliMailTransport.OUTLOOK
    assert resolved.outlook_mode == OutlookMode.SEND
    assert resolved.is_queue is False
    assert resolved.smtp_send is False


@pytest.mark.parametrize(
    ("action", "expected_action"),
    [
        (CliMailAction.SEND, CliInitDrawAction.SEND),
        (CliMailAction.QUEUE, CliMailAction.QUEUE),
    ],
)
def test_resolve_mail_delivery_rejects_seeded_real_delivery(
    action: CliMailAction,
    expected_action: CliInitDrawAction | CliMailAction,
) -> None:
    """Seeded draws cannot make implicit or explicit real-delivery choices."""
    del expected_action
    via = None if action == CliMailAction.QUEUE else CliMailTransport.OUTLOOK
    with pytest.raises(SeedBlocksMailError):
        resolve_mail_delivery(
            action=action,
            via=via,
            settings=_settings(outlook_mode=OutlookMode.SEND, deterministic_seed=42),
        )


def test_resolve_mail_delivery_defaults_reject_seeded_outlook_send() -> None:
    """The settings default cannot bypass deterministic-seed send protection."""
    with pytest.raises(SeedBlocksMailError):
        resolve_mail_delivery(
            action=None,
            via=None,
            settings=_settings(outlook_mode=OutlookMode.SEND, deterministic_seed=42),
        )


@pytest.mark.parametrize("via", [None, CliMailTransport.LOCAL])
def test_resolve_mail_delivery_explicit_draft_forces_local_files(
    via: CliMailTransport | None,
) -> None:
    """Explicit draft and local draft override configured Outlook sending."""
    resolved = resolve_mail_delivery(
        action=CliMailAction.DRAFT,
        via=via,
        settings=_settings(outlook_mode=OutlookMode.SEND, deterministic_seed=42),
    )

    _assert_draft_local(resolved, expected_action=CliMailAction.DRAFT)


@pytest.mark.parametrize("via", [None, CliMailTransport.LOCAL])
def test_resolve_init_draw_delivery_explicit_draft_forces_local_files(
    via: CliMailTransport | None,
) -> None:
    """Init-draw drafting cannot be escalated by the configured Outlook mode."""
    resolved = resolve_init_draw_delivery(
        action=CliInitDrawAction.DRAFT,
        via=via,
        settings=_settings(outlook_mode=OutlookMode.SEND, deterministic_seed=42),
    )

    _assert_draft_local(resolved, expected_action=CliInitDrawAction.DRAFT)


def test_explicit_outlook_drafts_are_valid_for_both_resolvers() -> None:
    """Both command families allow explicitly requested Outlook drafts with a seed."""
    settings = _settings(outlook_mode=OutlookMode.SEND, deterministic_seed=42)

    mail = resolve_mail_delivery(
        action=CliMailAction.DRAFT,
        via=CliMailTransport.OUTLOOK,
        settings=settings,
    )
    init_draw = resolve_init_draw_delivery(
        action=CliInitDrawAction.DRAFT,
        via=CliMailTransport.OUTLOOK,
        settings=settings,
    )

    for resolved in (mail, init_draw):
        assert resolved.via == CliMailTransport.OUTLOOK
        assert resolved.outlook_mode == OutlookMode.DRAFTS
        assert resolved.is_queue is False
        assert resolved.smtp_send is False
    assert mail.action == CliMailAction.DRAFT
    assert init_draw.action == CliInitDrawAction.DRAFT


def test_explicit_outlook_send_is_valid_for_both_resolvers() -> None:
    """Both command families represent Outlook sending without enabling SMTP."""
    settings = _settings()

    mail = resolve_mail_delivery(
        action=CliMailAction.SEND,
        via=CliMailTransport.OUTLOOK,
        settings=settings,
    )
    init_draw = resolve_init_draw_delivery(
        action=CliInitDrawAction.SEND,
        via=CliMailTransport.OUTLOOK,
        settings=settings,
    )

    for resolved in (mail, init_draw):
        assert resolved.via == CliMailTransport.OUTLOOK
        assert resolved.outlook_mode == OutlookMode.SEND
        assert resolved.is_queue is False
        assert resolved.smtp_send is False


def test_explicit_smtp_send_is_valid_for_both_resolvers() -> None:
    """Both command families represent direct SMTP sending without Outlook."""
    settings = _settings(outlook_mode=OutlookMode.SEND)

    mail = resolve_mail_delivery(
        action=CliMailAction.SEND,
        via=CliMailTransport.SMTP,
        settings=settings,
    )
    init_draw = resolve_init_draw_delivery(
        action=CliInitDrawAction.SEND,
        via=CliMailTransport.SMTP,
        settings=settings,
    )

    for resolved in (mail, init_draw):
        assert resolved.via == CliMailTransport.SMTP
        assert resolved.outlook_mode == OutlookMode.NONE
        assert resolved.is_queue is False
        assert resolved.smtp_send is True


@pytest.mark.parametrize("via", [CliMailTransport.OUTLOOK, CliMailTransport.SMTP])
def test_explicit_real_send_rejects_seed_for_both_resolvers(
    via: CliMailTransport,
) -> None:
    """Every explicit real send remains blocked by the deterministic seed."""
    settings = _settings(deterministic_seed=42)

    with pytest.raises(SeedBlocksMailError):
        resolve_mail_delivery(action=CliMailAction.SEND, via=via, settings=settings)
    with pytest.raises(SeedBlocksMailError):
        resolve_init_draw_delivery(action=CliInitDrawAction.SEND, via=via, settings=settings)


def test_explicit_queue_is_a_distinct_mail_only_mode() -> None:
    """Queueing has no immediate transport and is blocked only for seeded draws."""
    resolved = resolve_mail_delivery(
        action=CliMailAction.QUEUE,
        via=None,
        settings=_settings(outlook_mode=OutlookMode.SEND),
    )

    assert resolved.action == CliMailAction.QUEUE
    assert resolved.via is None
    assert resolved.outlook_mode == OutlookMode.NONE
    assert resolved.is_queue is True
    assert resolved.smtp_send is False


def test_init_draw_none_is_explicitly_delivery_free_even_with_seed() -> None:
    """Init-draw may opt out of all mail while retaining a seeded test draw."""
    resolved = resolve_init_draw_delivery(
        action=CliInitDrawAction.NONE,
        via=None,
        settings=_settings(outlook_mode=OutlookMode.SEND, deterministic_seed=42),
    )

    assert resolved.action == CliInitDrawAction.NONE
    assert resolved.via is None
    assert resolved.outlook_mode == OutlookMode.NONE
    assert resolved.is_none is True
    assert resolved.is_queue is False
    assert resolved.smtp_send is False


@pytest.mark.parametrize("via", list(CliMailTransport))
def test_resolve_mail_delivery_rejects_via_without_action(via: CliMailTransport) -> None:
    """A transport alone is ambiguous and fails before any provider is used."""
    with pytest.raises(CliUsageError, match=r"."):
        resolve_mail_delivery(action=None, via=via, settings=_settings())


@pytest.mark.parametrize(
    ("action", "via"),
    [
        (CliMailAction.DRAFT, CliMailTransport.SMTP),
        (CliMailAction.SEND, None),
        (CliMailAction.SEND, CliMailTransport.LOCAL),
        (CliMailAction.QUEUE, CliMailTransport.LOCAL),
        (CliMailAction.QUEUE, CliMailTransport.OUTLOOK),
        (CliMailAction.QUEUE, CliMailTransport.SMTP),
    ],
)
def test_resolve_mail_delivery_rejects_invalid_explicit_combinations(
    action: CliMailAction,
    via: CliMailTransport | None,
) -> None:
    """Impossible mail action and transport pairs fail with a CLI usage error."""
    with pytest.raises(CliUsageError, match=r"."):
        resolve_mail_delivery(action=action, via=via, settings=_settings())


@pytest.mark.parametrize("via", list(CliMailTransport))
def test_resolve_init_draw_delivery_rejects_transport_for_none(
    via: CliMailTransport,
) -> None:
    """No-mail init-draw explicitly rejects every immediate transport."""
    with pytest.raises(CliUsageError, match=r"."):
        resolve_init_draw_delivery(
            action=CliInitDrawAction.NONE,
            via=via,
            settings=_settings(),
        )


def test_cli_usage_error_is_a_value_error() -> None:
    """Command wiring can continue catching all typed usage failures as ValueError."""
    assert issubclass(CliUsageError, ValueError)


@pytest.mark.asyncio
async def test_deliver_campaign_batch_empty_writes_and_returns_zero_counts(
    tmp_path: Path,
) -> None:
    """An empty campaign is a successful no-op with no run directory."""
    database = InMemoryDatabasePlugin()
    batch = _campaign_batch(count=0)
    delivery = resolve_mail_delivery(
        action=CliMailAction.DRAFT,
        via=CliMailTransport.LOCAL,
        settings=_settings(),
    )

    counts = await deliver_campaign_batch(
        batch,
        draw_id="draw-empty",
        repository=database.manifests,
        output_dir=tmp_path / "drafts",
        settings=_settings(),
        delivery=delivery,
        email_plugin=InMemoryEmailPlugin(),
    )

    assert counts == DirectDeliveryCounts(0, 0, 0)
    assert await asyncio.to_thread(_eml_files, tmp_path) == []


@pytest.mark.asyncio
async def test_deliver_campaign_batch_local_draft_only_writes_audit_files(
    tmp_path: Path,
) -> None:
    """Local draft delivery writes a draw-scoped run without sending or recording."""
    database = InMemoryDatabasePlugin()
    manifest = sample_manifest("draw-local", count=2)
    await database.manifests.initialize_manifest(manifest)
    email = InMemoryEmailPlugin()
    delivery = resolve_mail_delivery(
        action=CliMailAction.DRAFT,
        via=CliMailTransport.LOCAL,
        settings=_settings(deterministic_seed=42),
    )

    counts = await deliver_campaign_batch(
        _campaign_batch(count=1),
        draw_id=manifest.draw_id,
        repository=database.manifests,
        output_dir=tmp_path / "drafts",
        settings=_settings(deterministic_seed=42),
        delivery=delivery,
        email_plugin=email,
    )

    files = await asyncio.to_thread(_eml_files, tmp_path / "drafts")
    assert counts == DirectDeliveryCounts(1, 0, 0)
    assert len(files) == 1
    assert files[0].parent.parent == tmp_path / "drafts" / manifest.draw_id
    assert files[0].parent != tmp_path / "drafts"
    assert email.sent_batches == []
    stored = await database.manifests.fetch_manifest()
    assert stored is not None
    assert stored.deliveries == {}


@pytest.mark.asyncio
async def test_deliver_campaign_batch_smtp_writes_audit_and_records_delivery(
    tmp_path: Path,
) -> None:
    """Successful SMTP delivery writes audit files and records every giver as sent."""
    database = InMemoryDatabasePlugin()
    manifest = sample_manifest("draw-smtp", count=2)
    await database.manifests.initialize_manifest(manifest)
    email = InMemoryEmailPlugin()
    delivery = resolve_mail_delivery(
        action=CliMailAction.SEND,
        via=CliMailTransport.SMTP,
        settings=_settings(),
    )

    counts = await deliver_campaign_batch(
        _campaign_batch(count=2),
        draw_id=manifest.draw_id,
        repository=database.manifests,
        output_dir=tmp_path / "drafts",
        settings=_settings(),
        delivery=delivery,
        email_plugin=email,
    )

    assert counts == DirectDeliveryCounts(2, 0, 2)
    assert len(await asyncio.to_thread(_eml_files, tmp_path / "drafts")) == 2
    assert len(email.sent_batches) == 1
    assert len(email.sent_batches[0]) == 2
    stored = await database.manifests.fetch_manifest()
    assert stored is not None
    recorded = stored.deliveries[EmailCampaignKind.INVITES]
    assert recorded.sent == ("p_001", "p_002")
    assert recorded.failed == ()


@pytest.mark.asyncio
async def test_deliver_campaign_batch_smtp_records_partial_outcomes_before_reraising(
    tmp_path: Path,
) -> None:
    """A partial provider result persists exact sent and failed IDs before propagating."""
    database = InMemoryDatabasePlugin()
    manifest = sample_manifest("draw-partial", count=2)
    await database.manifests.initialize_manifest(manifest)
    email = InMemoryEmailPlugin(failed_indexes=[1])
    delivery = resolve_mail_delivery(
        action=CliMailAction.SEND,
        via=CliMailTransport.SMTP,
        settings=_settings(),
    )

    with pytest.raises(PartialDeliveryError):
        await deliver_campaign_batch(
            _campaign_batch(count=2),
            draw_id=manifest.draw_id,
            repository=database.manifests,
            output_dir=tmp_path / "drafts",
            settings=_settings(),
            delivery=delivery,
            email_plugin=email,
        )

    assert len(await asyncio.to_thread(_eml_files, tmp_path / "drafts")) == 2
    assert len(email.sent_batches) == 1
    stored = await database.manifests.fetch_manifest()
    assert stored is not None
    recorded = stored.deliveries[EmailCampaignKind.INVITES]
    assert recorded.sent == ("p_001",)
    assert recorded.failed == ("p_002",)


@pytest.mark.asyncio
async def test_managed_database_connects_and_disconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed configured storage owns connection and cleanup."""
    database = InMemoryDatabasePlugin()
    settings = _settings()

    def build_test_database(received: AppSettings) -> InMemoryDatabasePlugin:
        assert received is settings
        return database

    monkeypatch.setattr("backend.cli.context.build_database", build_test_database)

    async with managed_database(settings) as yielded:
        assert yielded is database
        assert database.driver.open_calls == 1
        assert database.driver.close_calls == 0
    assert database.driver.close_calls == 1


@pytest.mark.asyncio
async def test_managed_repository_yields_injected_repository_without_connecting() -> None:
    """An injected repository is reused without taking ownership of storage."""
    database = InMemoryDatabasePlugin()
    repository = database.manifests

    async with managed_repository(_settings(), repository) as yielded:
        assert yielded is repository
        assert database.driver.open_calls == 0
        assert database.driver.close_calls == 0


@pytest.mark.asyncio
async def test_require_manifest_fails_without_draw_and_returns_initialized_manifest() -> None:
    """Commands receive only an initialized active draw."""
    database = InMemoryDatabasePlugin()

    with pytest.raises(RuntimeError, match=r"active|DrawManifest"):
        await require_manifest(database.manifests)

    manifest = sample_manifest("draw-required", count=2)
    await database.manifests.initialize_manifest(manifest)

    assert await require_manifest(database.manifests) == manifest


def test_consumer_readiness_hint_reports_inactive_queue_consumer() -> None:
    """Queued delivery explains how to make progress when no consumer is active."""
    hint = consumer_readiness_hint(_settings())

    assert isinstance(hint, str)
    assert hint.strip()


def test_consumer_readiness_hint_is_clear_for_fresh_local_worker() -> None:
    """A fresh local worker heartbeat means no readiness warning is needed."""
    settings = _settings()
    environment = EnvironmentSettings.from_app_settings(settings).model_copy(
        update={
            "email_worker_plugin": EmailWorkerPlugin.SMTP,
            "email_worker_checked_at": datetime.now(UTC),
            "email_worker_poll_seconds": 20,
        }
    )
    settings.apply_environment_settings(environment)

    assert consumer_readiness_hint(settings) is None
