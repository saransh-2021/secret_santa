"""Contract tests for the disposable direct in-memory database."""

from __future__ import annotations

import pytest

from backend.constants import (
    RECOVERY_CLAIM_SECONDS,
    AppEnv,
    DatabaseChangeDomain,
    EmailCampaignKind,
    EmailReviewAction,
    EmailWorkerPlugin,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
)
from backend.database import ManifestOverwriteError, ThankYouAlreadySubmittedError
from backend.database.repository import RelationalManifestRepository
from backend.models.domain import (
    CampaignDelivery,
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    EncryptedThankYouRecord,
    EnvironmentSettings,
    ParticipantInput,
    ProofReport,
    compute_manifest_hash,
)
from backend.services.email_worker import EmailQueueWorker
from demo.database import (
    DemoDatabase,
    DemoDatabaseDriver,
    DemoManifestStore,
    DemoRecoveryQueue,
    build_demo_database,
)
from demo.settings import build_demo_settings


def _manifest(draw_id: str) -> DrawManifest:
    """Build a five-entry draw manifest for encrypted-store tests."""
    entries = [
        EncryptedEntry(
            giver_id=f"p_{index:03d}",
            giver_name=f"Demo {index}",
            giver_email=f"demo{index}@example.invalid",
            user_encrypted_blob=EncryptedBlob(
                salt_hex=f"{index:032x}",
                nonce_hex=f"{index:024x}",
                ciphertext_hex="aa" * 64,
            ),
            fallback_encrypted_blob=EncryptedBlob(
                salt_hex=f"{index + 100:032x}",
                nonce_hex=f"{index + 100:024x}",
                ciphertext_hex="bb" * 64,
            ),
            pin_encrypted_blob=EncryptedBlob(
                salt_hex=f"{index + 200:032x}",
                nonce_hex=f"{index + 200:024x}",
                ciphertext_hex="cc" * 16,
            ),
            commitment_salt_hex=f"{index + 300:032x}",
            match_commitment_hash=f"{index:064x}",
        )
        for index in range(1, 6)
    ]
    created_at = "2026-12-01T10:00:00+00:00"
    manifest_hash = compute_manifest_hash(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at=created_at,
        entries=entries,
    )
    return DrawManifest(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at=created_at,
        event_title="Secret Santa Demo 2026",
        budget_label="USD 25",
        dispatch_date_label="Dec 15th",
        reveal_date_label="Dec 22nd",
        proof_report=ProofReport(
            participant_count=5,
            bijection_verified=True,
            zero_self_matches=True,
            zero_mutual_swaps=True,
            single_cycle_verified=True,
            cycle_length=5,
            user_pin_decrypt_verified=True,
            fallback_key_decrypt_verified=True,
            commitment_hashes_verified=True,
            verified_at=created_at,
        ),
        entries=entries,
        manifest_hash=manifest_hash,
    )


