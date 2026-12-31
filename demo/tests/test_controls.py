"""Contract tests for demo controls and atomic session replacement."""

from __future__ import annotations

from dataclasses import replace
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

if TYPE_CHECKING:
    from demo.session import SessionHooks

import pyotp
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from backend.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
    EmailCampaignKind,
    EmailDeliveryMode,
)
from demo.constants import DEMO_SESSION_API_PATH, ScenarioCatalog
from demo.tests.helpers import write_portal


def _write_portal(root: Path, *, include_brand_logo: bool = False) -> None:
    """Write the minimal complete portal used by control tests."""
    write_portal(
        root,
        public_routes=(
            "/",
            "/register",
            "/forgot-pin",
            "/resend-dispatch",
            "/dispatch-confirm",
            "/recover-pin",
        ),
        organizer_routes=(
            "",
            "/activity",
            "/setup",
            "/email",
            "/actions",
            "/pairings",
            "/pairing-editor",
            "/users",
        ),
        include_brand_logo=include_brand_logo,
    )


def _demo_app(
    tmp_path: Path,
    hooks: SessionHooks | None = None,
    *,
    scenario_id: str = "ready-to-unwrap",
    scenario_catalog: ScenarioCatalog = ScenarioCatalog.DEVELOPER,
    include_brand_logo: bool = False,
) -> FastAPI:
    """Build a control-test app with optional hooks and a selected scenario."""
    from demo.server import create_demo_app

    portal = tmp_path / "dist"
    _write_portal(portal, include_brand_logo=include_brand_logo)
    return create_demo_app(
        portal_root=portal,
        port=54321,
        scenario_id=scenario_id,
        scenario_catalog=scenario_catalog,
        pbkdf2_iterations=1_000,
        hooks=hooks,
    )


def test_scenario_catalogs_are_visible_only_to_the_selected_runtime(tmp_path: Path) -> None:
    """Client mode exposes 15 scenarios; developer mode exposes all 36."""
    from demo.server import create_demo_app

    for catalog, expected in (
        (ScenarioCatalog.CLIENT, 15),
        (ScenarioCatalog.DEVELOPER, 36),
    ):
        portal = tmp_path / catalog.value / "dist"
        _write_portal(portal)
        app = create_demo_app(
            portal_root=portal,
            port=54321,
            scenario_catalog=catalog,
            pbkdf2_iterations=1_000,
        )
        with TestClient(app, base_url="http://127.0.0.1:54321") as client:
            assert len(client.get("/__demo/api/scenarios").json()) == expected
            assert len(client.get("/__demo/api/session").json()["scenarios"]) == expected


def test_client_catalog_rejects_hidden_scenario_reset(tmp_path: Path) -> None:
    """A compact demo cannot select an implementation-only scenario by posting its ID."""
    app = _demo_app(tmp_path, scenario_catalog=ScenarioCatalog.CLIENT)
    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        before = client.get("/__demo/api/session").json()
        reset = client.post(
            "/__demo/reset",
            headers={
                "Origin": "http://127.0.0.1:54321",
                "X-Requested-With": "XMLHttpRequest",
            },
            data={
                "scenario_id": "queue-pending-worker-pass",
                "csrf_token": before["csrf_token"],
            },
        )
        assert reset.status_code == HTTPStatus.BAD_REQUEST
        assert client.get("/__demo/api/session").json()["scenario"] == before["scenario"]


def test_developer_catalog_allows_hidden_scenario_reset(tmp_path: Path) -> None:
    """A source-checkout developer demo can select any registered implementation state."""
    app = _demo_app(tmp_path, scenario_catalog=ScenarioCatalog.DEVELOPER)
    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        before = client.get("/__demo/api/session").json()
        reset = client.post(
            "/__demo/reset",
            headers={
                "Origin": "http://127.0.0.1:54321",
                "X-Requested-With": "XMLHttpRequest",
            },
            data={
                "scenario_id": "queue-pending-worker-pass",
                "csrf_token": before["csrf_token"],
            },
        )
        assert reset.status_code == HTTPStatus.OK
        assert client.get("/__demo/api/session").json()["scenario"]["id"] == (
            "queue-pending-worker-pass"
        )


