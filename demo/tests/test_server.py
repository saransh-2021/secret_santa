"""End-to-end contracts for the outer demo ASGI application."""

from __future__ import annotations

import json
from http import HTTPStatus
from pathlib import Path

from fastapi.testclient import TestClient

from backend.constants import SECURITY_RESPONSE_HEADERS
from demo.server import create_demo_app


def _write_portal(root: Path) -> None:
    """Write the minimal complete portal fixture for server tests."""
    (root / ".vite").mkdir(parents=True)
    (root / "assets").mkdir()
    (root / "index.html").write_text(
        "<!doctype html><html><head><title>Portal</title></head><body>Portal</body></html>",
        encoding="utf-8",
    )
    (root / "assets" / "app.js").write_text("export {};", encoding="utf-8")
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
                "organizer": ["", "/setup", "/actions"],
            }
        ),
        encoding="utf-8",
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
        assert client.head("/register").status_code == HTTPStatus.OK
        session = app.state.demo_session
        organizer = client.get(session.settings.admin_secret_path)
        assert '<meta name="organizer-root" content=' in organizer.text
        assert 'rel="modulepreload"' in organizer.text
        asset = client.get("/assets/app.js")
        assert asset.status_code == HTTPStatus.OK
        assert asset.headers["Cache-Control"] == "public, max-age=31536000, immutable"
        assert asset.headers["X-Content-Type-Options"] == "nosniff"
        assert client.get("/unknown-page").status_code == HTTPStatus.NOT_FOUND
        for header, value in SECURITY_RESPONSE_HEADERS.items():
            assert public.headers[header] == value

        controls = client.get("/__demo/")
        assert controls.status_code == HTTPStatus.OK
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
    """A future reset endpoint cannot be called cross-origin or by a non-loopback Host."""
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