async def test_demo_registration_auth_survives_mutations_and_clears_on_draw() -> None:
    """Demo storage preserves registration auth until the first draw boundary."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    store = driver.committed_store
    assert isinstance(store, DemoManifestStore)
    database = DemoDatabase(driver, RelationalManifestRepository(store))
    repo = database.manifests

    await repo.add_registration(
        name="Zoe Doe",
        email="zoedoe@example.com",
        address="1 Test Street",
        phone="+91 98765 43210",
        pin_verifier=b"z" * 48,
    )
    await repo.add_registration(
        name="Bob Doe",
        email="bobdoe@example.com",
        address="2 Test Street",
        phone="+91 98765 43211",
        pin_verifier=b"b" * 48,
    )
    zoe_before = await repo.fetch_registration_for_edit("zoedoe@example.com")
    assert zoe_before is not None

    roster, updated = await repo.update_registration(
        current_email="zoedoe@example.com",
        expected_pin_verifier=b"z" * 48,
        name="Jane Doe",
        email="janedoe@example.com",
        address="3 Test Street",
        phone="+91 98765 43212",
        interests="Books",
        please_avoid="Perfume",
    )
    assert [(participant.giver_id, participant.name) for participant in roster] == [
        ("p_001", "Bob Doe"),
        ("p_002", "Jane Doe"),
    ]
    assert updated.name == "Jane Doe"
    updated_auth = await repo.fetch_registration_for_edit("janedoe@example.com")
    assert updated_auth is not None
    assert updated_auth.pin_verifier == b"z" * 48
    assert updated_auth.registered_at == zoe_before.registered_at

    metadata_before, _ = await store.read_registration_metadata()
    assert metadata_before == (
        ("p_001", "Bob Doe", metadata_before[0][2]),
        ("p_002", "Jane Doe", metadata_before[1][2]),
    )
    roster, renamed = await repo.rename_registration(
        giver_id="p_002", expected_name="Jane Doe", name="John Doe"
    )
    assert renamed.name == "John Doe"
    assert [(participant.giver_id, participant.name) for participant in roster] == [
        ("p_001", "Bob Doe"),
        ("p_002", "John Doe"),
    ]
    metadata_after, _ = await store.read_registration_metadata()
    assert metadata_after == (
        ("p_001", "Bob Doe", metadata_before[0][2]),
        ("p_002", "John Doe", metadata_before[1][2]),
    )
    renamed_auth = await repo.fetch_registration_for_edit("janedoe@example.com")
    assert renamed_auth is not None
    assert renamed_auth.pin_verifier == b"z" * 48
    assert renamed_auth.registered_at == zoe_before.registered_at

    roster, deleted = await repo.delete_registration(giver_id="p_001", expected_name="Bob Doe")
    assert deleted.name == "Bob Doe"
    assert [(participant.giver_id, participant.name) for participant in roster] == [
        ("p_001", "John Doe")
    ]
    survivor = await repo.fetch_registration_for_edit("janedoe@example.com")
    assert survivor is not None
    assert survivor.pin_verifier == b"z" * 48
    assert survivor.registered_at == zoe_before.registered_at

    await repo.initialize_manifest(_manifest("draw-demo-registration-auth"))
    await repo.set_registration_open(True, force_reopen=True)
    cleared = await repo.fetch_registration_for_edit("janedoe@example.com")
    assert cleared is not None
    assert cleared.pin_verifier is None
    assert cleared.registered_at == zoe_before.registered_at


async def test_committed_data_is_direct_and_stale_writes_are_refused() -> None:
    """Direct encrypted rows commit immediately and stale reveals fail closed."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))
    original = _manifest("draw-demo-001")

    await database.manifests.initialize_manifest(original)
    stored = await driver.committed_store.read_active_draw()
    assert stored == original
    assert stored is not original
    assert all(
        entry.user_encrypted_blob.ciphertext_hex.startswith("aa") for entry in stored.entries
    )

    replacement = _manifest("draw-demo-002")
    replacement.entries[0].match_commitment_hash = "f" * 64
    replacement.manifest_hash = compute_manifest_hash(
        draw_id=replacement.draw_id,
        environment=replacement.environment,
        created_at=replacement.created_at,
        entries=replacement.entries,
    )
    await database.manifests.initialize_manifest(replacement, force_reinitialize=True)
    with pytest.raises(ManifestOverwriteError):
        await database.manifests.record_current_reveal(
            original.entries[0], "2026-12-01T11:00:00+00:00"
        )