def test_controls_render_and_serve_built_brand_logo(tmp_path: Path) -> None:
    """The control page uses and serves the validated built brand SVG."""
    app = _demo_app(tmp_path, include_brand_logo=True)

    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        page = client.get("/__demo")
        asset = client.get("/assets/secret-santa-a1.svg")

    assert page.status_code == HTTPStatus.OK
    assert '<img class="brand-mark-logo" src="/assets/secret-santa-a1.svg" alt="">' in page.text
    assert '<link rel="icon" type="image/svg+xml" href="/assets/secret-santa-a1.svg">' in page.text
    assert asset.status_code == HTTPStatus.OK


def test_controls_render_brand_fallback_without_logo(tmp_path: Path) -> None:
    """The control page keeps its text mark and omits a favicon without a logo."""
    app = _demo_app(tmp_path)

    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        page = client.get("/__demo")

    assert page.status_code == HTTPStatus.OK
    assert '<span class="brand-mark" aria-hidden="true">SS</span>' in page.text
    assert '<link rel="icon"' not in page.text


def test_controls_render_grouped_scenarios_and_hook_card(tmp_path: Path) -> None:
    """The helper page owns scenario, credential and extension controls."""
    router = APIRouter()

    @router.get("/extension-inbox")
    async def inbox() -> dict[str, str]:
        """Return an extension payload without replacing the built-in demo inbox."""
        return {"status": "empty"}

    from demo.session import DemoHelperCard, SessionHooks

    hooks = SessionHooks(
        routers=(router,),
        cards=(DemoHelperCard(title="Demo inbox", body="0 messages"),),
    )
    app = _demo_app(tmp_path, hooks, scenario_catalog=ScenarioCatalog.CLIENT)

    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        page = client.get("/__demo")
        assert page.status_code == HTTPStatus.OK
        assert "Unwrap your gift and confirm delivery" in page.text
        assert "1. Registration &amp; import" in page.text
        assert "9. Event close &amp; Reveal Day" in page.text
        assert "Open participant portal: Copy a participant PIN" in page.text
        assert "johndoe1@example.com" in page.text
        assert 'id="scenario-action"' in page.text
        assert 'href="/"' in page.text
        assert 'id="participant-portal-action"' not in page.text
        assert 'id="tour-replay"' in page.text
        assert 'id="tour-overlay"' in page.text
        assert "secret-santa-demo-tour-complete" in page.text
        assert 'id="reset-progress"' in page.text
        assert 'role="progressbar"' in page.text
        assert "window.confirm(" not in page.text
        assert "Switching scenarios replaces all demo data" in page.text
        assert "Reset demo" in page.text
        assert "Demo inbox" in page.text
        assert (
            '<span class="action-label">Demo inbox <span id="email-count">(0)</span></span>'
            in page.text
        )
        assert 'aria-label="Copy PIN for Participant 1"' in page.text
        assert 'aria-label="Copy organizer PIN"' in page.text
        assert 'aria-label="Copy authenticator code"' in page.text
        assert page.text.count('<svg class="copy-icon"') == 9
        assert ">Copy PIN<" not in page.text
        assert ">Copy<" not in page.text
        assert 'href="/__demo/inbox"' in page.text
        assert page.text.count('target="_blank" rel="noopener noreferrer"') == 4
        assert 'aria-label="Switch to dark mode"' in page.text
        assert page.text.count('class="theme-icon"') == 2
        assert 'aria-label="Replay demo tour"' in page.text
        assert '<button class="tour-replay"' in page.text
        assert 'class="header-link"' not in page.text
        assert 'class="credential"' in page.text
        assert page.text.index('<section class="reset-bar"') < page.text.index(
            '<section class="scenario-band"'
        )
        assert 'data-copy-target="organizer-pin"' in page.text
        assert 'data-copy-target="organizer-totp"' in page.text
        assert client.get("/__demo/extension-inbox").json() == {"status": "empty"}
        empty_inbox = client.get("/__demo/inbox")
        assert empty_inbox.status_code == HTTPStatus.OK
        assert "No demo email yet" in empty_inbox.text
        helper = client.get("/__demo/api/session").json()
        assert helper["csrf_token"]
        assert len(helper["scenarios"]) == 15
        assert helper["scenario"]["id"] == "ready-to-unwrap"
        assert helper["email_count"] == 0
        assert helper["organizer"]["username"] == app.state.demo_session.settings.admin_username
        assert 'id="organizer-username"' in page.text

        organizer_path = app.state.demo_session.settings.admin_secret_path
        login = client.post(
            f"{organizer_path}/api/",
            headers={"Origin": "http://127.0.0.1:54321", "X-Requested-With": "XMLHttpRequest"},
            data={
                "username": helper["organizer"]["username"],
                "admin_pin": helper["organizer"]["pin"],
                "totp_code": helper["organizer"]["totp"],
            },
        )
        assert login.status_code == HTTPStatus.OK
        dashboard = client.get(f"{organizer_path}/api/").json()
        assert "board" not in dashboard
        assert "editor" not in dashboard
        assert dashboard["queue_enabled"] is True

        resend = client.post(
            "/api/resend-dispatch",
            headers={"Origin": "http://127.0.0.1:54321", "X-Requested-With": "XMLHttpRequest"},
            data={"email": "johndoe1@example.com"},
        )
        assert resend.status_code == HTTPStatus.ACCEPTED
        inbox_page = client.get("/__demo/inbox")
        assert "Have you dispatched your gift?" in inbox_page.text
        assert client.get("/__demo/api/session").json()["email_count"] == 1
        session = app.state.demo_session
        assert "email" not in session.__dict__
        assert session.hooks.mail is not None


