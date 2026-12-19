"""Contract tests for demo controls and atomic session replacement."""

from __future__ import annotations

import json
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock

import pyotp
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from backend.constants import ADMIN_SESSION_COOKIE_NAME
from demo.scenarios import register_scenario, unregister_scenario
from demo.scenarios.contract import ScenarioAction, ScenarioSpec, SeedContext
from demo.server import create_demo_app
from demo.session import DemoHelperCard, SessionHooks


def _write_portal(root: Path) -> None:
    """Write the minimal complete portal used by control tests."""
    (root / ".vite").mkdir(parents=True)
    (root / "assets").mkdir()
    page = "<!doctype html><html><head><title>Portal</title></head><body>Portal</body></html>"
    (root / "index.html").write_text(page, encoding="utf-8")
    (root / ".vite" / "manifest.json").write_text(
        json.dumps({"src/features/organizer/organizer.jsx": {"file": "assets/organizer.js"}}),
        encoding="utf-8",
    )
    (root / "assets" / "organizer.js").write_text("export {};", encoding="utf-8")
    (root / "routes.json").write_text(
        json.dumps(
            {
                "public": [
                    "/",
                    "/register",
                    "/forgot-pin",
                    "/resend-dispatch",
                    "/dispatch-confirm",
                    "/recover-pin",
                ],
                "organizer": ["", "/setup", "/actions", "/pairings", "/pairing-editor"],
            }
        ),
        encoding="utf-8",
    )


def _demo_app(
    tmp_path: Path,
    hooks: SessionHooks | None = None,
    *,
    scenario_id: str = "ready-to-unwrap",
) -> FastAPI:
    """Build a control-test app with optional hooks and a selected scenario."""
    portal = tmp_path / "dist"
    _write_portal(portal)
    return create_demo_app(
        portal_root=portal,
        port=54321,
        scenario_id=scenario_id,
        pbkdf2_iterations=1_000,
        hooks=hooks,
    )


def test_controls_render_grouped_scenarios_and_hook_card(tmp_path: Path) -> None:
    """The helper page owns scenario, credential and extension controls."""
    router = APIRouter()

    @router.get("/inbox")
    async def inbox() -> dict[str, str]:
        """Return an empty inbox payload for the extension hook contract."""
        return {"status": "empty"}

    hooks = SessionHooks(
        routers=(router,),
        cards=(DemoHelperCard(title="Demo inbox", body="0 messages"),),
    )
    app = _demo_app(tmp_path, hooks)

    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        page = client.get("/__demo/")
        assert page.status_code == HTTPStatus.OK
        assert "Ready to unwrap and dispatch" in page.text
        assert "Registration and setup" in page.text
        assert "Reveal Day" in page.text
        assert "Open participant portal: Copy a participant PIN" in page.text
        assert 'class="scenario-action"' not in page.text
        assert 'id="reset-progress"' in page.text
        assert 'role="progressbar"' in page.text
        assert "window.confirm(" not in page.text
        assert "Switching scenarios replaces all demo data" in page.text
        assert "Reset demo" in page.text
        assert "Demo inbox" in page.text
        assert page.text.count('target="_blank" rel="noopener noreferrer"') >= 3
        assert 'aria-label="Switch to dark mode"' in page.text
        assert page.text.index('<section class="reset-bar"') < page.text.index(
            '<section class="scenario-band"'
        )
        assert 'data-copy-target="organizer-pin"' in page.text
        assert 'data-copy-target="organizer-totp"' in page.text
        assert client.get("/__demo/inbox").json() == {"status": "empty"}
        helper = client.get("/__demo/api/session").json()
        assert helper["csrf_token"]
        assert len(helper["scenarios"]) == 17
        assert helper["scenario"]["id"] == "ready-to-unwrap"

        organizer_path = app.state.demo_session.settings.admin_secret_path
        login = client.post(
            f"{organizer_path}/api/",
            headers={"Origin": "http://127.0.0.1:54321", "X-Requested-With": "XMLHttpRequest"},
            data={
                "admin_pin": helper["organizer"]["pin"],
                "totp_code": helper["organizer"]["totp"],
            },
        )
        assert login.status_code == HTTPStatus.OK
        dashboard = client.get(f"{organizer_path}/api/").json()
        assert dashboard["board"] is True
        assert dashboard["editor"] is True
        assert dashboard["queue_enabled"] is True