async def test_demo_store_supports_live_fingerprint_and_commit_notifications() -> None:
    """Demo reads expose plaintext metadata and writes notify the shared live hub."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))
    participant = ParticipantInput(
        giver_id="registration-demo",
        name="johndoe",
        email="johndoe@example.invalid",
        address="opaque address fixture",
        phone="+10000000000",
    )
    manifest = _manifest("draw-demo-live")
    changes: list[DatabaseChangeDomain] = []

    await database.connect()
    try:
        async with database.subscribe_changes(changes.append):
            await driver.committed_store.write_registrations([participant], registration_open=True)
            await database.manifests.initialize_manifest(manifest)
            assert await database.recovery_queue.enqueue(
                manifest, "registration-demo", RecoveryKind.PIN
            )
        metadata, is_open = await driver.committed_store.read_registration_metadata()
        assert metadata == (("registration-demo", "johndoe", metadata[0][2]),)
        assert is_open is False
        assert metadata[0][2]
        assert changes.count(DatabaseChangeDomain.REGISTRATIONS) == 2
        assert changes.count(DatabaseChangeDomain.MANIFEST) == 1
        assert changes.count(DatabaseChangeDomain.QUEUE) == 1
        fingerprint = await database.read_organizer_state_fingerprint()
        assert fingerprint.registration_rows == metadata
        assert fingerprint.registration_open is False
    finally:
        await database.disconnect()


async def test_demo_store_commits_positive_receipt_thank_you_and_queue_atomically() -> None:
    """Demo thank-you writes persist receipt, encrypted content and one queue intent together."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))
    manifest = _manifest("draw-demo-thank-you")
    thank_you = EncryptedThankYouRecord(
        draw_id=manifest.draw_id,
        recipient_giver_id="p_001",
        message_ciphertext=b"encrypted-note",
        created_at="2026-12-20T10:00:00+00:00",
    )
    changes: list[DatabaseChangeDomain] = []

    await database.manifests.initialize_manifest(manifest)
    async with database.subscribe_changes(changes.append):
        result = await database.manifests.record_positive_receipt_thank_you(
            "p_001",
            thank_you=thank_you,
            updated_at_iso="2026-12-20T10:00:00+00:00",
        )

    assert result.created is True
    assert result.receipt.received is True
    assert await database.manifests.fetch_thank_you("p_001") == thank_you
    pending = await database.recovery_queue.pending(manifest, retry_failed=False)
    assert [(job.giver_id, job.kind) for job in pending] == [("p_001", RecoveryKind.THANK_YOU)]
    duplicate = await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=thank_you,
        updated_at_iso="2026-12-20T10:01:00+00:00",
    )
    assert duplicate.created is False
    assert changes.count(DatabaseChangeDomain.MANIFEST) == 1
    assert changes.count(DatabaseChangeDomain.QUEUE) == 1


async def test_demo_participant_thank_you_follows_manual_positive_receipt() -> None:
    """Demo content submission remains possible after a plain organizer receipt Yes."""
    settings = build_demo_settings(port=54321)
    database = build_demo_database(settings, pbkdf2_iterations=1_000)
    manifest = _manifest("draw-demo-manual-then-thank-you")
    thank_you = EncryptedThankYouRecord(
        draw_id=manifest.draw_id,
        recipient_giver_id="p_001",
        message_ciphertext=b"encrypted-note",
        created_at="2026-12-20T10:00:00+00:00",
    )
    await database.manifests.initialize_manifest(manifest)
    await database.manifests.record_receipt_status(
        "p_001",
        received=True,
        updated_at_iso="2026-12-20T09:00:00+00:00",
    )

    result = await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=thank_you,
        updated_at_iso=thank_you.created_at,
    )

    assert result.created is True
    assert result.receipt.received_at == "2026-12-20T09:00:00+00:00"
    assert await database.manifests.fetch_thank_you("p_001") == thank_you


@pytest.mark.parametrize("answer", [False, None])
async def test_demo_store_refuses_to_clear_submitted_thank_you(answer: bool | None) -> None:
    """Demo storage keeps a submitted receipt at Yes just like durable providers."""
    settings = build_demo_settings(port=54321)
    database = build_demo_database(settings, pbkdf2_iterations=1_000)
    manifest = _manifest("draw-demo-thank-you-lock")
    thank_you = EncryptedThankYouRecord(
        draw_id=manifest.draw_id,
        recipient_giver_id="p_001",
        message_ciphertext=b"encrypted-note",
        created_at="2026-12-20T10:00:00+00:00",
    )
    await database.manifests.initialize_manifest(manifest)
    await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=thank_you,
        updated_at_iso=thank_you.created_at,
    )

    with pytest.raises(ThankYouAlreadySubmittedError):
        await database.manifests.record_receipt_status(
            "p_001",
            received=answer,
            updated_at_iso="2026-12-20T11:00:00+00:00",
            expected_draw_id=manifest.draw_id,
        )

    saved = await database.manifests.fetch_manifest()
    assert saved is not None
    assert saved.entries[0].received is True
    assert await database.manifests.fetch_thank_you("p_001") == thank_you