def test_scenario_primary_action_resolves_public_organizer_and_demo_paths(tmp_path: Path) -> None:
    """Resolve each scenario action to its public, organizer or demo route."""
    cases = (
        ("registration-open", "/register"),
        ("draw-ready", "{organizer}/email"),
        ("invitation-emails-delivered", "/__demo/inbox"),
        ("all-gifts-sent", "{organizer}"),
    )
    for index, (scenario_id, expected) in enumerate(cases):
        app = _demo_app(tmp_path / str(index), scenario_id=scenario_id)
        with TestClient(app, base_url="http://127.0.0.1:54321") as client:
            page = client.get("/__demo")
            organizer_path = app.state.demo_session.settings.admin_secret_path
            resolved = expected.format(organizer=organizer_path)
            assert f'id="scenario-action" href="{resolved}"' in page.text
            participant_visible = resolved != "/"
            organizer_visible = not (
                resolved == organizer_path or resolved.startswith(f"{organizer_path}/")
            )
            inbox_visible = resolved != "/__demo/inbox"
            assert ('id="participant-portal-action"' in page.text) is participant_visible
            assert ('id="organizer-portal-action"' in page.text) is organizer_visible
            assert ('id="demo-inbox-action"' in page.text) is inbox_visible
            payload = client.get("/__demo/api/session").json()
            assert payload["scenario_action_path"] == resolved


def test_highlighted_participant_passes_render_without_spoilers(tmp_path: Path) -> None:
    """Highlight metadata adds a neutral badge without exposing pairings."""
    from demo.scenarios import get_scenario, register_scenario, unregister_scenario

    base = get_scenario("ready-to-unwrap")
    highlighted = replace(
        base,
        scenario_id="highlighted-pass-contract",
        title="Highlighted pass contract",
        highlighted_giver_ids=("p_001",),
    )
    register_scenario(highlighted)
    try:
        app = _demo_app(tmp_path, scenario_id=highlighted.scenario_id)
        with TestClient(app, base_url="http://127.0.0.1:54321") as client:
            page = client.get("/__demo")
            payload = client.get("/__demo/api/session").json()
        badge = '<span class="pass-highlight">Ready to try</span>'
        assert badge in page.text
        assert page.text.count(badge) == 1
        assert payload["scenario"]["highlighted_giver_ids"] == ["p_001"]
        assert "pairing_for_giver" not in page.text
    finally:
        unregister_scenario(highlighted.scenario_id)


