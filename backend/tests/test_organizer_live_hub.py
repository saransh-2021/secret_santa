"""Unit and contract tests for non-sliding admin sessions, tab digests, and live DB push."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from pymongo.errors import OperationFailure
from sqlalchemy.ext.asyncio import create_async_engine

from backend.constants import (
    DRAWS_TABLE,
    MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION,
    PARTICIPANTS_TABLE,
    POSTGRES_CHANGE_CHANNEL_PREFIX,
    RECOVERY_QUEUE_TABLE,
    RELATIONAL_REGISTRATIONS_TABLE,
    AppEnv,
    DatabaseChangeDomain,
    EmailCampaignKind,
    EmailReviewAction,
    EmailWorkerPlugin,
    OrganizerRole,
    OrganizerTabKey,
    RecoveryKind,
)
from backend.database import (
    ManifestOverwriteError,
    ManifestStorageError,
    QueueUnavailableError,
    RelationalDatabase,
)
from backend.database.plugins.mongodb.models import DOCUMENT_MODELS
from backend.database.plugins.mongodb.repository import MongoDriver
from backend.database.plugins.postgres import operations as pg_operations
from backend.database.plugins.postgres.repository import PostgresDriver
from backend.database.repository import RelationalManifestRepository
from backend.security import crypto
from backend.security.mfa import AdminSessionManager
from backend.services.email_worker import resolve_email_review
from backend.services.matcher import generate_verified_draw
from backend.services.organizer_live import (
    OrganizerLiveHub,
    OrganizerLiveUnavailableSignal,
    OrganizerLiveUpdate,
    OrganizerStreamLimitError,
    SessionEndedSignal,
    next_organizer_state_transition_seconds,
)
from backend.services.organizer_users import create_organizer_user, set_organizer_user_enabled
from backend.services.pairing_swaps import confirm_swap, plan_reroll
from backend.settings import AppSettings
from backend.tests.fakes import (
    FakeAsyncMongoDatabase,
    InMemoryDatabasePlugin,
    InMemoryDriver,
    InMemoryRecoveryQueue,
    sample_manifest,
)
from backend.tests.test_matcher_and_proof import _make_participants

FAST_ITERATIONS = 1_000
TEST_REGISTRATION = {
    "name": "johndoe",
    "email": "johndoe@example.invalid",
    "address": "opaque address fixture",
    "phone": "+10000000000",
}


def _live_settings() -> AppSettings:
    """Build deterministic test settings for organizer digest and session checks."""
    return AppSettings(
        app_env=AppEnv.TEST,
        admin_pin=SecretStr("AdminPin#2026"),
        admin_mfa_secret=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr("m" * 48),
        receipt_min_dispatched_percent=50,
    )


def test_active_session_touch_false_validates_without_extending_idle_deadline() -> None:
    """Non-sliding session reads preserve idle expiry while foreground reads extend it."""
    now = 1_000.0
    manager = AdminSessionManager(
        secret_key="k" * 48,
        max_age_seconds=3_600,
        idle_seconds=900,
        clock=lambda: now,
    )
    token = manager.create_session_token()
    initial = manager.active_session(token, touch=False)
    assert initial is not None
    assert initial.idle_until == pytest.approx(1_900.0)

    now = 1_400.0
    peeked = manager.active_session(token, touch=False)
    assert peeked is initial
    assert peeked.idle_until == pytest.approx(1_900.0)
    assert manager.remaining_seconds(peeked) == 500
    assert manager.verify_session_token(token, touch=False) is True
    assert peeked.idle_until == pytest.approx(1_900.0)

    touched = manager.active_session(token, touch=True)
    assert touched is initial
    assert touched.idle_until == pytest.approx(2_300.0)

    now = 2_300.0
    assert manager.active_session(token, touch=False) is None
    now = 2_000.0
    assert manager.active_session(token, touch=True) is None


async def test_read_organizer_digest_uses_zero_decryption_across_plugins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Digest calculation reads plaintext metadata only and never runs PBKDF2 decryption."""
    settings = _live_settings()
    sqlite_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    pg_driver = PostgresDriver(
        sqlite_engine,
        environment=AppEnv.TEST,
        master_encryption_key=settings.master_encryption_key.get_secret_value(),
        cooldown_seconds=settings.recovery_email_cooldown_seconds,
        pbkdf2_iterations=FAST_ITERATIONS,
    )
    pg_db = RelationalDatabase(pg_driver, RelationalManifestRepository(pg_driver.committed_store))
    await pg_db.connect()

    fake_mongo_db: Any = FakeAsyncMongoDatabase()
    for model in DOCUMENT_MODELS:
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(lambda cls, db=fake_mongo_db: db[cls.Settings.name]),
        )
    mongo_driver = MongoDriver(
        fake_mongo_db,
        client=None,
        environment=AppEnv.TEST,
        master_encryption_key=settings.master_encryption_key.get_secret_value(),
        cooldown_seconds=settings.recovery_email_cooldown_seconds,
        pbkdf2_iterations=FAST_ITERATIONS,
    )
    mongo_db = RelationalDatabase(
        mongo_driver, RelationalManifestRepository(mongo_driver.committed_store)
    )

    try:
        for db in (InMemoryDatabasePlugin(), pg_db, mongo_db):
            await db.manifests.add_registration(**TEST_REGISTRATION)
            await db.manifests.initialize_manifest(sample_manifest("draw-zero-decrypt", count=4))

        def _forbidden(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("Digest read must never invoke PBKDF2 decryption.")

        monkeypatch.setattr(crypto, "decrypt_registration_contact", _forbidden)
        monkeypatch.setattr(crypto, "decrypt_recipient_payload", _forbidden)
        monkeypatch.setattr(crypto, "decrypt_participant_pin", _forbidden)
        monkeypatch.setattr(
            "backend.database.plugins.postgres.repository.decrypt_registration_contact",
            _forbidden,
        )
        monkeypatch.setattr(
            "backend.database.plugins.mongodb.repository.decrypt_registration_contact",
            _forbidden,
        )

        for db in (pg_db, mongo_db):
            hub = OrganizerLiveHub(database=db, settings=settings)
            digests = await hub.read_organizer_digest()
            assert set(digests) == set(OrganizerTabKey)
            assert all(len(value) == 16 for value in digests.values())
    finally:
        await pg_db.disconnect()
        await mongo_db.disconnect()


async def test_users_domain_changes_only_users_digest_without_pairing_or_pin_decryption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Organizer-user writes change only users and never enter pairing or PIN decrypt paths."""
    settings = _live_settings()
    database = InMemoryDatabasePlugin()
    hub = OrganizerLiveHub(database=database, settings=settings)
    events: list[DatabaseChangeDomain] = []

    def _forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Users live updates must not invoke pairing or PIN decryption.")

    monkeypatch.setattr(crypto, "decrypt_recipient_payload", _forbidden)
    monkeypatch.setattr(crypto, "decrypt_participant_pin", _forbidden)

    before = await hub.read_organizer_digest()
    assert set(before) == set(OrganizerTabKey)

    async with database.subscribe_changes(events.append):
        bundle = await create_organizer_user(
            settings,
            database,
            username="org_live_user",
            role=OrganizerRole.ADMIN,
            pin="LiveUserPin#2026",
            pbkdf2_iterations=FAST_ITERATIONS,
        )
        after_create = await hub.read_organizer_digest()
        assert events == [DatabaseChangeDomain.USERS]

        await set_organizer_user_enabled(
            settings,
            database,
            user_id=bundle.user.user_id,
            enabled=False,
            expected_updated_at=bundle.user.updated_at,
        )
        after_update = await hub.read_organizer_digest()

    assert events == [DatabaseChangeDomain.USERS, DatabaseChangeDomain.USERS]
    assert {key for key in OrganizerTabKey if before[key] != after_create[key]} == {
        OrganizerTabKey.USERS
    }
    assert {key for key in OrganizerTabKey if after_create[key] != after_update[key]} == {
        OrganizerTabKey.USERS
    }


async def test_tab_digests_isolate_registrations_reveals_receipt_gate_worker_and_swaps() -> None:
    """Each domain mutation changes only the tabs whose rendered content actually changed."""
    settings = _live_settings()
    database = InMemoryDatabasePlugin()
    hub = OrganizerLiveHub(database=database, settings=settings)

    def _changed(
        before: dict[OrganizerTabKey, str], after: dict[OrganizerTabKey, str]
    ) -> set[OrganizerTabKey]:
        return {key for key in OrganizerTabKey if before[key] != after[key]}

    # 1. Registration changes overview and setup only.
    d0 = await hub.read_organizer_digest()
    await database.manifests.add_registration(**TEST_REGISTRATION)
    d1 = await hub.read_organizer_digest()
    assert _changed(d0, d1) == {OrganizerTabKey.OVERVIEW, OrganizerTabKey.SETUP}

    # Initialize a real 4-person verified draw so swaps and check-ins can be exercised.
    bundle = generate_verified_draw(
        _make_participants(4), settings, pbkdf2_iterations=FAST_ITERATIONS
    )
    await database.manifests.initialize_manifest(bundle.manifest, force_reinitialize=True)
    current_environment = await database.environment_settings.read_environment_settings()
    assert current_environment is not None
    await database.environment_settings.write_environment_settings(
        current_environment.model_copy(
            update={"active_draw_id": bundle.manifest.draw_id, "registration_open": False}
        ),
        expected_updated_at=current_environment.updated_at,
    )
    base = await hub.read_organizer_digest()

    # 2. Swapping pairings changes overview, activity, actions, pairings, and pairing-editor,
    # while keeping setup unchanged.
    current_manifest = await database.manifests.fetch_manifest()
    assert current_manifest is not None
    plan = await plan_reroll(
        current_manifest,
        current_manifest.entries[0].giver_id,
        settings,
        pbkdf2_iterations=FAST_ITERATIONS,
    )
    await confirm_swap(
        database.manifests,
        current_manifest,
        plan,
        plan.confirmation,
        settings,
        pbkdf2_iterations=FAST_ITERATIONS,
    )
    after_swap = await hub.read_organizer_digest()
    assert _changed(base, after_swap) == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.ACTIVITY,
        OrganizerTabKey.ACTIONS,
        OrganizerTabKey.PAIRINGS,
        OrganizerTabKey.PAIRING_EDITOR,
    }

    # 3. Unwrapping a match changes overview, activity, actions, and pairing-editor;
    # setup and pairings stay unchanged.
    first_giver = current_manifest.entries[0].giver_id
    await database.manifests.record_reveal(first_giver, "2026-12-12T10:00:00+00:00")
    after_reveal = await hub.read_organizer_digest()
    assert _changed(after_swap, after_reveal) == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.ACTIVITY,
        OrganizerTabKey.ACTIONS,
        OrganizerTabKey.PAIRING_EDITOR,
    }

    # 4. Receipt gate threshold = ceil(4 * 50 / 100) = 2.
    # Dispatch #1 (on already-revealed p_001 -> swap_eligible already False) advances gate 0->1:
    # changes overview, activity, and email.
    await database.manifests.record_dispatch_status(
        first_giver,
        dispatched=True,
        updated_at_iso="2026-12-13T10:00:00+00:00",
    )
    after_dispatch_1 = await hub.read_organizer_digest()
    assert _changed(after_reveal, after_dispatch_1) == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.ACTIVITY,
        OrganizerTabKey.EMAIL,
    }

    # Dispatch #2 unlocks receipt gate (1->2 >= 2) and flips p_002 swap_eligible True->False.
    second_giver = current_manifest.entries[1].giver_id
    await database.manifests.record_dispatch_status(
        second_giver,
        dispatched=True,
        updated_at_iso="2026-12-13T10:05:00+00:00",
    )
    after_dispatch_2 = await hub.read_organizer_digest()
    assert _changed(after_dispatch_1, after_dispatch_2) == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.ACTIVITY,
        OrganizerTabKey.EMAIL,
        OrganizerTabKey.PAIRING_EDITOR,
    }

    # Once receipt gate is unlocked, a gift receipt check-in changes ONLY overview and activity
    # (no false dot on actions, setup, pairings, or pairing-editor).
    await database.manifests.record_receipt_status(
        first_giver,
        received=True,
        updated_at_iso="2026-12-14T10:00:00+00:00",
    )
    after_receipt = await hub.read_organizer_digest()
    assert _changed(after_dispatch_2, after_receipt) == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.ACTIVITY,
    }

    third_giver = current_manifest.entries[2].giver_id
    await database.manifests.record_reveal(third_giver, "2026-12-14T10:05:00+00:00")
    after_post_gate_reveal = await hub.read_organizer_digest()
    await database.manifests.record_dispatch_status(
        third_giver,
        dispatched=True,
        updated_at_iso="2026-12-14T10:10:00+00:00",
    )
    after_dispatch_after_gate = await hub.read_organizer_digest()
    assert _changed(after_post_gate_reveal, after_dispatch_after_gate) == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.ACTIVITY,
    }

    # 5. Routine worker check_in while worker_stale stays False changes zero tab digests.
    await database.environment_settings.check_in(EmailWorkerPlugin.SMTP)
    manifest_now = await database.manifests.fetch_manifest()
    assert manifest_now is not None
    await database.recovery_queue.check_in(manifest_now)
    before_heartbeat = await hub.read_organizer_digest()

    stored_env = await database.environment_settings.read_environment_settings()
    assert stored_env is not None
    await database.environment_settings.write_environment_settings(
        stored_env.model_copy(
            update={
                "email_worker_checked_at": datetime.now(UTC) - timedelta(seconds=10),
                "updated_at": datetime.now(UTC),
            }
        ),
        expected_updated_at=stored_env.updated_at,
    )
    after_heartbeat = await hub.read_organizer_digest()
    assert _changed(before_heartbeat, after_heartbeat) == set()

    # A queued stale campaign changes only the overview and email tabs.
    await database.recovery_queue.enqueue_campaign(
        manifest_now,
        giver_ids=[second_giver],
        kind=EmailCampaignKind.INVITES,
    )
    queued_digest = await hub.read_organizer_digest()
    assert _changed(after_heartbeat, queued_digest) == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.EMAIL,
    }

    stored_env = await database.environment_settings.read_environment_settings()
    assert stored_env is not None
    assert isinstance(database.driver.queue, InMemoryRecoveryQueue)
    database.driver.queue.checked.clear()
    await database.environment_settings.write_environment_settings(
        stored_env.model_copy(
            update={
                "email_worker_checked_at": datetime.now(UTC) - timedelta(hours=2),
                "updated_at": datetime.now(UTC) + timedelta(seconds=1),
            }
        ),
        expected_updated_at=stored_env.updated_at,
    )
    stale_digest = await hub.read_organizer_digest()
    assert _changed(queued_digest, stale_digest) == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.EMAIL,
    }


@pytest.mark.parametrize("review_action", [EmailReviewAction.MARK_SENT, EmailReviewAction.RETRY])
async def test_tab_digests_isolate_uncertain_email_review(
    monkeypatch: pytest.MonkeyPatch,
    review_action: EmailReviewAction,
) -> None:
    """Expired claims and organizer review decisions notify only the mail workspace."""
    now = 100
    monkeypatch.setattr("backend.tests.fakes.time.time", lambda: now)
    settings = _live_settings()
    database = InMemoryDatabasePlugin()
    manifest = sample_manifest("draw-email-review-digest", count=2)
    await database.manifests.initialize_manifest(manifest)
    await database.recovery_queue.enqueue_campaign(
        manifest,
        giver_ids=("p_001",),
        kind=EmailCampaignKind.INVITES,
    )
    job = (await database.recovery_queue.ready_jobs(manifest, retry_failed=False))[0]
    claim = await database.recovery_queue.claim(job, retry_failed=False)
    assert claim is not None
    hub = OrganizerLiveHub(database=database, settings=settings)
    before_expiry = await hub.read_organizer_digest()
    now += 301
    expired = await hub.read_organizer_digest()
    changed = {key for key in OrganizerTabKey if before_expiry[key] != expired[key]}
    assert changed == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.EMAIL,
    }
    reviews = await database.recovery_queue.review_jobs(manifest)
    assert len(reviews) == 1
    before_review = expired
    resolved = await resolve_email_review(
        settings,
        database.manifests,
        database.recovery_queue,
        manifest,
        reviews[0],
        review_action,
    )
    assert resolved is True
    after_review = await hub.read_organizer_digest()
    assert {key for key in OrganizerTabKey if before_review[key] != after_review[key]} == {
        OrganizerTabKey.OVERVIEW,
        OrganizerTabKey.EMAIL,
    }


async def test_in_process_and_shared_driver_hooks_fire_only_on_successful_commits() -> None:
    """Committed mutations notify listeners immediately while failed mutations stay silent."""
    driver = InMemoryDriver()
    web_db = InMemoryDatabasePlugin(driver=driver)
    worker_db = InMemoryDatabasePlugin(driver=driver)
    events: list[DatabaseChangeDomain] = []

    async with web_db.subscribe_changes(events.append):
        manifest = sample_manifest("draw-commit-hooks", count=3)
        await web_db.manifests.initialize_manifest(manifest)
        events.clear()

        # Failed overwrite raises and must NOT emit any change notification.
        with pytest.raises(ManifestOverwriteError):
            await web_db.manifests.initialize_manifest(sample_manifest("draw-conflict", count=3))
        assert events == []

        # Failed queue finish raises and must NOT emit any change notification.
        with pytest.raises(QueueUnavailableError):
            await worker_db.recovery_queue.finish("missing-claim", sent=True)
        assert events == []

        # Successful queue write from second plugin sharing the driver fires immediately.
        queued = await worker_db.recovery_queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
        assert queued is True
        assert events == [DatabaseChangeDomain.QUEUE]


async def test_postgres_notify_and_dedicated_listen_cleanup() -> None:
    """Postgres write helpers emit pg_notify on postgresql dialect and clean up LISTEN."""
    executed_sql: list[str] = []

    class _FakeDialect:
        name = "postgresql"

    class _FakeConn:
        dialect = _FakeDialect()

        async def execute(self, statement: object) -> None:
            executed_sql.append(str(statement))

    await pg_operations.notify_change(
        _FakeConn(),  # type: ignore[arg-type]
        f"{POSTGRES_CHANGE_CHANNEL_PREFIX}test",
        DatabaseChangeDomain.MANIFEST.value,
    )
    assert len(executed_sql) == 1
    assert "pg_notify" in executed_sql[0]

    # Dedicated asyncpg LISTEN lifecycle: opens on subscribe, forwards payloads, closes in finally.
    added: list[tuple[str, Any]] = []
    removed: list[tuple[str, Any]] = []
    closed: list[bool] = []

    class _FakeAsyncpgConnection:
        async def add_listener(self, channel: str, callback: Any) -> None:
            added.append((channel, callback))

        async def remove_listener(self, channel: str, callback: Any) -> None:
            removed.append((channel, callback))

        def add_termination_listener(self, callback: Any) -> None:
            pass

        def remove_termination_listener(self, callback: Any) -> None:
            pass

        async def close(self, **_kwargs: object) -> None:
            closed.append(True)

    sqlite_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    fake_conn = _FakeAsyncpgConnection()

    async def _connect_listener() -> Any:
        return fake_conn

    driver = PostgresDriver(
        sqlite_engine,
        environment=AppEnv.TEST,
        master_encryption_key="m" * 48,
        cooldown_seconds=300,
        pbkdf2_iterations=FAST_ITERATIONS,
        listener_connector=_connect_listener,
    )
    received: list[DatabaseChangeDomain] = []
    try:
        async with driver.subscribe_changes(received.append):
            assert len(added) == 1
            channel_name, listener_cb = added[0]
            assert channel_name == f"{POSTGRES_CHANGE_CHANNEL_PREFIX}test"
            listener_cb(fake_conn, 1234, channel_name, DatabaseChangeDomain.QUEUE.value)
            assert received == [DatabaseChangeDomain.QUEUE]
        assert len(removed) == 1
        assert closed == [True]
    finally:
        await driver.close()


async def test_mongodb_change_stream_forwards_events_and_degrades_on_standalone() -> None:
    """MongoDriver watches collections, closes cursor in finally, and tolerates code 40573."""
    closed_cursors: list[bool] = []

    class _FakeChangeStream:
        def __init__(self, events: list[dict[str, Any]]) -> None:
            self._events = list(events)

        async def __aenter__(self) -> _FakeChangeStream:
            return self

        async def __aexit__(self, *_args: object) -> None:
            await self.close()

        async def close(self) -> None:
            closed_cursors.append(True)

        def __aiter__(self) -> _FakeChangeStream:
            return self

        async def __anext__(self) -> dict[str, Any]:
            if self._events:
                return self._events.pop(0)
            await asyncio.sleep(3600)
            raise StopAsyncIteration

    class _WatchableMongoDb(FakeAsyncMongoDatabase):
        def __init__(self, *, standalone: bool = False) -> None:
            super().__init__()
            self.standalone = standalone
            self.watch_calls = 0

        async def watch(self, *_args: object, **_kwargs: object) -> _FakeChangeStream:
            self.watch_calls += 1
            if self.standalone:
                raise OperationFailure(
                    "The $changeStream stage is only supported on replica sets",
                    code=40573,
                )
            return _FakeChangeStream(
                [
                    {"ns": {"coll": PARTICIPANTS_TABLE}},
                    {"ns": {"coll": RELATIONAL_REGISTRATIONS_TABLE}},
                    {"ns": {"coll": RECOVERY_QUEUE_TABLE}},
                    {"ns": {"coll": DRAWS_TABLE}},
                ]
            )

    replica_db: Any = _WatchableMongoDb(standalone=False)
    driver = MongoDriver(
        replica_db,
        client=None,
        environment=AppEnv.TEST,
        master_encryption_key="m" * 48,
        cooldown_seconds=300,
        pbkdf2_iterations=FAST_ITERATIONS,
    )
    seen: list[DatabaseChangeDomain] = []
    ready = asyncio.Event()

    def _record(domain: DatabaseChangeDomain) -> None:
        seen.append(domain)
        if len(seen) >= 4:
            ready.set()

    async with driver.subscribe_changes(_record):
        await asyncio.wait_for(ready.wait(), timeout=2.0)

    assert seen == [
        DatabaseChangeDomain.MANIFEST,
        DatabaseChangeDomain.REGISTRATIONS,
        DatabaseChangeDomain.QUEUE,
        DatabaseChangeDomain.MANIFEST,
    ]
    assert closed_cursors == [True]

    # Standalone MongoDB (code 40573) degrades cleanly without raising.
    standalone_db: Any = _WatchableMongoDb(standalone=True)
    standalone_driver = MongoDriver(
        standalone_db,
        client=None,
        environment=AppEnv.TEST,
        master_encryption_key="m" * 48,
        cooldown_seconds=300,
        pbkdf2_iterations=FAST_ITERATIONS,
    )
    async with standalone_driver.subscribe_changes(lambda _d: None):
        await asyncio.sleep(0.02)
    assert standalone_db.watch_calls == 1


async def test_live_hub_lifecycle_burst_coalescing_fanout_and_session_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hub opens 1 DB subscription on 0->1, coalesces bursts, fans out, and closes on 1->0."""
    settings = _live_settings()
    driver_subscriptions = 0
    active_driver_subscriptions = 0

    class _CountingDriver(InMemoryDriver):
        @asynccontextmanager
        async def subscribe_changes(self, callback: Any) -> AsyncIterator[None]:
            nonlocal driver_subscriptions, active_driver_subscriptions
            driver_subscriptions += 1
            active_driver_subscriptions += 1
            try:
                async with super().subscribe_changes(callback):
                    yield
            finally:
                active_driver_subscriptions -= 1

    driver = _CountingDriver()
    database = InMemoryDatabasePlugin(driver=driver)
    await database.manifests.initialize_manifest(sample_manifest("draw-hub-001", count=5))
    hub = OrganizerLiveHub(database=database, settings=settings)

    assert active_driver_subscriptions == 0

    digest_reads = 0
    original_read = hub.read_organizer_digest

    async def _counted_read() -> dict[OrganizerTabKey, str]:
        nonlocal digest_reads
        digest_reads += 1
        return await original_read()

    monkeypatch.setattr(hub, "read_organizer_digest", _counted_read)

    async with (
        hub.subscribe("session-device-phone") as phone_sub,
        hub.subscribe("session-device-desktop") as desktop_sub,
    ):
        assert active_driver_subscriptions == 1
        assert driver_subscriptions == 1
        assert set(phone_sub.initial.revisions) == {key.value for key in OrganizerTabKey}
        assert phone_sub.initial.revisions == desktop_sub.initial.revisions

        reads_before_burst = digest_reads
        # Fire a synchronous burst of 3 reveals in the same event-loop turn.
        await asyncio.gather(
            database.manifests.record_reveal("p_001", "2026-12-12T10:00:00+00:00"),
            database.manifests.record_reveal("p_002", "2026-12-12T10:00:01+00:00"),
            database.manifests.record_reveal("p_003", "2026-12-12T10:00:02+00:00"),
        )
        phone_update = await asyncio.wait_for(phone_sub.queue.get(), timeout=2.0)
        desktop_update = await asyncio.wait_for(desktop_sub.queue.get(), timeout=2.0)

        assert isinstance(phone_update, OrganizerLiveUpdate)
        assert isinstance(desktop_update, OrganizerLiveUpdate)
        assert set(phone_update.revisions) == {
            OrganizerTabKey.OVERVIEW.value,
            OrganizerTabKey.ACTIVITY.value,
            OrganizerTabKey.ACTIONS.value,
            OrganizerTabKey.PAIRING_EDITOR.value,
        }
        assert phone_update.revisions == desktop_update.revisions
        # Coalesced burst: far fewer digest reads than 3 x 2 subscribers.
        assert digest_reads - reads_before_burst <= 2

        # Enforce MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION on a single session token.
        extra_cm = [
            hub.subscribe("session-device-phone")
            for _ in range(MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION - 1)
        ]
        for cm in extra_cm:
            await cm.__aenter__()
        try:
            with pytest.raises(OrganizerStreamLimitError):
                async with hub.subscribe("session-device-phone"):
                    pass
        finally:
            for cm in reversed(extra_cm):
                await cm.__aexit__(None, None, None)

        # Ending a session notifies only that session's subscribers.
        hub.end_session_streams("session-device-phone")
        ended = await asyncio.wait_for(phone_sub.queue.get(), timeout=1.0)
        assert isinstance(ended, SessionEndedSignal)
        assert desktop_sub.queue.empty()

    assert active_driver_subscriptions == 0
    await hub.shutdown()


async def test_first_subscriber_resnapshots_after_listener_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit between the initial read and listener start still reaches the first client."""
    database = InMemoryDatabasePlugin()
    hub = OrganizerLiveHub(database=database, settings=_live_settings())
    original_read = hub.read_organizer_digest
    reads = 0

    async def _mutate_between_snapshot_and_listener() -> dict[OrganizerTabKey, str]:
        nonlocal reads
        reads += 1
        snapshot = await original_read()
        if reads == 1:
            await database.manifests.add_registration(**TEST_REGISTRATION)
        return snapshot

    monkeypatch.setattr(hub, "read_organizer_digest", _mutate_between_snapshot_and_listener)

    async with hub.subscribe("first-subscriber") as subscription:
        update = await asyncio.wait_for(subscription.queue.get(), timeout=2.0)
        assert isinstance(update, OrganizerLiveUpdate)
        assert set(update.revisions) == {
            OrganizerTabKey.OVERVIEW.value,
            OrganizerTabKey.SETUP.value,
        }


async def test_listener_readiness_catches_up_every_waiting_subscriber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All subscriptions blocked on listener startup receive the same missed-write update."""
    listener_ready = asyncio.Event()
    initial_reads_complete = asyncio.Event()

    class _GatedDriver(InMemoryDriver):
        @asynccontextmanager
        async def subscribe_changes(self, callback: Any) -> AsyncIterator[None]:
            await listener_ready.wait()
            async with super().subscribe_changes(callback):
                yield

    database = InMemoryDatabasePlugin(driver=_GatedDriver())
    hub = OrganizerLiveHub(database=database, settings=_live_settings())
    original_read = hub.read_organizer_digest
    initial_reads = 0

    async def _stale_initial_reads() -> dict[OrganizerTabKey, str]:
        nonlocal initial_reads
        snapshot = await original_read()
        if initial_reads < 2:
            initial_reads += 1
            if initial_reads == 2:
                initial_reads_complete.set()
        return snapshot

    monkeypatch.setattr(hub, "read_organizer_digest", _stale_initial_reads)
    first_context = hub.subscribe("first-device")
    second_context = hub.subscribe("second-device")
    first_task = asyncio.create_task(first_context.__aenter__())
    second_task = asyncio.create_task(second_context.__aenter__())
    await asyncio.wait_for(initial_reads_complete.wait(), timeout=2.0)
    await database.manifests.add_registration(**TEST_REGISTRATION)
    listener_ready.set()
    try:
        first, second = await asyncio.gather(first_task, second_task)
        first_update = await asyncio.wait_for(first.queue.get(), timeout=2.0)
        second_update = await asyncio.wait_for(second.queue.get(), timeout=2.0)
        assert isinstance(first_update, OrganizerLiveUpdate)
        assert isinstance(second_update, OrganizerLiveUpdate)
        assert first_update.revisions == second_update.revisions
        assert set(first_update.revisions) == {
            OrganizerTabKey.OVERVIEW.value,
            OrganizerTabKey.SETUP.value,
        }
    finally:
        await first_context.__aexit__(None, None, None)
        await second_context.__aexit__(None, None, None)


async def test_one_shot_deadline_recomputes_time_derived_state_without_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A known worker deadline causes one exact digest read without recurring polling."""
    settings = _live_settings()
    database = InMemoryDatabasePlugin()
    manifest = sample_manifest("draw-deadline", count=2)
    await database.manifests.initialize_manifest(manifest)
    await database.recovery_queue.enqueue_campaign(
        manifest, giver_ids=["p_001"], kind=EmailCampaignKind.INVITES
    )
    await database.recovery_queue.check_in(manifest)
    fingerprint = await database.read_organizer_state_fingerprint()
    assert fingerprint.queue_summary is not None
    assert fingerprint.queue_summary.checked_at is not None
    checked_at = datetime.fromisoformat(fingerprint.queue_summary.checked_at)
    delay = next_organizer_state_transition_seconds(
        fingerprint,
        settings=settings,
        now=checked_at + timedelta(seconds=10),
    )
    assert delay == pytest.approx(170.0)

    hub = OrganizerLiveHub(database=database, settings=settings)
    original_read = hub.read_organizer_digest
    reads = 0
    deadline_read = asyncio.Event()

    async def _short_deadline_read() -> dict[OrganizerTabKey, str]:
        nonlocal reads
        reads += 1
        result = await original_read()
        if reads <= 2:
            hub._next_wakeup_at = asyncio.get_running_loop().time() + 0.02
        else:
            hub._next_wakeup_at = None
        if reads >= 3:
            deadline_read.set()
        return result

    monkeypatch.setattr(hub, "read_organizer_digest", _short_deadline_read)
    async with hub.subscribe("deadline-subscriber"):
        await asyncio.wait_for(deadline_read.wait(), timeout=1.0)

    assert reads >= 3


async def test_live_hub_reserves_session_stream_slots_before_digest_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At most MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION reads start for one session."""
    database = InMemoryDatabasePlugin()
    hub = OrganizerLiveHub(database=database, settings=_live_settings())
    original_read = hub.read_organizer_digest
    blocked_reads = 0
    reads_started = asyncio.Event()
    release_reads = asyncio.Event()

    async def _blocked_initial_read() -> dict[OrganizerTabKey, str]:
        nonlocal blocked_reads
        blocked_reads += 1
        if blocked_reads <= MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION:
            if blocked_reads == MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION:
                reads_started.set()
            await release_reads.wait()
        return await original_read()

    monkeypatch.setattr(hub, "read_organizer_digest", _blocked_initial_read)
    contexts = [hub.subscribe("same-session") for _ in range(MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION)]
    enter_tasks = [asyncio.create_task(context.__aenter__()) for context in contexts]
    await asyncio.wait_for(reads_started.wait(), timeout=2.0)

    with pytest.raises(OrganizerStreamLimitError):
        async with hub.subscribe("same-session"):
            pass
    assert blocked_reads == MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION

    release_reads.set()
    await asyncio.gather(*enter_tasks)
    for context in reversed(contexts):
        await context.__aexit__(None, None, None)


async def test_live_hub_signals_database_listener_termination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal driver listener failure closes subscribers with an unavailable signal."""
    database = InMemoryDatabasePlugin()

    @asynccontextmanager
    async def _failing_listener(_callback: Any) -> AsyncIterator[None]:
        raise OSError("listener unavailable")
        yield

    monkeypatch.setattr(database, "subscribe_changes", _failing_listener)
    hub = OrganizerLiveHub(database=database, settings=_live_settings())

    async with hub.subscribe("listener-failure") as subscription:
        item = await asyncio.wait_for(subscription.queue.get(), timeout=2.0)
        assert isinstance(item, OrganizerLiveUnavailableSignal)


async def test_expired_deadline_failure_waits_for_a_new_database_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A digest failure at a stale deadline does not turn into database retry polling."""
    database = InMemoryDatabasePlugin()
    hub = OrganizerLiveHub(database=database, settings=_live_settings())
    original_read = hub.read_organizer_digest
    reads = 0

    async def _fail_after_expired_deadline() -> dict[OrganizerTabKey, str]:
        nonlocal reads
        reads += 1
        if reads <= 2:
            result = await original_read()
            hub._next_wakeup_at = asyncio.get_running_loop().time() - 1.0
            return result
        raise ManifestStorageError("storage unavailable")

    monkeypatch.setattr(hub, "read_organizer_digest", _fail_after_expired_deadline)
    async with hub.subscribe("expired-deadline") as subscription:
        item = await asyncio.wait_for(subscription.queue.get(), timeout=1.0)
        assert isinstance(item, OrganizerLiveUnavailableSignal)
        await asyncio.sleep(0.05)
        assert reads == 3
        assert hub._next_wakeup_at is None


async def test_live_hub_closes_streams_visibly_on_post_connect_storage_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A digest outage becomes an explicit terminal stream signal instead of false liveness."""
    database = InMemoryDatabasePlugin()
    hub = OrganizerLiveHub(database=database, settings=_live_settings())

    async with hub.subscribe("storage-failure") as subscription:

        async def _fail_digest() -> dict[OrganizerTabKey, str]:
            raise ManifestStorageError("storage unavailable")

        monkeypatch.setattr(hub, "read_organizer_digest", _fail_digest)
        await database.manifests.add_registration(**TEST_REGISTRATION)
        item = await asyncio.wait_for(subscription.queue.get(), timeout=2.0)
        assert isinstance(item, OrganizerLiveUnavailableSignal)
        assert item.server_time


async def test_logout_signal_wins_over_later_digest_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A digest failure cannot overwrite an already queued logout termination."""
    database = InMemoryDatabasePlugin()
    hub = OrganizerLiveHub(database=database, settings=_live_settings())

    async with hub.subscribe("signed-out-session") as subscription:

        async def _fail_digest() -> dict[OrganizerTabKey, str]:
            raise ManifestStorageError("storage unavailable")

        monkeypatch.setattr(hub, "read_organizer_digest", _fail_digest)
        hub.end_session_streams("signed-out-session")
        await database.manifests.add_registration(**TEST_REGISTRATION)
        item = await asyncio.wait_for(subscription.queue.get(), timeout=2.0)
        assert isinstance(item, SessionEndedSignal)