async def test_disconnect_and_recovery_queue_are_single_use() -> None:
    """Shutdown closes the driver and the queue enforces claims and token use."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))
    manifest = _manifest("draw-demo-queue")

    await database.connect()
    try:
        await database.manifests.initialize_manifest(manifest)
        await database.manifests.record_reveal("p_002", "2026-12-01T11:00:00+00:00")
        assert await database.recovery_queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
        assert not await database.recovery_queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
        jobs = await database.recovery_queue.pending(manifest, retry_failed=False)
        assert len(jobs) == 1
        claim = await database.recovery_queue.claim(jobs[0], retry_failed=False)
        assert claim is not None
        assert await database.recovery_queue.claim(jobs[0], retry_failed=True) is None
        await database.recovery_queue.finish(
            claim,
            sent=True,
            token="one-time-token",
            pin_until=2**40,
        )
        assert await database.recovery_queue.consume(manifest, "one-time-token") == "p_001"
        assert await database.recovery_queue.consume(manifest, "one-time-token") is None
        summary = await database.recovery_queue.summary(manifest)
        assert summary.counts[RecoveryKind.PIN][RecoveryState.SENT] == 1
    finally:
        await database.disconnect()

    saved = await driver.committed_store.read_active_draw()
    assert saved is not None
    assert saved.entries[1].status is ParticipantStatus.REVEALED
    assert saved.entries[1].reveal_count == 1


async def test_positive_receipt_atomically_persists_thank_you_and_queue_intent() -> None:
    """The first positive receipt stores encrypted content and one worker job."""
    settings = build_demo_settings(port=54321)
    database = build_demo_database(settings, pbkdf2_iterations=1_000)
    manifest = _manifest("draw-demo-thank-you")
    await database.manifests.initialize_manifest(manifest)
    thank_you = EncryptedThankYouRecord(
        draw_id=manifest.draw_id,
        recipient_giver_id="p_001",
        message_ciphertext=b"encrypted-note",
        created_at="2026-12-01T11:00:00+00:00",
    )

    result = await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=thank_you,
        updated_at_iso=thank_you.created_at,
        email_draw_id=manifest.draw_id,
    )

    assert result.created is True
    assert result.receipt.received is True
    assert await database.manifests.fetch_thank_you("p_001") == thank_you
    jobs = await database.recovery_queue.pending(manifest, retry_failed=False)
    assert [(job.giver_id, job.kind) for job in jobs] == [("p_001", RecoveryKind.THANK_YOU)]

    duplicate = await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=thank_you,
        updated_at_iso="2026-12-01T12:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )
    assert duplicate.created is False
    assert len(await database.recovery_queue.pending(manifest, retry_failed=False)) == 1


async def test_create_draw_initializes_environment_settings_for_worker_check_in() -> None:
    """A draw seeds app settings, then worker check-in records the chosen plugin."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))

    await database.manifests.initialize_manifest(_manifest("draw-demo-settings"))

    stored = await driver.committed_store.read_environment_settings()
    expected = EnvironmentSettings.from_app_settings(settings).model_copy(
        update={"active_draw_id": "draw-demo-settings", "registration_open": False}
    )
    assert stored is not None
    assert stored.model_dump(exclude={"updated_at"}) == expected.model_dump(exclude={"updated_at"})
    await driver.committed_store.check_in(EmailWorkerPlugin.SMTP)
    checked = await driver.committed_store.read_environment_settings()
    assert checked is not None
    assert checked.email_worker_plugin is EmailWorkerPlugin.SMTP
    assert checked.email_worker_checked_at is not None