def test_helper_reuses_pin_passes_for_unchanged_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live helper polling does not repeat six PBKDF2 decryptions every second."""
    app = _demo_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        context = app.state.demo_session.seed_context
        decrypt = AsyncMock(side_effect=context.participant_passes)
        monkeypatch.setattr(type(context), "participant_passes", decrypt)

        first = client.get("/__demo/api/session").json()
        second = client.get("/__demo/api/session").json()

    assert first["participant_passes"] == second["participant_passes"]
    assert decrypt.await_count == 1


def test_hook_card_text_is_escaped_on_control_page(tmp_path: Path) -> None:
    """Extension metadata remains plain text rather than executable control-page HTML."""
    hooks = SessionHooks(cards=(DemoHelperCard(title="<script>alert(1)</script>", body="A&B"),))
    app = _demo_app(tmp_path, hooks)

    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        page = client.get("/__demo/")

    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    assert "A&amp;B" in page.text


def test_spreadsheet_scenario_downloads_real_sample_workbook(tmp_path: Path) -> None:
    """The relevant starting point links to the production Excel template bytes."""
    app = _demo_app(tmp_path, scenario_id="spreadsheet-import")
    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        page = client.get("/__demo/")
        assert "/__demo/sample.xlsx" in page.text
        assert "Open organizer setup: Download the sample workbook" in page.text
        workbook = client.get("/__demo/sample.xlsx")
        assert workbook.status_code == HTTPStatus.OK
        assert workbook.headers["Content-Type"].endswith("spreadsheetml.sheet")
        assert workbook.content.startswith(b"PK")
        assert "attachment" in workbook.headers["Content-Disposition"]


def test_reset_rotates_session_and_rejects_old_claims(tmp_path: Path) -> None:
    """A confirmed reset atomically replaces keys, cookies, PINs and submission state."""
    app = _demo_app(tmp_path)
    base = "http://127.0.0.1:54321"

    with TestClient(app, base_url=base) as client:
        old = client.get("/__demo/api/session").json()
        old_session = app.state.demo_session
        old_path = old_session.settings.admin_secret_path
        old_participant = old["participant_passes"][0]
        old_cookie = client.cookies.get(ADMIN_SESSION_COOKIE_NAME)

        login = client.post(
            f"{old_path}/api/",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"admin_pin": old["organizer"]["pin"], "totp_code": old["organizer"]["totp"]},
        )
        assert login.status_code == HTTPStatus.OK
        old_cookie = login.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert old_cookie is not None
        setup = client.get(f"{old_path}/api/setup")
        assert setup.status_code == HTTPStatus.OK
        old_submission = setup.json()["submissions"]["/init-draw"]

        reset = client.post(
            "/__demo/reset",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"scenario_id": "registration-open", "csrf_token": old["csrf_token"]},
        )
        assert reset.status_code == HTTPStatus.OK
        assert reset.json()["scenario"]["id"] == "registration-open"
        new = client.get("/__demo/api/session").json()
        new_session = app.state.demo_session
        assert new_session is not old_session
        assert new_session.settings.admin_secret_path != old_path
        assert new["csrf_token"] != old["csrf_token"]
        assert new["organizer"]["pin"] != old["organizer"]["pin"]
        assert old["draw_id"] != new["draw_id"]
        assert old_session.database.is_closed

        forbidden = client.post(
            f"{new_session.settings.admin_secret_path}/api/init-draw",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"submission_id": old_submission},
        )
        assert forbidden.status_code == HTTPStatus.UNAUTHORIZED

        old_unwrap = client.post(
            "/api/reveal",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"giver_id": old_participant["giver_id"], "pin": old_participant["pin"]},
        )
        assert old_unwrap.status_code == HTTPStatus.NOT_FOUND

        new_login = client.post(
            f"{new_session.settings.admin_secret_path}/api/",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={
                "admin_pin": new["organizer"]["pin"],
                "totp_code": pyotp.TOTP(
                    new_session.settings.admin_mfa_secret.get_secret_value()
                ).now(),
            },
        )
        assert new_login.status_code == HTTPStatus.OK
        stale_submission = client.post(
            f"{new_session.settings.admin_secret_path}/api/init-draw",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"submission_id": old_submission},
        )
        assert stale_submission.status_code in {HTTPStatus.BAD_REQUEST, HTTPStatus.CONFLICT}


def test_reset_rejects_bad_origin_csrf_and_failed_preparation(tmp_path: Path) -> None:
    """Invalid requests and seed failure preserve the active session and its data."""
    app = _demo_app(tmp_path)
    base = "http://127.0.0.1:54321"

    async def fail(_context: SeedContext) -> None:
        """Raise a deterministic scenario preparation error."""
        raise RuntimeError("setup failed")

    failing = ScenarioSpec(
        scenario_id="failing-extension",
        title="Failing extension",
        group="Feature extensions",
        summary="Preparation fails intentionally.",
        try_text="Confirm the current session stays active.",
        action=ScenarioAction(label="Try", path="/"),
        seed=fail,
    )
    register_scenario(failing)
    try:
        with TestClient(app, base_url=base) as client:
            before = client.get("/__demo/api/session").json()
            current = app.state.demo_session
            wrong_origin = client.post(
                "/__demo/reset",
                headers={
                    "Origin": "https://external.invalid",
                    "X-Requested-With": "XMLHttpRequest",
                },
                data={"scenario_id": "start-empty", "csrf_token": before["csrf_token"]},
            )
            assert wrong_origin.status_code == HTTPStatus.FORBIDDEN
            wrong_token = client.post(
                "/__demo/reset",
                headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
                data={"scenario_id": "start-empty", "csrf_token": "wrong"},
            )
            assert wrong_token.status_code == HTTPStatus.FORBIDDEN
            failed = client.post(
                "/__demo/reset",
                headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
                data={
                    "scenario_id": failing.scenario_id,
                    "csrf_token": before["csrf_token"],
                },
            )
            assert failed.status_code == HTTPStatus.SERVICE_UNAVAILABLE
            assert "setup failed" not in failed.text
            after = client.get("/__demo/api/session").json()
            assert app.state.demo_session is current
            assert after["csrf_token"] == before["csrf_token"]
            assert after["scenario"] == before["scenario"]
            assert after["participant_passes"] == before["participant_passes"]
            assert not current.database.is_closed
    finally:
        unregister_scenario(failing.scenario_id)
