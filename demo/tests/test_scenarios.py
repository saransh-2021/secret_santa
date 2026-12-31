"""Contract tests for the local demo scenario registry and seeded states."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Sequence
from datetime import date
from http import HTTPStatus
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.constants import (
    API_PREFIX,
    ROUTE_REGISTER,
    ROUTE_REGISTER_EDIT,
    ROUTE_REGISTER_LOOKUP,
    EmailCampaignKind,
    EmailReviewAction,
    ParticipantStatus,
    RecoveryKind,
)
from backend.database import DatabasePlugin
from backend.models.domain import ParticipantInput
from backend.services.email_worker import EmailQueueWorker
from backend.services.matcher import DrawGenerationBundle, generate_verified_draw
from demo.email import DemoEmailPlugin
from demo.scenarios import (
    CLIENT_SCENARIO_IDS,
    DEFAULT_SCENARIO,
    SCENARIO_MODULES,
    SCENARIOS,
    ScenarioCatalog,
    get_scenario,
    list_scenarios,
    register_scenario,
    unregister_scenario,
)
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    build_seed_context,
    initialize_draw,
    run_email_worker,
)
from demo.server import create_demo_app
from demo.settings import DemoSettings
from demo.tests.helpers import write_portal

_COMMUNICATIONS_MODULE = Path(__file__).resolve().parents[1] / "scenarios" / "communications.py"

_EXPECTED = {
    "start-empty": (False, 0, True, Counter(), Counter()),
    "registration-open": (False, 6, True, Counter(), Counter()),
    "registration-closed": (False, 6, False, Counter(), Counter()),
    "spreadsheet-import": (False, 0, True, Counter(), Counter()),
    "draw-ready": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "ready-to-unwrap": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "return-visit": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 1, ParticipantStatus.PENDING: 5}),
        Counter({None: 6}),
    ),
    "adjust-pairings": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "unwrap-reminders": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 4, ParticipantStatus.PENDING: 2}),
        Counter({None: 6}),
    ),
    "deadline-fallback": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 5, ParticipantStatus.PENDING: 1}),
        Counter({None: 6}),
    ),
    "manual-direct-reveal": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 4, ParticipantStatus.PENDING: 2}),
        Counter({None: 6}),
    ),
    "in-progress": (
        True,
        6,
        False,
        Counter(
            {
                ParticipantStatus.REVEALED: 3,
                ParticipantStatus.PENDING: 2,
                ParticipantStatus.FALLBACK_SENT: 1,
            }
        ),
        Counter({True: 2, None: 4}),
    ),
    "correct-a-status": (
        True,
        6,
        False,
        Counter(
            {
                ParticipantStatus.REVEALED: 1,
                ParticipantStatus.FALLBACK_SENT: 1,
                ParticipantStatus.PENDING: 4,
            }
        ),
        Counter({None: 6}),
    ),
    "first-dispatch-request": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 1, ParticipantStatus.PENDING: 5}),
        Counter({None: 6}),
    ),
    "dispatch-progress": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 6}),
        Counter({True: 3, False: 1, None: 2}),
    ),
    "all-gifts-sent": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 6}),
        Counter({True: 6}),
    ),
    "reveal-day": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 6}),
        Counter({True: 6}),
    ),
    "invitation-emails-delivered": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "pin-recovery-email-ready": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "receipt-gate-locked": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({True: 1, None: 5}),
    ),
    "receipt-request-ready": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({True: 2, None: 4}),
    ),
    "receipt-emails-delivered": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({True: 2, None: 4}),
    ),
    "receipt-progress": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({True: 2, None: 4}),
    ),
    "combined-check-in-ready": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({True: 2, None: 4}),
    ),
    "pin-recovery-delivered": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "pin-recovery-expired-and-cooldown": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "dispatch-emails-delivered": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "receipt-forced-early": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({True: 1, None: 5}),
    ),
    "receipt-reminders-ready": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({True: 2, None: 4}),
    ),
    "expired-check-in-link": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({True: 2, None: 4}),
    ),
    "queue-pending-worker-pass": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "queue-worker-offline": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "queue-skipped-after-unwrap": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 1, ParticipantStatus.PENDING: 5}),
        Counter({None: 6}),
    ),
    "campaign-partial-failure-retry": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "email-outcome-needs-review": (
        True,
        6,
        False,
        Counter({ParticipantStatus.PENDING: 6}),
        Counter({None: 6}),
    ),
    "all-gifts-received": (
        True,
        6,
        False,
        Counter({ParticipantStatus.REVEALED: 6}),
        Counter({True: 6}),
    ),
}


def _write_portal(root: Path) -> None:
    """Write the minimal portal fixture for scenario API tests."""
    write_portal(
        root,
        public_routes=("/", "/register", "/forgot-pin"),
        organizer_routes=(
            "",
            "/activity",
            "/setup",
            "/email",
            "/actions",
            "/pairings",
            "/pairing-editor",
        ),
    )


def test_dispatch_and_receipt_guidance_mention_manual_updates() -> None:
    """Core check-in scenarios teach the offline organizer status workflow."""
    for scenario_id in ("dispatch-progress", "receipt-progress"):
        guidance = get_scenario(scenario_id).try_text.lower()
        assert "manual" in guidance
        assert "offline" in guidance


def test_registration_scenarios_explain_pin_editing_and_roster_cleanup() -> None:
    """Registration presets teach the available pre-draw correction workflows."""
    open_guidance = get_scenario("registration-open").try_text.lower()
    closed_guidance = get_scenario("registration-closed").try_text.lower()

    assert "pin" in open_guidance
    assert "edit" in open_guidance
    assert "rename" in closed_guidance or "remove" in closed_guidance
    assert "signup" in closed_guidance
    assert "setup" in closed_guidance
    assert "before" in closed_guidance
    assert "initializ" in closed_guidance
    assert "draw" in closed_guidance


def test_registration_open_demo_issues_pin_and_supports_signup_edit(tmp_path: Path) -> None:
    """A demo signup can be registered, authenticated, and updated end to end."""
    portal = tmp_path / "dist"
    _write_portal(portal)
    app = create_demo_app(
        portal_root=portal,
        port=54321,
        scenario_id="registration-open",
        scenario_catalog=ScenarioCatalog.DEVELOPER,
        pbkdf2_iterations=1_000,
    )
    base = "http://127.0.0.1:54321"
    headers = {"Origin": base, "X-Requested-With": "XMLHttpRequest"}
    email = "signup@example.com"

    with TestClient(app, base_url=base) as client:
        created = client.post(
            API_PREFIX + ROUTE_REGISTER,
            headers=headers,
            data={
                "name": "Demo Signup",
                "email": email,
                "address": "700 Example Street, Bengaluru Urban, Karnataka, India 560001",
                "phone": "+91 98765 43210",
                "interests": "Books",
                "please_avoid": "None",
            },
        )
        assert created.status_code == HTTPStatus.OK
        registration_pin = created.json()["registration_pin"]
        assert isinstance(registration_pin, str)
        assert registration_pin

        edited = client.post(
            API_PREFIX + ROUTE_REGISTER_EDIT,
            headers=headers,
            data={
                "current_email": email,
                "pin": registration_pin,
                "name": "Corrected Demo Signup",
                "email": email,
                "address": "700 Example Street, Bengaluru Urban, Karnataka, India 560001",
                "phone": "+91 98765 43210",
                "interests": "Books and games",
                "please_avoid": "None",
            },
        )
        assert edited.status_code == HTTPStatus.OK
        assert edited.json()["registration"]["name"] == "Corrected Demo Signup"

        lookup = client.post(
            API_PREFIX + ROUTE_REGISTER_LOOKUP,
            headers=headers,
            data={"email": email, "pin": registration_pin},
        )
        assert lookup.status_code == HTTPStatus.OK
        assert lookup.json()["registration"]["name"] == "Corrected Demo Signup"


@pytest.mark.parametrize("scenario_id", _EXPECTED)
async def test_scenario_seed_contract_and_first_interaction(scenario_id: str) -> None:
    """Each preset starts in its advertised state and supports a real first interaction."""
    scenario = get_scenario(scenario_id)
    context = build_seed_context(
        port=54321,
        pbkdf2_iterations=1_000,
        scenario=scenario,
    )
    await scenario.seed(context)
    manifest = await context.database.manifests.fetch_manifest()
    registrations = await context.database.manifests.fetch_registrations()
    registration_open = await context.database.manifests.is_registration_open()
    has_draw, registered_count, expected_open, statuses, dispatches = _EXPECTED[scenario_id]

    assert (manifest is not None) is has_draw
    expected_registrations = registered_count if not has_draw else 0
    assert len(registrations) == expected_registrations
    assert registration_open is expected_open
    assert scenario.action.label
    assert scenario.action.path in {
        "",
        "/",
        "/register",
        "/setup",
        "/email",
        "/actions",
        "/activity",
        "/pairings",
        "/pairing-editor",
        "/forgot-pin",
        "/resend-check-in",
        "/__demo/inbox",
    }
    assert scenario.try_text

    if manifest is None:
        if not registration_open:
            await context.database.manifests.set_registration_open(True)
        updated = await context.database.manifests.add_registration(
            name="Extra Participant",
            email="johndoe@example.com",
            address="700 Example Street",
            phone="+91 98765 43210",
        )
        assert len(updated) == registered_count + 1
        return

    assert Counter(entry.status for entry in manifest.entries) == statuses
    assert Counter(entry.dispatched for entry in manifest.entries) == dispatches
    expected_receipts = {
        "receipt-progress": Counter({True: 2, False: 1, None: 3}),
        "receipt-reminders-ready": Counter({True: 2, False: 1, None: 3}),
        "all-gifts-received": Counter({True: 6}),
        "reveal-day": Counter({True: 6}),
    }.get(scenario_id, Counter({None: 6}))
    assert Counter(entry.received for entry in manifest.entries) == expected_receipts
    expected_receipt_requests = {
        "receipt-emails-delivered": 6,
        "receipt-progress": 6,
        "combined-check-in-ready": 6,
        "receipt-forced-early": 6,
        "receipt-reminders-ready": 6,
        "expired-check-in-link": 6,
        "all-gifts-received": 6,
        "reveal-day": 6,
    }.get(scenario_id, 0)
    assert (
        sum(entry.receipt_request is not None for entry in manifest.entries)
        == expected_receipt_requests
    )
    email = context.extra["email"]
    assert isinstance(email, DemoEmailPlugin)
    expected_email_count = {
        "invitation-emails-delivered": 6,
        "receipt-emails-delivered": 6,
        "receipt-progress": 6,
        "combined-check-in-ready": 1,
        "pin-recovery-delivered": 1,
        "pin-recovery-expired-and-cooldown": 1,
        "dispatch-emails-delivered": 6,
        "receipt-forced-early": 6,
        "expired-check-in-link": 1,
        "campaign-partial-failure-retry": 4,
    }.get(scenario_id, 0)
    assert email.message_count == expected_email_count
    assert email.scenario_inbox_mode == scenario.inbox_mode
    assert email.scenario_inbox_categories == scenario.inbox_categories
    assert all(entry.giver_email.endswith("@example.com") for entry in manifest.entries)
    pass_rows = await context.participant_passes()
    assert len(pass_rows) == 6
    assert all(set(row) == {"giver_id", "name", "email", "pin"} for row in pass_rows)
    assert [row["email"] for row in pass_rows] == [entry.giver_email for entry in manifest.entries]
    immutable_before = [entry.immutable_fingerprint() for entry in manifest.entries]
    target = manifest.entries[0]
    await context.database.manifests.record_reveal(
        target.giver_id,
        "2026-12-18T12:00:00+00:00",
    )
    assert context.database.manifests.is_dirty is False
    repeated = await context.database.manifests.fetch_manifest()
    assert repeated is not None
    assert repeated.entries[0].reveal_count == target.reveal_count + 1
    assert [entry.immutable_fingerprint() for entry in repeated.entries] == immutable_before


@pytest.mark.parametrize("scenario_id", _EXPECTED)
def test_scenario_action_overview_delivery_and_inbox_truth(
    tmp_path: Path,
    scenario_id: str,
) -> None:
    """Every preset agrees across its first action, organizer API and demo inbox."""
    portal = tmp_path / scenario_id / "dist"
    _write_portal(portal)
    app = create_demo_app(
        portal_root=portal,
        port=54321,
        scenario_id=scenario_id,
        scenario_catalog=ScenarioCatalog.DEVELOPER,
        pbkdf2_iterations=1_000,
    )
    dispatch_history = {
        "ready-to-unwrap",
        "return-visit",
        "in-progress",
        "dispatch-progress",
        "all-gifts-sent",
        "receipt-gate-locked",
        "receipt-request-ready",
        "receipt-emails-delivered",
        "receipt-progress",
        "combined-check-in-ready",
        "reveal-day",
        "dispatch-emails-delivered",
        "receipt-forced-early",
        "receipt-reminders-ready",
        "expired-check-in-link",
        "all-gifts-received",
    }
    invitation_delivery = {
        "invitation-emails-delivered",
        "queue-pending-worker-pass",
        "queue-worker-offline",
        "campaign-partial-failure-retry",
        "email-outcome-needs-review",
    }
    reminder_delivery = {"queue-skipped-after-unwrap"}
    receipt_history = {
        "receipt-emails-delivered",
        "receipt-progress",
        "combined-check-in-ready",
        "receipt-forced-early",
        "receipt-reminders-ready",
        "expired-check-in-link",
        "all-gifts-received",
        "reveal-day",
    }
    preloaded_counts = {
        "invitation-emails-delivered": 6,
        "receipt-emails-delivered": 6,
        "receipt-progress": 6,
        "combined-check-in-ready": 1,
        "pin-recovery-delivered": 1,
        "pin-recovery-expired-and-cooldown": 1,
        "dispatch-emails-delivered": 6,
        "receipt-forced-early": 6,
        "expired-check-in-link": 1,
        "campaign-partial-failure-retry": 4,
    }
    expected_kinds = set()
    if scenario_id in invitation_delivery:
        expected_kinds.add("invites")
    if scenario_id in reminder_delivery:
        expected_kinds.add("reminders")
    if scenario_id in dispatch_history:
        expected_kinds.add("dispatch_request")
    if scenario_id in receipt_history:
        expected_kinds.add("receipt_request")

    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        helper = client.get("/__demo/api/session").json()
        scenario = get_scenario(scenario_id)
        assert helper["scenario"]["id"] == scenario_id
        assert client.get(helper["scenario_action_path"]).status_code == HTTPStatus.OK
        assert set(scenario.highlighted_giver_ids).issubset(
            item["giver_id"] for item in helper["participant_passes"]
        )
        controls = client.get("/__demo")
        assert "pairing_for_giver" not in controls.text
        assert "Delivery Address" not in controls.text

        organizer_path = app.state.demo_session.settings.admin_secret_path
        login = client.post(
            f"{organizer_path}/api/",
            headers={
                "Origin": "http://127.0.0.1:54321",
                "X-Requested-With": "XMLHttpRequest",
            },
            data={
                "admin_pin": helper["organizer"]["pin"],
                "totp_code": helper["organizer"]["totp"],
            },
        )
        assert login.status_code == HTTPStatus.OK
        overview = client.get(f"{organizer_path}/api/").json()
        assert set(overview["deliveries"]) == expected_kinds
        active_only = {
            "queue-pending-worker-pass",
            "queue-worker-offline",
            "queue-skipped-after-unwrap",
            "email-outcome-needs-review",
        }
        for kind, delivery in overview["deliveries"].items():
            expected_sent = (
                4
                if scenario_id == "campaign-partial-failure-retry" and kind == "invites"
                else 0
                if scenario_id in active_only
                else 6
            )
            assert len(delivery["sent"]) == expected_sent
        expected_count = preloaded_counts.get(scenario_id, 0)
        assert helper["email_count"] == expected_count
        inbox = client.get("/__demo/inbox")
        assert inbox.status_code == HTTPStatus.OK
        if expected_count:
            for category in scenario.inbox_categories:
                assert category.value in inbox.text
            assert ">Other <" not in inbox.text


@pytest.mark.parametrize(
    ("scenario_id", "consumable"),
    [
        ("pin-recovery-delivered", True),
        ("pin-recovery-expired-and-cooldown", False),
    ],
)
async def test_recovery_scenarios_preserve_one_time_and_expired_state(
    scenario_id: str,
    consumable: bool,
) -> None:
    """Delivered PIN links are one-time; expired links stay blocked by cooldown."""
    scenario = get_scenario(scenario_id)
    context = build_seed_context(
        port=54321,
        pbkdf2_iterations=1_000,
        scenario=scenario,
    )
    await scenario.seed(context)
    manifest = await context.database.manifests.fetch_manifest()
    email = context.extra["email"]
    assert manifest is not None
    assert isinstance(email, DemoEmailPlugin)
    match = re.search(r"#([A-Za-z0-9_-]+)", email.snapshot()[0].plain_body)
    assert match is not None
    token = match.group(1)
    used = await context.database.recovery_queue.consume(manifest, token)
    assert used == (manifest.entries[0].giver_id if consumable else None)
    assert not await context.database.recovery_queue.enqueue(
        manifest,
        manifest.entries[0].giver_id,
        RecoveryKind.PIN,
    )


@pytest.mark.parametrize(
    ("scenario_id", "sent", "skipped"),
    [
        ("queue-pending-worker-pass", 6, 0),
        ("queue-worker-offline", 6, 0),
        ("queue-skipped-after-unwrap", 5, 1),
    ],
)
async def test_paused_queue_scenarios_settle_through_one_worker_pass(
    scenario_id: str,
    sent: int,
    skipped: int,
) -> None:
    """Paused queue presets settle pending and send-time eligibility through the worker."""
    scenario = get_scenario(scenario_id)
    context = build_seed_context(
        port=54321,
        pbkdf2_iterations=1_000,
        scenario=scenario,
    )
    await scenario.seed(context)
    result = await run_email_worker(context)
    assert result.sent == sent
    assert result.skipped == skipped


async def test_partial_failure_and_review_scenarios_support_organizer_resolution() -> None:
    """Failed campaigns retry and uncertain campaigns settle through organizer review."""
    partial = get_scenario("campaign-partial-failure-retry")
    context = build_seed_context(
        port=54321,
        pbkdf2_iterations=1_000,
        scenario=partial,
    )
    await partial.seed(context)
    manifest = await context.database.manifests.fetch_manifest()
    assert manifest is not None
    failed = await context.database.recovery_queue.failed_campaign_targets(
        manifest, EmailCampaignKind.INVITES
    )
    assert len(failed) == 2
    retry_at = await context.database.recovery_queue.campaign_retry_at(
        manifest, EmailCampaignKind.INVITES
    )
    assert retry_at is not None
    assert (
        await context.database.recovery_queue.retry_campaign(
            manifest,
            kind=EmailCampaignKind.INVITES,
            giver_ids=failed,
            retry_at=retry_at,
        )
        == 2
    )
    assert (await run_email_worker(context)).sent == 2
    final = await context.database.manifests.fetch_manifest()
    assert final is not None
    assert len(final.deliveries[EmailCampaignKind.INVITES].sent) == 6

    review = get_scenario("email-outcome-needs-review")
    review_context = build_seed_context(
        port=54321,
        pbkdf2_iterations=1_000,
        scenario=review,
    )
    await review.seed(review_context)
    review_manifest = await review_context.database.manifests.fetch_manifest()
    assert review_manifest is not None
    jobs = await review_context.database.recovery_queue.review_jobs(review_manifest)
    assert len(jobs) == 1
    worker = EmailQueueWorker(
        review_context.settings,
        database=review_context.database,
        pbkdf2_iterations=1_000,
    )
    assert await worker.resolve_review(review_manifest, jobs[0], EmailReviewAction.MARK_SENT)
    reviewed = await review_context.database.manifests.fetch_manifest()
    assert reviewed is not None
    assert reviewed.deliveries[EmailCampaignKind.INVITES].sent == ("p_001",)


def test_expired_check_in_link_can_be_renewed_once(tmp_path: Path) -> None:
    """Renew an expired check-in link through the real route and queue fresh mail."""
    portal = tmp_path / "dist"
    _write_portal(portal)
    app = create_demo_app(
        portal_root=portal,
        port=54321,
        scenario_id="expired-check-in-link",
        scenario_catalog=ScenarioCatalog.DEVELOPER,
        pbkdf2_iterations=1_000,
    )
    base = "http://127.0.0.1:54321"
    with TestClient(app, base_url=base) as client:
        session = app.state.demo_session
        mail = session.hooks.mail
        assert mail is not None
        message = mail.email.snapshot()[0].plain_body
        match = re.search(r"#([A-Za-z0-9_.-]+)", message)
        assert match is not None
        renewed = client.post(
            "/api/check-in-confirm",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"check_in_token": match.group(1), "resend": "1"},
        )
        assert renewed.status_code == HTTPStatus.ACCEPTED
        assert client.get("/__demo/api/session").json()["email_count"] == 2


def test_existing_scenario_copy_matches_current_workflow() -> None:
    """High-risk preset labels and actions name their true first interaction."""
    assert get_scenario("draw-ready").action.path == "/email"
    assert get_scenario("return-visit").highlighted_giver_ids == ("p_001",)
    for scenario_id in (
        "unwrap-reminders",
        "manual-direct-reveal",
        "deadline-fallback",
        "first-dispatch-request",
        "dispatch-progress",
        "receipt-gate-locked",
        "receipt-request-ready",
        "receipt-reminders-ready",
        "queue-worker-offline",
        "campaign-partial-failure-retry",
        "email-outcome-needs-review",
    ):
        assert get_scenario(scenario_id).action.path == "/email"
    assert get_scenario("correct-a-status").action.path == "/actions"
    assert get_scenario("receipt-progress").action.path == "/__demo/inbox"
    assert get_scenario("pin-recovery-email-ready").title == "PIN recovery ready to request"
    for scenario_id in (
        "unwrap-reminders",
        "manual-direct-reveal",
        "deadline-fallback",
        "first-dispatch-request",
        "dispatch-progress",
    ):
        text = get_scenario(scenario_id).try_text.lower()
        assert ".zip" in text
        assert "queue" in text
    all_sent = get_scenario("all-gifts-sent")
    assert "receipt" in all_sent.summary.lower()
    assert "next" in all_sent.try_text.lower()


async def test_scenario_registry_and_relative_dates_cross_year_boundary() -> None:
    """The registry is ordered, the default is ready, and relative dates stay in the next year."""
    scenarios = list_scenarios(ScenarioCatalog.CLIENT)
    developer_scenarios = list_scenarios(ScenarioCatalog.DEVELOPER)
    expected_modules = (
        "demo.scenarios.registration",
        "demo.scenarios.draw_setup",
        "demo.scenarios.invitations",
        "demo.scenarios.unwrap",
        "demo.scenarios.follow_up",
        "demo.scenarios.dispatch",
        "demo.scenarios.receipt",
        "demo.scenarios.email_queue",
        "demo.scenarios.event_close",
    )
    expected_groups = (
        "1. Registration & import",
        "2. Draw & pairing setup",
        "3. Invitations & PIN recovery",
        "4. Participant unwrap",
        "5. Unwrap follow-up & fallback",
        "6. Gift dispatch",
        "7. Gift receipt & check-ins",
        "8. Email queue & delivery review",
        "9. Event close & Reveal Day",
    )
    expected_client_order = (
        "spreadsheet-import",
        "draw-ready",
        "adjust-pairings",
        "invitation-emails-delivered",
        "pin-recovery-email-ready",
        "ready-to-unwrap",
        "return-visit",
        "unwrap-reminders",
        "manual-direct-reveal",
        "dispatch-emails-delivered",
        "dispatch-progress",
        "receipt-emails-delivered",
        "combined-check-in-ready",
        "all-gifts-received",
        "reveal-day",
    )
    expected_full_order = (
        "start-empty",
        "registration-open",
        "registration-closed",
        "spreadsheet-import",
        "draw-ready",
        "adjust-pairings",
        "invitation-emails-delivered",
        "pin-recovery-email-ready",
        "pin-recovery-delivered",
        "pin-recovery-expired-and-cooldown",
        "ready-to-unwrap",
        "return-visit",
        "unwrap-reminders",
        "manual-direct-reveal",
        "deadline-fallback",
        "correct-a-status",
        "first-dispatch-request",
        "dispatch-emails-delivered",
        "dispatch-progress",
        "in-progress",
        "all-gifts-sent",
        "receipt-gate-locked",
        "receipt-forced-early",
        "receipt-request-ready",
        "receipt-emails-delivered",
        "receipt-progress",
        "receipt-reminders-ready",
        "combined-check-in-ready",
        "expired-check-in-link",
        "queue-pending-worker-pass",
        "queue-worker-offline",
        "queue-skipped-after-unwrap",
        "campaign-partial-failure-retry",
        "email-outcome-needs-review",
        "all-gifts-received",
        "reveal-day",
    )
    assert len(SCENARIOS) == 36
    assert tuple(CLIENT_SCENARIO_IDS) == expected_client_order
    assert tuple(scenario.scenario_id for scenario in SCENARIOS) == expected_full_order
    assert tuple(scenario.scenario_id for scenario in developer_scenarios) == tuple(
        scenario.scenario_id for scenario in SCENARIOS
    )
    assert tuple(scenario.scenario_id for scenario in scenarios) == CLIENT_SCENARIO_IDS
    assert expected_modules == SCENARIO_MODULES
    assert [scenario.group for scenario in scenarios] == sorted(
        (scenario.group for scenario in scenarios),
        key=lambda group: expected_groups.index(group),
    )
    assert {scenario.group for scenario in scenarios} == set(expected_groups) - {
        "8. Email queue & delivery review"
    }
    assert not await asyncio.to_thread(_COMMUNICATIONS_MODULE.exists)
    assert DEFAULT_SCENARIO == "ready-to-unwrap"
    assert get_scenario(DEFAULT_SCENARIO).scenario_id == "ready-to-unwrap"
    assert get_scenario(DEFAULT_SCENARIO).title == "Unwrap your gift and confirm delivery"
    assert [scenario.scenario_id for scenario in SCENARIOS if scenario.is_default] == [
        "ready-to-unwrap"
    ]
    assert len({scenario.scenario_id for scenario in scenarios}) == 15
    assert all(scenario.group != "8. Email queue & delivery review" for scenario in scenarios)
    queue_scenarios = [
        scenario for scenario in SCENARIOS if scenario.group == "8. Email queue & delivery review"
    ]
    assert len(queue_scenarios) == 5
    assert all(not scenario.auto_process for scenario in queue_scenarios)

    deadline = get_scenario("deadline-fallback")
    context = build_seed_context(
        port=54321,
        pbkdf2_iterations=1_000,
        today=date(2026, 12, 30),
        scenario=deadline,
    )
    await deadline.seed(context)
    assert context.settings.dispatch_date == date(2026, 12, 30)
    assert context.settings.reveal_date == date(2027, 1, 6)
    reveal_day_spec = get_scenario("reveal-day")
    reveal_day = build_seed_context(
        port=54321,
        pbkdf2_iterations=1_000,
        today=date(2026, 12, 30),
        scenario=reveal_day_spec,
    )
    await reveal_day_spec.seed(reveal_day)
    assert reveal_day.settings.dispatch_date == date(2026, 12, 23)
    assert reveal_day.settings.reveal_date == date(2026, 12, 30)


async def test_runtime_scenario_registration_appears_in_demo_api(tmp_path: Path) -> None:
    """An extension can add one spec at runtime without changing core routing."""
    portal = tmp_path / "dist"
    _write_portal(portal)

    async def seed(_context: SeedContext) -> None:
        """Provide a no-op seed for runtime registration testing."""
        return

    extension = ScenarioSpec(
        scenario_id="third-party-receipt",
        title="Gift receipt",
        group="Feature extensions",
        summary="Receipt-specific starting state.",
        try_text="Try the receipt flow.",
        action=ScenarioAction(label="Open receipt", path="/"),
        seed=seed,
    )
    register_scenario(extension)
    try:
        app = create_demo_app(
            portal_root=portal,
            port=54321,
            scenario_catalog=ScenarioCatalog.DEVELOPER,
            pbkdf2_iterations=1_000,
        )
        with TestClient(app, base_url="http://127.0.0.1:54321") as client:
            assert client.get("/__demo/api/scenarios").status_code == HTTPStatus.OK
            payload = client.get("/__demo/api/scenarios").json()
            assert payload[-1]["id"] == extension.scenario_id
            assert get_scenario(extension.scenario_id) is extension
            helper = client.get("/__demo/api/session").json()
            assert helper["scenario"]["id"] == DEFAULT_SCENARIO
            assert helper["participant_passes"]
    finally:
        unregister_scenario(extension.scenario_id)


async def test_draw_generation_yields_to_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synchronous cryptographic draw generation cannot stall demo request handling."""
    original = generate_verified_draw
    events: list[str] = []

    def slow_generation(
        participants: Sequence[ParticipantInput],
        settings: DemoSettings,
        *,
        pbkdf2_iterations: int,
    ) -> DrawGenerationBundle:
        """Record a short blocking generation window in the worker thread."""
        events.append("start")
        time.sleep(0.05)
        result = original(
            participants,
            settings,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        events.append("end")
        return result

    monkeypatch.setattr("demo.scenarios.contract.generate_verified_draw", slow_generation)
    context = build_seed_context(port=54321, pbkdf2_iterations=1_000)
    loop = asyncio.get_running_loop()
    loop.call_later(0.01, events.append, "tick")

    await initialize_draw(context)
    await asyncio.sleep(0.02)

    assert events.index("tick") < events.index("end")


def test_scenario_context_uses_shared_roster_without_test_helpers() -> None:
    """Build seed state from six fictional example.com participants."""
    context = build_seed_context(port=54321, pbkdf2_iterations=1_000)
    assert len(context.participants) == 6
    assert all(isinstance(person, ParticipantInput) for person in context.participants)
    assert all(person.email.endswith("@example.com") for person in context.participants)
    assert isinstance(context.database, DatabasePlugin)