async def test_manual_campaigns_and_retries_store_relational_delivery_rows() -> None:
    """Manual and retried campaign outcomes are persistent per-recipient rows."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))
    manifest = _manifest("draw-demo-campaigns")
    await database.manifests.initialize_manifest(manifest)

    await database.manifests.mark_dispatch_requested(
        draw_id=manifest.draw_id,
        giver_ids=("p_001",),
        arrival_date_label="Dec 15th",
    )
    await database.manifests.mark_receipt_requested(
        draw_id=manifest.draw_id,
        giver_ids=("p_002",),
        arrival_date_label="Dec 22nd",
    )
    first = CampaignDelivery(
        recorded_at="2026-12-10T10:00:00+00:00",
        sent=("p_003",),
        failed=("p_004",),
        arrival_date_label="Dec 20th",
    )
    await database.manifests.record_campaign(manifest.draw_id, EmailCampaignKind.INVITES, first)
    retry = CampaignDelivery(
        recorded_at="2026-12-10T11:00:00+00:00",
        sent=("p_004",),
        failed=(),
        arrival_date_label="Dec 20th",
    )
    await database.manifests.record_campaign(
        manifest.draw_id,
        EmailCampaignKind.INVITES,
        retry,
        previous=first,
    )

    current = await database.manifests.fetch_manifest()
    assert current is not None
    assert current.deliveries[EmailCampaignKind.DISPATCH_REQUEST].sent == ("p_001",)
    assert current.deliveries[EmailCampaignKind.RECEIPT_REQUEST].sent == ("p_002",)
    invite_delivery = current.deliveries[EmailCampaignKind.INVITES]
    assert invite_delivery.sent == ("p_003", "p_004")
    assert invite_delivery.failed == ()
    assert current.entries[0].dispatch_request is not None
    assert current.entries[1].receipt_request is not None


async def test_worker_settlement_and_review_match_relational_delivery_assembly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker and organizer decisions match relational manifest side effects."""
    now = 1_800_000_000
    monkeypatch.setattr("demo.database.time.time", lambda: now)
    settings = build_demo_settings(port=54321)
    database = build_demo_database(settings, pbkdf2_iterations=1_000)
    manifest = _manifest("draw-demo-worker")
    await database.manifests.initialize_manifest(manifest)
    worker = EmailQueueWorker(settings, database=database, pbkdf2_iterations=1_000)

    kind = EmailCampaignKind.DISPATCH_REQUEST
    assert (
        await database.recovery_queue.enqueue_campaign(
            manifest,
            giver_ids=("p_001", "p_002"),
            kind=kind,
            arrival_date_label="Dec 15th",
        )
        == 2
    )
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    sent_claim = await database.recovery_queue.claim(jobs[0], retry_failed=False)
    failed_claim = await database.recovery_queue.claim(jobs[1], retry_failed=False)
    assert sent_claim is not None
    assert failed_claim is not None
    sent_outcome = await worker.settle_prepared_claim(sent_claim, jobs[0], sent=True)
    failed_outcome = await worker.settle_prepared_claim(failed_claim, jobs[1], sent=False)
    assert sent_outcome is RecoveryState.SENT
    assert failed_outcome is RecoveryState.FAILED

    current = await database.manifests.fetch_manifest()
    assert current is not None
    assert current.deliveries[kind].sent == ("p_001",)
    assert current.deliveries[kind].failed == ()
    assert current.entries[0].dispatch_request is not None
    assert current.entries[1].dispatch_request is None
    assert (await database.recovery_queue.failed_campaign_targets(manifest, kind)) == ("p_002",)

    retry_at = await database.recovery_queue.campaign_retry_at(manifest, kind)
    assert retry_at is not None
    assert (
        await database.recovery_queue.retry_campaign(
            manifest, kind=kind, giver_ids=("p_002",), retry_at=retry_at
        )
        == 1
    )
    retry_job = (await database.recovery_queue.ready_jobs(manifest, retry_failed=False))[0]
    retry_claim = await database.recovery_queue.claim(retry_job, retry_failed=False)
    assert retry_claim is not None
    assert (
        await worker.settle_prepared_claim(retry_claim, retry_job, sent=True) is RecoveryState.SENT
    )

    review_kind = EmailCampaignKind.RECEIPT_REQUEST
    assert (
        await database.recovery_queue.enqueue_campaign(
            manifest,
            giver_ids=("p_003", "p_004"),
            kind=review_kind,
            arrival_date_label="Dec 22nd",
        )
        == 2
    )
    review_jobs = [
        job
        for job in await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
        if job.kind == review_kind
    ]
    review_claims = [
        await database.recovery_queue.claim(job, retry_failed=False) for job in review_jobs
    ]
    assert all(claim is not None for claim in review_claims)
    now += RECOVERY_CLAIM_SECONDS + 1
    uncertain = await database.recovery_queue.review_jobs(manifest)
    assert len(uncertain) == 2
    assert await worker.resolve_review(manifest, uncertain[0], EmailReviewAction.MARK_SENT)
    assert await worker.resolve_review(manifest, uncertain[1], EmailReviewAction.RETRY)

    final = await database.manifests.fetch_manifest()
    assert final is not None
    assert final.deliveries[kind].sent == ("p_001", "p_002")
    assert final.deliveries[kind].failed == ()
    assert final.deliveries[review_kind].sent == ("p_003",)
    assert final.entries[2].receipt_request is not None
    assert final.entries[3].receipt_request is None
    assert await database.recovery_queue.pending(manifest, retry_failed=False) == []
    assert len(await database.recovery_queue.ready_jobs(manifest, retry_failed=False)) == 1