def test_demo_passes_appear_after_organizer_creates_draw(tmp_path: Path) -> None:
    """The live helper payload replaces an empty pass list after setup completes."""
    app = _demo_app(tmp_path, scenario_id="registration-closed")
    base = "http://127.0.0.1:54321"
    with TestClient(app, base_url=base) as client:
        before = client.get("/__demo/api/session").json()
        assert before["participant_passes"] == []
        organizer_path = app.state.demo_session.settings.admin_secret_path
        login = client.post(
            f"{organizer_path}/api/",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={
                "username": before["organizer"]["username"],
                "admin_pin": before["organizer"]["pin"],
                "totp_code": before["organizer"]["totp"],
            },
        )
        assert login.status_code == HTTPStatus.OK
        setup = client.get(f"{organizer_path}/api/setup").json()
        created = client.post(
            f"{organizer_path}/api/init-draw-from-registrations",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"submission_id": setup["submissions"]["/init-draw-from-registrations"]},
        )
        assert created.status_code == HTTPStatus.OK
        after = client.get("/__demo/api/session").json()
    assert len(after["participant_passes"]) == 6


def test_demo_admin_manual_check_in_accepts_all_status_values(tmp_path: Path) -> None:
    """The demo organizer route supports offline Yes, No, and Unanswered updates."""
    app = _demo_app(tmp_path, scenario_id="draw-ready")
    base = "http://127.0.0.1:54321"
    with TestClient(app, base_url=base) as client:
        helper = client.get("/__demo/api/session").json()
        organizer_path = app.state.demo_session.settings.admin_secret_path
        login = client.post(
            f"{organizer_path}/api/",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={
                "username": helper["organizer"]["username"],
                "admin_pin": helper["organizer"]["pin"],
                "totp_code": helper["organizer"]["totp"],
            },
        )
        assert login.status_code == HTTPStatus.OK
        for index, status in enumerate(("yes", "no", "unanswered")):
            actions = client.get(f"{organizer_path}/api/actions").json()
            updated = client.post(
                f"{organizer_path}/api{ADMIN_SUBROUTE_CHECK_IN_STATUS}",
                headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
                data={
                    "draw_id": actions["draw_id"],
                    "giver_id": "p_001",
                    "purpose": "dispatch" if index < 2 else "receipt",
                    "status_value": status,
                    "return_to": "activity",
                    "submission_id": actions["submissions"][ADMIN_SUBROUTE_CHECK_IN_STATUS],
                },
            )
            assert updated.status_code == HTTPStatus.OK
        activity = client.get(f"{organizer_path}/api/activity").json()
        assert activity["entries"][0]["dispatched"] is False
        assert activity["entries"][0]["received"] is None


def test_demo_admin_campaign_sends_to_local_inbox(tmp_path: Path) -> None:
    """Organizer email actions use the injected demo provider and capture one batch."""
    app = _demo_app(tmp_path, scenario_id="draw-ready")
    base = "http://127.0.0.1:54321"
    with TestClient(app, base_url=base) as client:
        helper = client.get("/__demo/api/session").json()
        organizer_path = app.state.demo_session.settings.admin_secret_path
        login = client.post(
            f"{organizer_path}/api/",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={
                "username": helper["organizer"]["username"],
                "admin_pin": helper["organizer"]["pin"],
                "totp_code": helper["organizer"]["totp"],
            },
        )
        assert login.status_code == HTTPStatus.OK
        email_page = client.get(f"{organizer_path}/api/email").json()
        assert email_page["email_provider"] == "email_queue"
        assert email_page["delivery_mode"] == EmailDeliveryMode.QUEUE
        sent = client.post(
            f"{organizer_path}/api/email-action",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={
                "email_kind": EmailCampaignKind.INVITES,
                "delivery_mode": EmailDeliveryMode.QUEUE,
                "submission_id": email_page["submissions"]["/email-action"],
            },
        )
        assert sent.status_code == HTTPStatus.OK
        assert client.get("/__demo/api/session").json()["email_count"] == 6
        assert "Your Private Reveal PIN" in client.get("/__demo/inbox").text


