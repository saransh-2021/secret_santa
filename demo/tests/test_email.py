"""Contract tests for queue-driven demo email and safe inbox rendering."""

from __future__ import annotations

import asyncio
import re
import time
from unittest.mock import AsyncMock

import pytest

from backend.constants import RecoveryKind, RecoveryState
from backend.database import ManifestStorageError
from backend.services.email_worker import EmailWorkerCounts
from backend.services.mailer import PreparedEmail
from demo.email import (
    DemoEmailCategory,
    DemoEmailPlugin,
    DemoInboxMode,
    DemoMailController,
)
from demo.scenarios.contract import build_seed_context, initialize_draw


async def test_mail_controller_processes_real_queue_and_retries_failed_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paused controller exposes failures until an explicit worker retry succeeds."""
    now = 1_800_000_000
    monkeypatch.setattr("demo.database.time.time", lambda: now)
    context = build_seed_context(port=54321, pbkdf2_iterations=1_000)
    manifest = await initialize_draw(context)
    recipient = manifest.entries[0].giver_email
    sink = DemoEmailPlugin(
        context.settings.portal_base_url,
        scenario_title="Queue test",
        inbox_mode=DemoInboxMode.PARTICIPANT,
        inbox_categories=(DemoEmailCategory.PIN_RECOVERY,),
    )
    controller = DemoMailController(
        context.settings,
        database=context.database,
        email=sink,
        csrf_token="demo-csrf",
        auto_process=False,
        pbkdf2_iterations=1_000,
    )

    assert await context.database.recovery_queue.enqueue(
        manifest, manifest.entries[0].giver_id, RecoveryKind.PIN
    )
    sink.set_failure(recipient, enabled=True)
    assert sink.message_count == 0
    failed = await controller.process_once()
    assert failed.failed == 1
    assert sink.message_count == 0
    queue_summary = await context.database.recovery_queue.summary(manifest)
    assert queue_summary.counts[RecoveryKind.PIN][RecoveryState.FAILED] == 1

    sink.set_failure(recipient, enabled=False)
    now += context.settings.recovery_email_cooldown_seconds
    retried = await controller.process_once(retry_failed=True)
    assert retried == EmailWorkerCounts(sent=1)
    assert sink.message_count == 1


async def test_second_pin_email_supersedes_the_first_queue_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later PIN request replaces the prior recovery token digest in queue state."""
    now = int(time.time())
    monkeypatch.setattr("demo.database.time.time", lambda: now)
    context = build_seed_context(port=54321, pbkdf2_iterations=1_000)
    manifest = await initialize_draw(context)
    sink = DemoEmailPlugin(
        context.settings.portal_base_url,
        scenario_title="PIN supersession",
        inbox_mode=DemoInboxMode.PARTICIPANT,
        inbox_categories=(DemoEmailCategory.PIN_RECOVERY,),
    )
    controller = DemoMailController(
        context.settings,
        database=context.database,
        email=sink,
        csrf_token="demo-csrf",
        auto_process=False,
        pbkdf2_iterations=1_000,
    )

    assert await context.database.recovery_queue.enqueue(
        manifest, manifest.entries[0].giver_id, RecoveryKind.PIN
    )
    await controller.process_once()
    first_message = sink.snapshot()[0].plain_body
    first_match = re.search(r"#([A-Za-z0-9_-]+)", first_message)
    assert first_match is not None
    first_token = first_match.group(1)

    now += context.settings.recovery_email_cooldown_seconds + 1
    assert await context.database.recovery_queue.enqueue(
        manifest, manifest.entries[0].giver_id, RecoveryKind.PIN
    )
    await controller.process_once()
    second_message = sink.snapshot()[0].plain_body
    second_match = re.search(r"#([A-Za-z0-9_-]+)", second_message)
    assert second_match is not None
    second_token = second_match.group(1)

    assert second_token != first_token
    assert await context.database.recovery_queue.consume(manifest, first_token) is None
    assert (
        await context.database.recovery_queue.consume(manifest, second_token)
        == manifest.entries[0].giver_id
    )