async def test_stale_campaign_enqueue_leaves_no_orphan_queue_rows() -> None:
    """A draw replacement refuses an old campaign without retaining its queued rows."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))
    old = _manifest("draw-demo-old-queue")
    new = _manifest("draw-demo-new-queue")
    await database.manifests.initialize_manifest(old)
    await database.manifests.initialize_manifest(new, force_reinitialize=True)

    with pytest.raises(ManifestOverwriteError):
        await database.recovery_queue.enqueue_campaign(
            old,
            giver_ids=(old.entries[0].giver_id,),
            kind=EmailCampaignKind.INVITES,
        )

    assert await database.recovery_queue.ready_jobs(old, retry_failed=False) == []


async def test_campaign_only_enqueue_expires_bounded_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Campaign enqueue purges expired rows even when no recovery request arrives."""
    now = 1_800_000_000
    monkeypatch.setattr("demo.database.time.time", lambda: now)
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))
    manifest = _manifest("draw-demo-expired-campaigns")
    await database.manifests.initialize_manifest(manifest)
    queue = database.recovery_queue
    assert isinstance(queue, DemoRecoveryQueue)

    await queue.enqueue_campaign(
        manifest,
        giver_ids=(manifest.entries[0].giver_id,),
        kind=EmailCampaignKind.INVITES,
    )
    now += queue.retention_seconds + 1
    await queue.enqueue_campaign(
        manifest,
        giver_ids=(manifest.entries[0].giver_id,),
        kind=EmailCampaignKind.REMINDERS,
    )

    assert len(queue._rows) == 1


async def test_committed_store_returns_deep_copies_for_mutable_domain_models() -> None:
    """Mutating returned manifests, entries, registrations or settings cannot alter storage."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))
    original = _manifest("draw-demo-isolation")
    await database.manifests.initialize_manifest(original)
    await driver.committed_store.write_registrations(
        [
            ParticipantInput(
                giver_id="registration-001",
                name="Demo Participant",
                email="johndoe@example.com",
                address="Demo address",
                phone="",
            )
        ],
        registration_open=False,
    )

    manifest_copy = await driver.committed_store.read_active_draw()
    registrations, _ = await driver.committed_store.read_registrations()
    environment_copy = await driver.committed_store.read_environment_settings()
    revealed = await database.manifests.record_reveal("p_001", "2026-12-10T10:00:00+00:00")
    assert manifest_copy is not None
    assert environment_copy is not None
    object.__setattr__(manifest_copy.entries[0], "giver_name", "Changed participant")
    object.__setattr__(registrations[0], "name", "Changed registration")
    object.__setattr__(environment_copy, "event_name", "Changed event")
    object.__setattr__(revealed, "giver_name", "Changed revealed entry")

    saved_manifest = await driver.committed_store.read_active_draw()
    saved_registrations, _ = await driver.committed_store.read_registrations()
    saved_environment = await driver.committed_store.read_environment_settings()
    assert saved_manifest is not None
    assert saved_environment is not None
    assert saved_manifest.entries[0].giver_name == "Demo 1"
    assert saved_registrations[0].name == "Demo Participant"
    assert saved_environment.event_name == settings.event_name
