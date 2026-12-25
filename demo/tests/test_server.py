"""End-to-end contracts for the outer demo ASGI application."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path

from fastapi.testclient import TestClient

from backend.constants import HEADER_CSP, SECURITY_RESPONSE_HEADERS
from demo.portal import KULHAD_BUTTON_SCRIPT, KULHAD_ORIGIN
from demo.server import create_demo_app
from demo.tests.helpers import write_portal


def _write_portal(root: Path) -> None:
    """Write the minimal complete portal fixture for server tests."""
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
        organizer_routes=("", "/setup", "/email", "/actions"),
    )


def test_demo_server_serves_real_portal_and_controls(tmp_path: Path) -> None:
    """One offline process serves the production API, exact shells and helper page."""
    root = tmp_path / "dist"
    _write_portal(root)
    app = create_demo_app(
        portal_root=root,
        port=54321,
        pbkdf2_iterations=1_000,
    )

    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        health = client.get("/health")
        assert health.status_code == HTTPStatus.OK
        public = client.get("/")
        assert public.status_code == HTTPStatus.OK
        assert public.text.startswith("<!doctype html>")
        assert KULHAD_BUTTON_SCRIPT in public.text
        assert client.head("/register").status_code == HTTPStatus.OK
        session = app.state.demo_session
        organizer = client.get(session.settings.admin_secret_path)
        assert KULHAD_BUTTON_SCRIPT in organizer.text
        assert '<meta name="organizer-root" content=' in organizer.text
        assert 'rel="modulepreload"' in organizer.text
        asset = client.get("/assets/app.js")
        assert asset.status_code == HTTPStatus.OK
        assert asset.headers["Cache-Control"] == "public, max-age=31536000, immutable"
        assert asset.headers["X-Content-Type-Options"] == "nosniff"
        assert client.get("/unknown-page").status_code == HTTPStatus.NOT_FOUND
        for header, value in SECURITY_RESPONSE_HEADERS.items():
            if header == HEADER_CSP:
                assert (
                    f"script-src 'self' 'unsafe-inline' {KULHAD_ORIGIN};" in public.headers[header]
                )
                assert f"img-src 'self' data: {KULHAD_ORIGIN};" in public.headers[header]
                assert f"frame-src {KULHAD_ORIGIN};" in public.headers[header]
            else:
                assert public.headers[header] == value
        assert KULHAD_ORIGIN not in SECURITY_RESPONSE_HEADERS[HEADER_CSP]

        controls = client.get("/__demo", follow_redirects=False)
        assert controls.status_code == HTTPStatus.OK
        assert KULHAD_BUTTON_SCRIPT in controls.text
        assert client.get("/__demo/", follow_redirects=False).status_code == HTTPStatus.NOT_FOUND
        assert "Participant passes" in controls.text
        assert "Organizer sign-in" in controls.text
        helper = client.get("/__demo/api/session")
        assert helper.status_code == HTTPStatus.OK
        payload = helper.json()
        assert len(payload["participant_passes"]) == 6
        assert set(payload["participant_passes"][0]) == {"giver_id", "name", "email", "pin"}
        assert all(
            set(participant) == {"giver_id", "name", "email", "pin"}
            for participant in payload["participant_passes"]
        )
        assert payload["participant_passes"][0]["email"] == "johndoe1@example.com"
        for secret_field in (
            "user_encrypted_blob",
            "fallback_encrypted_blob",
            "match_commitment_hash",
            "recipient_payload",
        ):
            assert secret_field not in helper.text

        portal_data = client.get("/api/").json()
        assert portal_data["draw_ready"] is True
        participant = payload["participant_passes"][0]
        unwrap = client.post(
            "/api/reveal",
            headers={
                "Origin": "http://127.0.0.1:54321",
                "X-Requested-With": "XMLHttpRequest",
            },
            data={"giver_id": participant["giver_id"], "pin": participant["pin"]},
        )
        assert unwrap.status_code == HTTPStatus.OK

        login = client.post(
            session.settings.admin_secret_path + "/api/",
            headers={
                "Origin": "http://127.0.0.1:54321",
                "X-Requested-With": "XMLHttpRequest",
            },
            data={
                "admin_pin": payload["organizer"]["pin"],
                "totp_code": payload["organizer"]["totp"],
            },
        )
        assert login.status_code == HTTPStatus.OK
        assert "set-cookie" in login.headers


def test_demo_control_writes_require_loopback_origin(tmp_path: Path) -> None:
    """Reset rejects foreign origins, non-loopback hosts and missing CSRF proof."""
    root = tmp_path / "dist"
    _write_portal(root)
    app = create_demo_app(portal_root=root, port=54321, pbkdf2_iterations=1_000)

    with TestClient(app, base_url="http://127.0.0.1:54321") as client:
        forbidden = client.post(
            "/__demo/reset",
            headers={"Origin": "https://external.invalid", "Host": "external.invalid"},
        )
        assert forbidden.status_code == HTTPStatus.FORBIDDEN

        missing = client.post(
            "/__demo/reset",
            headers={"Origin": "http://127.0.0.1:54321", "X-Requested-With": "XMLHttpRequest"},
        )
        assert missing.status_code == HTTPStatus.FORBIDDEN