def test_worker_controls_require_csrf_and_process_only_when_requested(tmp_path: Path) -> None:
    """Paused sessions retain queued mail until a same-origin CSRF-bound worker pass."""
    app = _demo_app(tmp_path, scenario_id="pin-recovery-email-ready")
    base = "http://127.0.0.1:54321"
    with TestClient(app, base_url=base) as client:
        session = app.state.demo_session
        mail = session.hooks.mail
        assert mail is not None
        mail.set_auto_process(False)
        helper = client.get("/__demo/api/session").json()

        queued = client.post(
            "/api/forgot-pin",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"email": "johndoe1@example.com"},
        )
        assert queued.status_code == HTTPStatus.ACCEPTED
        assert client.get("/__demo/api/session").json()["email_count"] == 0
        forbidden = client.post(
            "/__demo/inbox/process",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"operation": "run", "csrf_token": "wrong"},
        )
        assert forbidden.status_code == HTTPStatus.FORBIDDEN
        processed = client.post(
            "/__demo/inbox/process",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"operation": "run", "csrf_token": helper["csrf_token"]},
        )
        assert processed.status_code == HTTPStatus.OK
        assert processed.json()["sent"] == 1
        assert client.get("/__demo/api/session").json()["email_count"] == 1
        worker = client.get("/__demo/inbox/worker").json()
        assert worker["auto_process"] is False
        assert worker["counts"]["pin"]["sent"] == 1


def test_demo_email_scenarios_use_production_recovery_routes(tmp_path: Path) -> None:
    """PIN, receipt and combined check-in mail flows reach the local inbox."""
    pin_app = _demo_app(tmp_path, scenario_id="pin-recovery-email-ready")
    with TestClient(pin_app, base_url="http://127.0.0.1:54321") as client:
        sent = client.post(
            "/api/forgot-pin",
            headers={"Origin": "http://127.0.0.1:54321", "X-Requested-With": "XMLHttpRequest"},
            data={"email": "johndoe1@example.com"},
        )
        assert sent.status_code == HTTPStatus.ACCEPTED
        assert "Recover your private PIN" in client.get("/__demo/inbox").text

    receipt_app = _demo_app(tmp_path / "receipt", scenario_id="receipt-emails-delivered")
    with TestClient(receipt_app, base_url="http://127.0.0.1:54321") as client:
        helper = client.get("/__demo/api/session").json()
        assert helper["email_count"] == 6
        assert helper["scenario"]["inbox_mode"] == "preloaded"
        assert helper["scenario"]["inbox_categories"] == ["Receipt check-in"]
        inbox_page = client.get("/__demo/inbox")
        assert "Receipt emails received" in inbox_page.text
        assert "Receipt check-in" in inbox_page.text
        assert "Have you received your gift?" in inbox_page.text
        assert "/check-in-confirm#" in inbox_page.text

    organizer_app = _demo_app(tmp_path / "organizer-send", scenario_id="receipt-request-ready")
    with TestClient(organizer_app, base_url="http://127.0.0.1:54321") as client:
        helper = client.get("/__demo/api/session").json()
        assert helper["email_count"] == 0
        assert helper["scenario"]["inbox_mode"] == "organizer"
        inbox_page = client.get("/__demo/inbox")
        assert "Open Organizer Email to send" in inbox_page.text

    request_app = _demo_app(
        tmp_path / "participant-request", scenario_id="pin-recovery-email-ready"
    )
    with TestClient(request_app, base_url="http://127.0.0.1:54321") as client:
        helper = client.get("/__demo/api/session").json()
        assert helper["email_count"] == 0
        assert helper["scenario"]["inbox_mode"] == "participant"
        inbox_page = client.get("/__demo/inbox")
        assert "Open the participant portal and request" in inbox_page.text

    combined_app = _demo_app(tmp_path / "combined", scenario_id="combined-check-in-ready")
    with TestClient(combined_app, base_url="http://127.0.0.1:54321") as client:
        helper = client.get("/__demo/api/session").json()
        assert helper["email_count"] == 1
        assert helper["scenario"]["inbox_mode"] == "preloaded"
        assert helper["scenario"]["inbox_categories"] == ["Combined check-in"]
        inbox_page = client.get("/__demo/inbox")
        assert "Combined check-in email received" in inbox_page.text
        assert "Open updates: Gift dispatch, Gift receipt." in inbox_page.text
        assert inbox_page.text.count("Open updates: Gift dispatch, Gift receipt.") == 1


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
    from demo.session import DemoHelperCard, SessionHooks

    hooks = SessionHooks(cards=(DemoHelperCard(title="<script>alert(1)</script>", body="A&B"),))
    app = _demo_app(tmp_path, hooks)

    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        page = client.get("/__demo")

    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    assert "A&amp;B" in page.text


