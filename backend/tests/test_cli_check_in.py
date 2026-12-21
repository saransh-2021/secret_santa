"""Focused CLI contracts for manual organizer check-in status updates."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import cli
from backend.constants import AdminCheckInState, CheckInPurpose
from backend.models.domain import EncryptedThankYouRecord
from backend.tests.test_admin_routes import _build_admin_env, _database


async def test_run_set_check_in_persists_tri_state(tmp_path: Path) -> None:
    """The reusable CLI command persists Yes, No, and Unanswered through the repository."""
    settings, repo, bundle = await _build_admin_env(tmp_path)

    yes = await cli.run_set_check_in(
        settings=settings,
        repository=repo,
        giver_id="p_001",
        purpose=CheckInPurpose.DISPATCH,
        status=AdminCheckInState.YES,
    )
    no = await cli.run_set_check_in(
        settings=settings,
        repository=repo,
        giver_id="p_001",
        purpose=CheckInPurpose.RECEIPT,
        status=AdminCheckInState.NO,
    )
    unanswered = await cli.run_set_check_in(
        settings=settings,
        repository=repo,
        giver_id="p_001",
        purpose=CheckInPurpose.DISPATCH,
        status=AdminCheckInState.UNANSWERED,
    )

    assert yes.dispatched is True
    assert no.received is False
    assert unanswered.dispatched is None
    assert unanswered.dispatched_at is None
    assert bundle.manifest.draw_id


async def test_cli_set_check_in_reports_safe_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Unknown participants and locked thank-you receipts return exit code 1 without PII."""
    settings, repo, bundle = await _build_admin_env(tmp_path)
    thank_you = EncryptedThankYouRecord(
        draw_id=bundle.manifest.draw_id,
        recipient_giver_id="p_001",
        created_at="2026-12-20T10:00:00+00:00",
    )
    await repo.record_positive_receipt_thank_you(
        "p_001",
        thank_you=thank_you,
        updated_at_iso=thank_you.created_at,
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "build_database", lambda _settings: _database(repo))

    unknown = await asyncio.to_thread(
        cli.main,
        [
            "set-check-in",
            "--giver-id",
            "p_missing",
            "--purpose",
            CheckInPurpose.DISPATCH,
            "--status",
            AdminCheckInState.YES,
        ],
    )
    locked = await asyncio.to_thread(
        cli.main,
        [
            "set-check-in",
            "--giver-id",
            "p_001",
            "--purpose",
            CheckInPurpose.RECEIPT,
            "--status",
            AdminCheckInState.NO,
        ],
    )

    assert unknown == 1
    assert locked == 1
    assert bundle.manifest.entries[0].giver_email not in caplog.text