async def test_worker_stop_does_not_reraise_a_failed_background_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopping the controller does not re-raise a failed automatic pass."""
    context = build_seed_context(port=54321, pbkdf2_iterations=1_000)
    sink = DemoEmailPlugin(
        context.settings.portal_base_url,
        scenario_title="Worker cleanup",
    )
    controller = DemoMailController(
        context.settings,
        database=context.database,
        email=sink,
        csrf_token="demo-csrf",
        auto_process=True,
        pbkdf2_iterations=1_000,
    )
    monkeypatch.setattr(
        controller._worker,
        "process",
        AsyncMock(side_effect=ManifestStorageError("queue unavailable")),
    )

    await controller.start()
    await asyncio.sleep(0)
    await controller.stop()
    assert (await controller._worker_payload())["last_worker_error"] is not None


async def test_inbox_preserves_html_and_renders_safe_spoiler_aware_views() -> None:
    """The inbox stores full mail while exposing sandboxed HTML and escaped text."""
    context = build_seed_context(port=54321, pbkdf2_iterations=1_000)
    sink = DemoEmailPlugin(
        context.settings.portal_base_url,
        scenario_title="Rendering test",
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=tuple(DemoEmailCategory),
    )
    controller = DemoMailController(
        context.settings,
        database=context.database,
        email=sink,
        csrf_token="demo-csrf",
        auto_process=False,
        pbkdf2_iterations=1_000,
    )
    messages = (
        PreparedEmail(
            to="johndoe1@example.com",
            subject="Your Private Reveal PIN",
            plain_body=f"Use {context.settings.portal_base_url}/recover-pin#token=one",
            html_body=(
                "<html><HEAD></HEAD><body><b>Invitation</b>"
                '<a href="http://127.0.0.1:54321/receipt-confirm#yes" '
                'style="background:#185c37;color:#fff">Yes</a>'
                "</body></html>"
            ),
        ),
        PreparedEmail(
            to="johndoe2@example.com",
            subject="A little Secret Santa reminder",
            plain_body="Thank you for unwrapping your Secret Santa match!",
            html_body="<p>Thank you for unwrapping</p>",
        ),
        PreparedEmail(
            to="johndoe3@example.com",
            subject="Your Secret Santa Match",
            plain_body="You are Secret Santa for: Participant 4",
            html_body="<p><strong>Participant 4</strong></p>",
        ),
    )
    await sink.send_messages(messages)

    captured = sink.snapshot()
    assert captured[0].html_body == messages[2].html_body
    assert captured[1].category is DemoEmailCategory.UNWRAP_REMINDER
    rendered = controller.render_inbox(
        worker_state={
            "auto_process": False,
            "checked_at": "2026-12-20T10:00:00+00:00",
            "counts": {},
            "failed_recipients": [],
            "last_worker_error": None,
            "progress": {},
        }
    )
    headings = re.findall(r'<section class="category"><h2>(.*?) <span>', rendered)
    assert headings == ["Direct reveal", "Unwrap reminder", "PIN recovery"]
    assert (
        '<iframe sandbox="allow-top-navigation-by-user-activation" referrerpolicy="no-referrer"'
    ) in rendered
    assert "Content-Security-Policy" in rendered
    assert "target=&quot;_top&quot; rel=&quot;noopener noreferrer&quot;" in rendered
    assert "Worker paused" in rendered
    assert "Manual controls available" in rendered
    assert '"auto_process"' not in rendered
    assert "background:#e2efe7" in rendered
    assert "color:#292929" in rendered
    assert "&lt;HEAD&gt;&lt;meta http-equiv=&quot;Content-Security-Policy&quot;" in rendered
    duplicated = (
        "<p>Hi <strong>Participant 1</strong>,</p>"
        "<p>More content</p>"
        "<p>Hi <strong>Participant 1</strong>,</p>"
    )
    assert DemoEmailPlugin._sandbox_html(duplicated).count("Participant 1") == 1
    automatic = sink.render_inbox(
        csrf_token="demo-csrf",
        auto_process=True,
        worker_state={
            "auto_process": True,
            "checked_at": "2026-12-20T10:00:00+00:00",
            "counts": {},
            "failed_recipients": [],
            "last_worker_error": None,
            "progress": {},
        },
    )
    assert "Worker active" in automatic
    assert "Run worker pass" not in automatic
    assert '"auto_process"' not in automatic
    assert "[hidden]" in rendered
    assert "Spoiler: contains secret match &amp; delivery address" in rendered
    assert '<details class="message spoiler"' in rendered
    assert 'src="http' not in rendered
    assert "https://external.invalid" not in rendered.replace("&quot;", '"')
    filtered = controller.render_inbox(recipient="johndoe2@example.com")
    assert "<span>To: johndoe2@example.com</span>" in filtered
    assert "<span>To: johndoe1@example.com</span>" not in filtered