def test_spreadsheet_scenario_downloads_real_sample_workbook(tmp_path: Path) -> None:
    """The relevant starting point links to the production Excel template bytes."""
    app = _demo_app(tmp_path, scenario_id="spreadsheet-import")
    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        page = client.get("/__demo")
        assert "/__demo/sample.xlsx" in page.text
        assert "Open organizer setup: Download the sample workbook" in page.text
        workbook = client.get("/__demo/sample.xlsx")
        assert workbook.status_code == HTTPStatus.OK
        assert workbook.headers["Content-Type"].endswith("spreadsheetml.sheet")
        assert workbook.content.startswith(b"PK")
        assert "attachment" in workbook.headers["Content-Disposition"]


def test_reset_rotates_session_and_rejects_old_claims(tmp_path: Path) -> None:
    """Reset replaces session credentials and draw, closes old state and rejects old claims."""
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
            data={
                "username": old["organizer"]["username"],
                "admin_pin": old["organizer"]["pin"],
                "totp_code": old["organizer"]["totp"],
            },
        )
        assert login.status_code == HTTPStatus.OK
        old_cookie = login.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert old_cookie is not None
        setup = client.get(f"{old_path}/api/setup")
        assert setup.status_code == HTTPStatus.OK
        old_submission = setup.json()["submissions"]["/init-draw"]
        resend = client.post(
            "/api/resend-dispatch",
            headers={"Origin": base, "X-Requested-With": "XMLHttpRequest"},
            data={"email": "johndoe1@example.com"},
        )
        assert resend.status_code == HTTPStatus.ACCEPTED
        assert client.get("/__demo/api/session").json()["email_count"] == 1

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
        assert client.get("/__demo/api/session").json()["email_count"] == 0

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
                "username": new["organizer"]["username"],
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


def test_control_html_polls_live_session_every_1000_ms() -> None:
    """The control page refreshes helper credentials and state once per second."""
    control_html = (Path(__file__).resolve().parents[1] / "web" / "control.html").read_text(
        encoding="utf-8"
    )
    assert "fetch('__DEMO_SESSION_API_PATH__'" in control_html

    rendered_html = control_html.replace("__DEMO_SESSION_API_PATH__", DEMO_SESSION_API_PATH)
    assert f"fetch('{DEMO_SESSION_API_PATH}'" in rendered_html
    assert "setInterval(async () => {" in rendered_html
    assert "}, 1000);" in rendered_html


def test_reset_rejects_bad_origin_csrf_and_failed_preparation(tmp_path: Path) -> None:
    """Invalid requests and seed failure preserve the active session and its data."""
    from demo.scenarios import register_scenario, unregister_scenario
    from demo.scenarios.contract import ScenarioAction, ScenarioSpec, SeedContext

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
