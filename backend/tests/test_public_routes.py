"""TDD tests for FastAPI SSR participant portal, rate limiting, and security headers."""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx
import pytest
from itsdangerous import TimestampSigner, URLSafeTimedSerializer
from pydantic import SecretStr

import cli
from backend.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    HEADER_CACHE_CONTROL,
    HEADER_CSP,
    HEADER_REFERRER_POLICY,
    HEADER_X_CONTENT_TYPE_OPTIONS,
    HEADER_X_FRAME_OPTIONS,
    RECOVERY_POLL_SECONDS,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_FORGOT_PIN,
    ROUTE_RESEND_DISPATCH,
    AppEnv,
    DispatchAnswer,
    OrganizerCommand,
    ParticipantStatus,
    RecoveryKind,
)
from backend.main import create_app
from backend.models.domain import DrawManifest, EncryptedEntry, ParticipantInput
from backend.repositories.gist_store import (
    GitHubGistRepository,
    ManifestStorageError,
)
from backend.repositories.recovery_queue import RecoveryQueue
from backend.security.dispatch_email import create_dispatch_email_link
from backend.security.mfa import create_dispatch_token, parse_dispatch_token, verify_dispatch_token
from backend.services import mailer
from backend.services.matcher import DrawGenerationBundle, generate_verified_draw
from backend.settings import AppSettings
from backend.tests.conftest import MockGistBackend


def _sample_participants() -> list[ParticipantInput]:
    return [
        ParticipantInput(
            giver_id="p_001",
            name="johndoe",
            email="johndoe@example.com",
            address="101 Maple Street, Apt 3B",
            phone="9876543210",
            interests="Mechanical keyboards, dark roast coffee",
            please_avoid="Scented candles",
        ),
        ParticipantInput(
            giver_id="p_002",
            name="janedoe",
            email="janedoe@example.com",
            address="202 Cedar Avenue, Floor 5",
            phone="9876543211",
            interests="Watercolor sketchbooks",
            please_avoid="",
        ),
        ParticipantInput(
            giver_id="p_003",
            name="alexroe",
            email="alexroe@example.com",
            address="303 Pine Boulevard",
            phone="9876543212",
            interests="",
            please_avoid="Peanuts",
        ),
    ]


async def _setup_draw(
    _tmp_path: Path,
    participants: list[ParticipantInput] | None = None,
) -> tuple[AppSettings, GitHubGistRepository, DrawGenerationBundle, MockGistBackend]:
    sim = MockGistBackend()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=sim.gist_id,
        master_encryption_key=SecretStr("m" * 40),
        deterministic_seed=99,
    )
    bundle = generate_verified_draw(
        participants or _sample_participants(),
        settings,
        pbkdf2_iterations=1_000,
    )
    repo = sim.make_repo(master_key="m" * 40)
    await repo.initialize_manifest(bundle.manifest)
    return settings, repo, bundle, sim


def _email_token(settings: AppSettings, manifest: DrawManifest, answer: DispatchAnswer) -> str:
    link = create_dispatch_email_link(
        settings=settings, draw_id=manifest.draw_id, giver_id="p_001", answer=answer
    )
    return urlsplit(link).fragment


@pytest.mark.parametrize(
    ("answer", "label"),
    [(DispatchAnswer.YES, "Confirm Dispatch"), (DispatchAnswer.NO, "Confirm Not Yet")],
)
async def test_email_preview_never_records_an_answer(
    tmp_path: Path, answer: DispatchAnswer, label: str
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    original = bundle.manifest.model_copy(deep=True)
    token = _email_token(settings, original, answer)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        page = await client.get(ROUTE_DISPATCH_EMAIL)
        assert page.status_code == HTTPStatus.OK
        assert "location.hash" in page.text
        assert 'name="confirm"' not in page.text
        preview = await client.post(ROUTE_DISPATCH_EMAIL, data={"dispatch_token": token})
        assert preview.status_code == HTTPStatus.OK
        assert label in preview.text
        assert 'name="confirm"' in preview.text
        assert 'name="pin"' not in preview.text
        assert not any(entry.giver_name in preview.text for entry in original.entries)
        invalid = await client.post(ROUTE_DISPATCH_EMAIL, data={"dispatch_token": "invalid"})
        assert invalid.status_code == HTTPStatus.FORBIDDEN
        assert 'name="confirm"' not in invalid.text
    assert await repo.fetch_manifest() == original


async def test_email_expiry_between_preview_and_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    token = _email_token(settings, bundle.manifest, DispatchAnswer.YES)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        data = {"dispatch_token": token}
        preview = await client.post(ROUTE_DISPATCH_EMAIL, data=data)
        assert preview.status_code == HTTPStatus.OK
        now += settings.dispatch_email_max_age_seconds + 1
        result = await client.post(ROUTE_DISPATCH_EMAIL, data={**data, "confirm": "1"})
        assert result.status_code == HTTPStatus.FORBIDDEN
        assert token not in result.text
        assert "expired" in result.text
        assert "Open Secret Santa Portal" in result.text
    assert await repo.fetch_manifest() == bundle.manifest


def _mock_relay(settings: AppSettings, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    settings.google_script_webhook_url = "https://script.google.com/macros/s/example/exec"
    settings.google_script_secret = SecretStr(secrets.token_urlsafe())
    settings.test_safe_recipient_override = ""
    settings.portal_base_url = "https://example.com"
    relay = AsyncMock(return_value=1)
    monkeypatch.setattr(mailer, "dispatch_messages_via_google_script", relay)
    return relay


async def test_portal_dispatch_resend_requires_individual_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    first, second, _ = bundle.manifest.entries
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        home = await client.get("/")
        assert "Resend Dispatch Email" in home.text
        route = ROUTE_RESEND_DISPATCH
        assert f'href="{route}"' in home.text
        assert 'name="email"' in (await client.get(route)).text
        data = {"email": first.giver_email.upper()}
        before = await client.post(route, data=data)
        assert before.status_code == HTTPStatus.ACCEPTED
        relay.assert_not_awaited()
        await repo.mark_dispatch_requested(
            draw_id=bundle.manifest.draw_id,
            giver_ids=(first.giver_id,),
            arrival_date_label="Dec 21st",
        )
        original = await repo.fetch_manifest()
        for address in (second.giver_email, "unknown@example.com", data["email"], data["email"]):
            result = await client.post(route, data={"email": address})
            assert result.status_code == before.status_code
            assert result.text == before.text
        relay.assert_awaited_once()
        assert relay.await_args is not None
        (message,) = relay.await_args.args[0]
        assert message.to == first.giver_email
        assert "Dec 21st" in message.plain_body
        assert message.html_body.count(f"{ROUTE_DISPATCH_EMAIL}#") == 2
        assert await repo.fetch_manifest() == original


def _enable_outlook(
    settings: AppSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncMock:
    settings.google_script_webhook_url = ""
    settings.portal_base_url = "https://example.com"
    settings.test_safe_recipient_override = ""
    settings.database_url = SecretStr(f"sqlite:///{(tmp_path / 'mail.db').as_posix()}")
    settings.outlook_recovery_enabled = True
    outlook = AsyncMock(return_value=1)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "dispatch_messages_via_outlook", outlook)
    return outlook


async def test_outlook_requests_survive_restart_and_redeem_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    outlook = _enable_outlook(settings, tmp_path, monkeypatch)
    entry = bundle.manifest.entries[0]
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id, giver_ids=(entry.giver_id,), arrival_date_label="Dec 21st"
    )
    await repo.flush()
    original = await repo.fetch_manifest()
    monkeypatch.setattr(cli, "build_manifest_repository", lambda config: repo)

    def portal() -> httpx.AsyncClient:
        app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    for _ in range(2):
        async with portal() as client:
            for route in (ROUTE_FORGOT_PIN, ROUTE_RESEND_DISPATCH):
                result = await client.post(route, data={"email": entry.giver_email})
                assert result.status_code == HTTPStatus.ACCEPTED
                assert "queued" in result.text
                unknown = await client.post(route, data={"email": "unknown@example.com"})
                assert unknown.text == result.text
    relay.assert_not_awaited()
    outlook.assert_not_awaited()
    command = [OrganizerCommand.PROCESS_EMAIL_REQUESTS, "--outlook-send"]
    assert await asyncio.to_thread(cli.main, command) == 0
    assert await asyncio.to_thread(cli.main, command) == 0
    assert outlook.await_count == 2
    messages = [call.args[0][0] for call in outlook.await_args_list]
    assert all(message.to == entry.giver_email for message in messages)
    dispatch = next(msg for msg in messages if ROUTE_DISPATCH_EMAIL in msg.html_body)
    assert "Dec 21st" in dispatch.plain_body
    recovery = next(msg for msg in messages if msg != dispatch)
    link = urlsplit(next(word for word in recovery.plain_body.split() if word.startswith("https:")))
    assert link.fragment
    pin = bundle.pins_by_giver_id[entry.giver_id]
    assert pin not in recovery.plain_body + recovery.html_body
    async with portal() as client:
        responses = await asyncio.gather(
            *(client.post(link.path, data={"token": link.fragment}) for _ in range(2))
        )
        assert sorted(result.status_code for result in responses) == [
            HTTPStatus.OK,
            HTTPStatus.FORBIDDEN,
        ]
        assert sum(pin in result.text for result in responses) == 1
    assert await repo.fetch_manifest() == original


@pytest.mark.parametrize("com_failure", [False, True])
async def test_outlook_watch_failure_needs_explicit_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    com_failure: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    outlook = _enable_outlook(settings, tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "build_manifest_repository", lambda config: repo)
    queue = RecoveryQueue(settings)
    manifest = bundle.manifest
    first = manifest.entries[0]
    assert await queue.enqueue(manifest, first.giver_id, RecoveryKind.PIN)
    outlook.return_value = 0
    if com_failure:
        outlook.side_effect = pytest.importorskip("pywintypes").com_error(
            -1, "Outlook unavailable", None, None
        )
    command = [OrganizerCommand.PROCESS_EMAIL_REQUESTS, "--outlook-send"]
    with pytest.raises(SystemExit):
        cli.main([OrganizerCommand.WATCH_EMAIL_REQUESTS])
    with patch.object(cli, "asyncio", wraps=asyncio) as event_loop:
        event_loop.sleep = AsyncMock(side_effect=KeyboardInterrupt)
        assert (
            await asyncio.to_thread(
                cli.main, [OrganizerCommand.WATCH_EMAIL_REQUESTS, "--outlook-send"]
            )
            == 130
        )
        event_loop.sleep.assert_awaited_once_with(RECOVERY_POLL_SECONDS)
    outlook.assert_awaited_once()
    assert outlook.await_args is not None
    email = outlook.await_args.args[0][0]
    link = urlsplit(next(word for word in email.plain_body.split() if word.startswith("https:")))
    assert await queue.consume(manifest, link.fragment) is None
    now = time.time() + settings.recovery_email_cooldown_seconds + 1
    monkeypatch.setattr(time, "time", lambda: now)
    capsys.readouterr()
    assert await asyncio.to_thread(cli.main, command) == 0
    assert "awaiting_retry=1" in capsys.readouterr().out
    outlook.assert_awaited_once()
    outlook.side_effect = None
    outlook.return_value = 1
    assert await asyncio.to_thread(cli.main, [*command, "--retry-failed"]) == 0
    assert outlook.await_count == 2
    assert await queue.consume(manifest, link.fragment) is None
    assert await queue.pending(manifest, retry_failed=True) == []


async def test_outlook_queue_outage_does_not_confirm_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    outlook = _enable_outlook(settings, tmp_path / "missing-directory", monkeypatch)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for address in (bundle.manifest.entries[0].giver_email, "unknown@example.com"):
            result = await client.post(ROUTE_FORGOT_PIN, data={"email": address})
            assert result.status_code == HTTPStatus.SERVICE_UNAVAILABLE
            assert "contact your organizer" in result.text
            assert "queued" not in result.text
    outlook.assert_not_awaited()


@pytest.mark.parametrize("delivered", [True, False])
async def test_expired_link_requests_fresh_choices_only_on_explicit_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivered: bool
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    relay.return_value = int(delivered)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    token = _email_token(settings, bundle.manifest, DispatchAnswer.NO)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        data = {"dispatch_token": token, "resend": "1", "email": "ignored@example.com"}
        fresh = await client.post(ROUTE_DISPATCH_EMAIL, data=data)
        assert fresh.status_code == HTTPStatus.BAD_REQUEST
        now += settings.dispatch_email_max_age_seconds + 1
        invalid = await client.post(ROUTE_DISPATCH_EMAIL, data={**data, "dispatch_token": "bad"})
        assert invalid.status_code == HTTPStatus.FORBIDDEN
        blocked = await client.post(ROUTE_DISPATCH_EMAIL, data=data)
        assert blocked.status_code == HTTPStatus.FORBIDDEN
        await repo.mark_dispatch_requested(
            draw_id=bundle.manifest.draw_id,
            giver_ids=("p_001",),
            arrival_date_label=settings.reveal_date_label,
        )
        original = await repo.fetch_manifest()
        preview = await client.post(ROUTE_DISPATCH_EMAIL, data={"dispatch_token": token})
        assert "Send Me a New Link" in preview.text
        assert 'name="confirm"' not in preview.text
        relay.assert_not_awaited()
        result = await client.post(ROUTE_DISPATCH_EMAIL, data=data)
        assert result.status_code == (
            HTTPStatus.OK if delivered else HTTPStatus.SERVICE_UNAVAILABLE
        )
        assert token not in result.text
        assert ("Check your inbox" in result.text) is delivered
        repeat = await client.post(ROUTE_DISPATCH_EMAIL, data=data)
        assert repeat.status_code == HTTPStatus.TOO_MANY_REQUESTS
        relay.assert_awaited_once()
        assert relay.await_args is not None
        (email,) = relay.await_args.args[0]
        assert email.to == bundle.manifest.entries[0].giver_email
        assert email.html_body.count(f"{ROUTE_DISPATCH_EMAIL}#") == 2
        assert token not in email.plain_body
        assert bundle.pins_by_giver_id["p_001"] not in email.html_body + email.plain_body
    assert await repo.fetch_manifest() == original


async def test_expired_dispatch_preview_checks_signature_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    token = _email_token(settings, bundle.manifest, DispatchAnswer.YES)
    now += settings.dispatch_email_max_age_seconds + 1
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        with patch.object(
            URLSafeTimedSerializer, "loads", autospec=True, side_effect=URLSafeTimedSerializer.loads
        ) as loads:
            result = await client.post(ROUTE_DISPATCH_EMAIL, data={"dispatch_token": token})
    assert result.status_code == HTTPStatus.FORBIDDEN
    assert "Send Me a New Link" not in result.text
    assert 'name="confirm"' not in result.text
    relay.assert_not_awaited()
    assert loads.call_count == 1


async def test_pin_recovery_uses_registered_inbox_and_requires_one_time_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    entry = bundle.manifest.entries[0]
    pin = bundle.pins_by_giver_id[entry.giver_id]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert "Forgot PIN?" in (await client.get("/")).text
        form = await client.get("/forgot-pin")
        assert 'name="email"' in form.text
        unknown = await client.post("/forgot-pin", data={"email": "notregistered@example.com"})
        relay.assert_not_awaited()
        data = {"email": entry.giver_email.upper(), "giver_id": "p_002"}
        accepted = await client.post("/forgot-pin", data=data)
        duplicate = await client.post("/forgot-pin", data=data)
        assert accepted.status_code == HTTPStatus.ACCEPTED
        assert unknown.text == accepted.text == duplicate.text
        assert pin not in accepted.text
        assert entry.giver_email not in accepted.text
        relay.assert_awaited_once()
        assert relay.await_args is not None
        (email,) = relay.await_args.args[0]
        assert email.to == entry.giver_email
        assert pin not in email.html_body + email.plain_body
        assert email.html_body.count(f"Hi <strong>{entry.giver_name}</strong>,") == 1
        assert "15 minutes" in email.plain_body
        url = next(word for word in email.plain_body.split() if word.startswith("https://"))
        assert url in email.html_body
        link = urlsplit(url)
        assert link.fragment
        assert not link.query
        landing = await client.get(link.path)
        assert "Show My PIN" in landing.text
        assert pin not in landing.text
        invalid = await client.post(link.path, data={"token": "bad"})
        assert invalid.status_code == HTTPStatus.FORBIDDEN
        assert pin not in invalid.text
        result = await client.post(link.path, data={"token": link.fragment})
        assert result.status_code == HTTPStatus.OK
        assert "no-store" in result.headers[HEADER_CACHE_CONTROL]
        assert pin in result.text
        assert link.fragment not in result.text
        assert not any(person.address in result.text for person in _sample_participants())
        replay = await client.post(link.path, data={"token": link.fragment})
        assert replay.status_code == HTTPStatus.FORBIDDEN
        assert pin not in replay.text
    assert await repo.fetch_manifest() == bundle.manifest


async def test_recovery_uses_configured_expiry_and_client_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PIN_RECOVERY_MINUTES", "2")
    monkeypatch.setenv("RECOVERY_IP_MAX_REQUESTS", "1")
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    now = 100.0
    monkeypatch.setattr("backend.services.recovery.monotonic", lambda: now)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        data = {"email": bundle.manifest.entries[0].giver_email}
        assert (await client.post("/forgot-pin", data=data)).status_code == HTTPStatus.ACCEPTED
        assert relay.await_args is not None
        (message,) = relay.await_args.args[0]
        assert "2 minutes" in message.plain_body
        response = await client.post("/forgot-pin", data=data)
        assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
        link = urlsplit(
            next(word for word in message.plain_body.split() if word.startswith("https://"))
        )
        now += 121
        result = await client.post(link.path, data={"token": link.fragment})
        assert result.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize("reason", ["expired", "replaced", "undelivered"])
async def test_pin_recovery_invalidation_and_test_recipient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    relay = _mock_relay(settings, monkeypatch)
    if reason == "undelivered":
        relay.return_value = 0
    settings.test_safe_recipient_override = "preview@example.com"
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    now = 100.0
    monkeypatch.setattr("backend.services.recovery.monotonic", lambda: now)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await client.post("/forgot-pin", data={"email": bundle.manifest.entries[0].giver_email})
        assert relay.await_args is not None
        (email,) = relay.await_args.args[0]
        assert email.to == settings.test_safe_recipient_override
        link = urlsplit(
            next(word for word in email.plain_body.split() if word.startswith("https://"))
        )
        if reason == "expired":
            now += 15 * 60 + 1
        elif reason == "replaced":
            replacement = generate_verified_draw(
                _sample_participants(),
                settings.model_copy(update={"deterministic_seed": 101}),
                pbkdf2_iterations=1_000,
            )
            await repo.initialize_manifest(replacement.manifest, force_reinitialize=True)
        result = await client.post(link.path, data={"token": link.fragment})
        assert result.status_code == HTTPStatus.FORBIDDEN
        assert bundle.pins_by_giver_id["p_001"] not in result.text


async def test_pin_recovery_without_relay_has_an_organizer_fallback(tmp_path: Path) -> None:
    settings, repo, _, _ = await _setup_draw(tmp_path)
    settings.google_script_webhook_url = ""
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/forgot-pin")
        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "organizer" in response.text
        assert 'name="email"' not in response.text


async def test_confirm_email_response_preserves_first_yes(tmp_path: Path) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    links = {choice: _email_token(settings, bundle.manifest, choice) for choice in DispatchAnswer}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:

        async def confirm(choice: DispatchAnswer, expected: bool) -> str:
            response = await client.post(
                ROUTE_DISPATCH_EMAIL,
                data={
                    "dispatch_token": links[choice],
                    "confirm": "1",
                    "giver_id": "p_002",
                    "dispatched": DispatchAnswer.YES,
                },
            )
            assert response.status_code == HTTPStatus.OK
            assert 'name="confirm"' not in response.text
            assert links[choice] not in response.text
            stale = choice == DispatchAnswer.NO and expected
            assert ("already" if stale else "Thank you") in response.text
            if stale:
                assert "Open Secret Santa Portal" in response.text
            manifest = await repo.fetch_manifest()
            assert manifest is not None
            assert manifest.verify_integrity()
            for entry in manifest.entries:
                if entry.giver_id != "p_001":
                    assert entry.dispatched is None
            target = next(entry for entry in manifest.entries if entry.giver_id == "p_001")
            assert target.dispatched is expected
            assert target.dispatched_at is not None
            return target.dispatched_at

        first_no = await confirm(DispatchAnswer.NO, False)
        assert await confirm(DispatchAnswer.NO, False) == first_no
        first_yes = await confirm(DispatchAnswer.YES, True)
        assert await confirm(DispatchAnswer.YES, True) == first_yes
        assert await confirm(DispatchAnswer.NO, True) == first_yes
        assert await repo.flush() is True
        stored = await repo.refresh_if_clean()
        assert stored is not None
        assert next(item for item in stored.entries if item.giver_id == "p_001").dispatched is True


async def test_confirm_email_response_does_not_hide_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)

    async def unavailable(*args: object, **kwargs: object) -> None:
        raise ManifestStorageError("storage details")

    monkeypatch.setattr(repo, "record_dispatch_status", unavailable)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        token = _email_token(settings, bundle.manifest, DispatchAnswer.YES)
        response = await client.post(
            ROUTE_DISPATCH_EMAIL, data={"confirm": "1", "dispatch_token": token}
        )
        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "storage details" not in response.text
        assert "Thank you" not in response.text
        invalid = await client.post(
            ROUTE_DISPATCH_EMAIL, data={"confirm": "1", "dispatch_token": "invalid"}
        )
        assert invalid.status_code == HTTPStatus.FORBIDDEN


def test_dispatch_claim_expires_and_is_bound_to_the_draw(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 100)
    token = create_dispatch_token(secret_key="k" * 40, draw_id="draw-1", giver_id="p_001")
    assert verify_dispatch_token(token, secret_key="k" * 40, draw_id="draw-1", giver_id="p_001")
    assert not verify_dispatch_token(token, secret_key="k" * 40, draw_id="draw-2", giver_id="p_001")
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 3701)
    assert not verify_dispatch_token(token, secret_key="k" * 40, draw_id="draw-1", giver_id="p_001")


async def test_dispatch_confirmation_is_bound_to_the_authenticated_participant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=("p_001",),
        arrival_date_label=settings.reveal_date_label,
    )
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        reveal = await client.post(
            "/reveal", data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]}
        )
        assert 'class="dispatch-action dispatch-yes">Dispatched!</button>' in reveal.text
        assert 'class="dispatch-action dispatch-no">Not Yet</button>' in reveal.text
        token_match = re.search(r'name="dispatch_token" value="([^"]+)"', reveal.text)
        assert token_match is not None
        token = token_match.group(1)
        data = {"giver_id": "p_001", "dispatched": "yes", "dispatch_token": token}
        headers = {"Accept": "application/json"}
        assert (
            await client.post("/dispatch-status", data={**data, "dispatched": "maybe"})
        ).status_code == 400
        assert (
            await client.post("/dispatch-status", data={**data, "giver_id": "p_002"})
        ).status_code == 403
        assert (
            await client.post("/dispatch-status", data={**data, "dispatch_token": token + "x"})
        ).status_code == 403
        assert (
            await client.post("/dispatch-status", data=data, headers=headers)
        ).status_code == 200
        manifest = await repo.fetch_manifest()
        assert manifest is not None
        assert manifest.entries[0].dispatched is True
        assert manifest.entries[1].dispatched is None
        assert (
            await client.post("/dispatch-status", data={**data, "dispatched": "no"})
        ).status_code == 200
        manifest = await repo.fetch_manifest()
        assert manifest is not None
        assert manifest.entries[0].dispatched is False

        async def fail_dispatch_update(
            giver_id: str, *, dispatched: bool, updated_at_iso: str
        ) -> EncryptedEntry:
            raise ManifestStorageError("storage unavailable")

        monkeypatch.setattr(repo, "record_dispatch_status", fail_dispatch_update)
        response = await client.post("/dispatch-status", data=data, headers=headers)
        assert response.status_code == 503
        assert "storage unavailable" not in response.text
        manifest = await repo.fetch_manifest()
        assert manifest is not None
        assert manifest.entries[0].dispatched is False


async def test_health_and_index_security_headers_and_zero_spoilers(tmp_path: Path) -> None:
    """Verify /health, /, disabled docs/admin routes, and strict HTTP security headers."""
    settings, repo, _, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        health_resp = await client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "ok"
        assert HEADER_CSP in health_resp.headers
        assert health_resp.headers[HEADER_X_CONTENT_TYPE_OPTIONS] == "nosniff"
        assert health_resp.headers[HEADER_X_FRAME_OPTIONS] == "DENY"
        assert health_resp.headers[HEADER_REFERRER_POLICY] == "no-referrer"
        assert "no-store" in health_resp.headers[HEADER_CACHE_CONTROL]

        index_resp = await client.get("/")
        assert index_resp.status_code == 200
        html = index_resp.text
        assert "johndoe" in html
        assert "janedoe" in html
        assert "alexroe" in html
        assert "TEST ENVIRONMENT" in html
        assert "Base62" not in html
        # Ensure emails / delivery addresses / phones are never leaked on GET /
        assert "johndoe@example.com" not in html
        assert "101 Maple Street" not in html
        assert "9876543210" not in html

        # Obvious / unconfigured paths return 404
        for hidden in ("/admin", "/login", "/docs", "/openapi.json"):
            resp_404 = await client.get(hidden)
            assert resp_404.status_code == 404


async def test_reveal_consistency_across_multiple_visits_and_wrong_pin(tmp_path: Path) -> None:
    """Repeating POST /reveal with valid PIN yields the exact same match and increments count."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    pin_p1 = bundle.pins_by_giver_id["p_001"]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Wrong PIN rejected with 401 and does not mark REVEALED
        bad_resp = await client.post(
            "/reveal",
            data={"giver_id": "p_001", "pin": "WrongPin9"},
        )
        assert bad_resp.status_code == 401
        manifest_after_bad = await repo.fetch_manifest()
        assert manifest_after_bad is not None
        assert manifest_after_bad.entries[0].status == ParticipantStatus.PENDING

        # Valid PIN on visit 1, 2, and 3 produces identical match & increments reveal_count
        revealed_snapshots: list[str] = []
        for expected_count in (1, 2, 3):
            ok_resp = await client.post(
                "/reveal",
                data={"giver_id": "p_001", "pin": pin_p1},
            )
            assert ok_resp.status_code == 200
            assert "Consistent Match Verified" in ok_resp.text
            revealed_snapshots.append(ok_resp.text)

            updated = await repo.fetch_manifest()
            assert updated is not None
            assert updated.entries[0].status == ParticipantStatus.REVEALED
            assert updated.entries[0].reveal_count == expected_count

        # Verify recipient name rendered identically across all visits
        for other_name in ("janedoe", "alexroe"):
            if other_name in revealed_snapshots[0]:
                assert all(other_name in snap for snap in revealed_snapshots)


async def test_reveal_wrong_pins_never_lock_out_other_participants(
    tmp_path: Path,
) -> None:
    """Repeated wrong PINs on /reveal never lock out the participant or friends on the same IP."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(
        settings=settings,
        repository=repo,
        pbkdf2_iterations=1_000,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Enter 10 wrong PINs (more than ADMIN_RATE_LIMIT_MAX_ATTEMPTS) from the same IP
        assert ADMIN_RATE_LIMIT_MAX_ATTEMPTS < 10
        for _ in range(10):
            resp = await client.post(
                "/reveal",
                data={"giver_id": "p_001", "pin": "BadPin00"},
            )
            assert resp.status_code == 401
            assert "That PIN is not correct. Please check the private invite sent to you." in (
                resp.text
            )
            # Participant dropdown remains populated
            assert "johndoe" in resp.text
            assert "janedoe" in resp.text

        # Friend (p_002) and original user (p_001) on the same IP can still reveal immediately!
        friend_resp = await client.post(
            "/reveal",
            data={"giver_id": "p_002", "pin": bundle.pins_by_giver_id["p_002"]},
        )
        assert friend_resp.status_code == 200
        assert "Consistent Match Verified" in friend_resp.text

        user_resp = await client.post(
            "/reveal",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert user_resp.status_code == 200
        assert "Consistent Match Verified" in user_resp.text


async def test_graceful_reveal_when_gist_status_write_fails_transiently(tmp_path: Path) -> None:
    """Valid PIN + verified commitment still renders match card if Gist PATCH fails transiently."""
    settings, base_repo, bundle, sim = await _setup_draw(tmp_path)

    class WriteFailingRepo(GitHubGistRepository):
        async def record_reveal(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
            msg = "Simulated transient GitHub 503 outage during status write"
            raise ManifestStorageError(msg)

    failing_repo = WriteFailingRepo(
        gist_id=sim.gist_id,
        github_token="ghp_mock",
        master_encryption_key="m" * 40,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(sim.handler),
    )
    _ = base_repo
    app = create_app(settings=settings, repository=failing_repo, pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/reveal",
            data={"giver_id": "p_002", "pin": bundle.pins_by_giver_id["p_002"]},
        )
        assert resp.status_code == 200
        assert "Consistent Match Verified" in resp.text


@pytest.mark.asyncio
async def test_tampered_commitment_hash_fails_closed_on_reveal(tmp_path: Path) -> None:
    """If commitment hash does not match decrypted payload, POST /reveal fails closed."""
    settings, repo, bundle, sim = await _setup_draw(tmp_path)

    class TamperedCommitmentRepo(GitHubGistRepository):
        async def fetch_manifest(self) -> DrawManifest | None:
            raw = await self._read_raw_manifest()
            assert raw is not None
            raw.entries[0].match_commitment_hash = "0" * 64
            return raw

    tampered_repo = TamperedCommitmentRepo(
        gist_id=sim.gist_id,
        github_token="ghp_mock",
        master_encryption_key="m" * 40,
        pbkdf2_iterations=1_000,
        transport=httpx.MockTransport(sim.handler),
    )
    _ = repo
    app = create_app(settings=settings, repository=tampered_repo, pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/reveal",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert resp.status_code == 500
        assert "101 Maple Street" not in resp.text


async def test_ssr_ui_unwrap_animation_optional_hints_and_xss_escaping(tmp_path: Path) -> None:
    """Verify snowfall, ribbon/confetti unwrap UI, optional hints, copy button, and XSS safety."""
    xss_participants = [
        ParticipantInput(
            giver_id="p_001",
            name="johndoe <script>alert('giver')</script>",
            email="johndoe@example.com",
            address="101 Safe Road <img src=x onerror=alert(1)>",
            phone="9876543210",
            interests="Chess <svg onload=alert(2)>",
            please_avoid="Perfume <b>tag</b>",
        ),
        ParticipantInput(
            giver_id="p_002",
            name="janedoe",
            email="janedoe@example.com",
            address="202 Plain Avenue",
            phone="9876543211",
            interests="",
            please_avoid="",
        ),
    ]
    settings, repo, bundle, _ = await _setup_draw(tmp_path, participants=xss_participants)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # p_002 gifts p_001 (since N=2 single cycle: p_001 <-> p_002), so p_002 sees XSS payloads
        resp_xss = await client.post(
            "/reveal",
            data={"giver_id": "p_002", "pin": bundle.pins_by_giver_id["p_002"]},
        )
        assert resp_xss.status_code == 200
        html_xss = resp_xss.text
        assert "<script>alert(" not in html_xss
        assert "<img src=x" not in html_xss
        assert "<svg onload=" not in html_xss
        assert "&lt;script&gt;" in html_xss
        assert "&lt;img src=x" in html_xss
        assert "&lt;svg onload=" in html_xss

        # Festive UI elements: snowfall, ribbon bow, confetti burst, copy button, helpful hint label
        assert 'class="snow-layer"' in html_xss
        assert 'id="unwrapStage"' in html_xss
        assert 'id="ribbonBow"' in html_xss
        assert 'id="confettiBurst"' in html_xss
        assert 'id="copyAddressBtn"' in html_xss
        assert 'id="recipientEmailText"' in html_xss
        assert "johndoe@example.com" in html_xss
        assert "9876543210" in html_xss
        assert "Interests (Helpful hint — not restrictive!)" in html_xss
        assert "Please Avoid (if any)" in html_xss
        assert "Consistent Match Verified" in html_xss

        # p_001 gifts p_002 (empty interests & please_avoid -> omitted; Name/Email/Addr/Phone shown)
        resp_clean = await client.post(
            "/reveal",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert resp_clean.status_code == 200
        html_clean = resp_clean.text
        assert 'id="interestsSection"' not in html_clean
        assert 'id="pleaseAvoidSection"' not in html_clean
        assert "janedoe" in html_clean
        assert "janedoe@example.com" in html_clean
        assert "202 Plain Avenue" in html_clean
        assert "9876543211" in html_clean


async def test_index_immediately_opens_after_external_cli_init_draw() -> None:
    """If GET / is opened while Gist is empty, running init-draw opens GET / on next refresh."""
    sim = MockGistBackend()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=sim.gist_id,
        master_encryption_key=SecretStr("m" * 40),
        deterministic_seed=12,
    )
    server_repo = sim.make_repo(master_key="m" * 40)
    app = create_app(settings=settings, repository=server_repo, pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 1. Server accessed BEFORE init-draw -> shows Vault Standby
        before_resp = await client.get("/")
        assert before_resp.status_code == 200
        assert "Vault Standby" in before_resp.text

        # 2. Separate CLI process initializes the draw in GitHub Gist
        cli_repo = sim.make_repo(master_key="m" * 40)
        bundle = generate_verified_draw(
            _sample_participants(),
            settings,
            pbkdf2_iterations=1_000,
        )
        await cli_repo.initialize_manifest(bundle.manifest)

        # 3. Very next browser refresh on GET / immediately displays participant login form!
        after_resp = await client.get("/")
        assert after_resp.status_code == 200
        assert "Vault Standby" not in after_resp.text
        assert "johndoe" in after_resp.text
        assert "Base62" not in after_resp.text


async def test_self_service_participant_registration_form() -> None:
    """Verify GET /register and POST /register store encrypted signups and reject duplicates."""
    sim = MockGistBackend()
    master_key = "m" * 40
    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=sim.gist_id,
        master_encryption_key=SecretStr(master_key),
    )
    repo = sim.make_repo(master_key=master_key, pbkdf2_iterations=1_000)
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # GET /register renders clean participant registration form
        get_resp = await client.get("/register")
        assert get_resp.status_code == 200
        assert "Participant Registration" in get_resp.text
        assert "Phase" not in get_resp.text
        assert 'name="name"' in get_resp.text
        assert 'name="email"' in get_resp.text
        assert 'name="address"' in get_resp.text

        # Submit 2 valid participants via POST /register
        r1 = await client.post(
            "/register",
            data={
                "name": "John Doe",
                "email": "johndoe@example.com",
                "address": "Some amazing address that has a lovely house",
                "phone": "9876543210",
                "interests": "Mountain climbing",
                "please_avoid": "Allergic to peanuts",
            },
        )
        assert r1.status_code == 200
        assert "John Doe" in r1.text
        assert "1 participant" in r1.text or "registered" in r1.text.lower()

        r2 = await client.post(
            "/register",
            data={
                "name": "Jane Smith",
                "email": "janesmith@example.com",
                "address": "202 Pine St",
                "phone": "",
                "interests": "Tea",
                "please_avoid": "",
            },
        )
        assert r2.status_code == 200

        # Duplicate email or name returns 400 with clear validation error
        dup_resp = await client.post(
            "/register",
            data={
                "name": "John Doe",
                "email": "other@example.com",
                "address": "303 Elm St",
            },
        )
        assert dup_resp.status_code == 400
        assert "duplicate" in dup_resp.text.lower()

        # Verify registrations are persisted encrypted in Gist (zero plaintext in raw Gist file)
        raw_reg_file = sim.files.get("secret_santa_registrations.json", "")
        assert "johndoe@example.com" not in raw_reg_file
        assert "Mountain climbing" not in raw_reg_file
        assert '"ciphertext_hex"' in raw_reg_file

        loaded_regs = await repo.fetch_registrations()
        assert len(loaded_regs) == 2
        assert loaded_regs[0].name == "Jane Smith"
        assert loaded_regs[1].name == "John Doe"


async def test_gift_dispatch_yes_no_confirmation_and_anti_idor(tmp_path: Path) -> None:
    """Verify participants can answer Yes/No on gift dispatch while blocking IDOR spoofing."""
    import re

    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    await repo.mark_dispatch_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=("p_001", "p_002"),
        arrival_date_label=settings.reveal_date_label,
    )
    app = create_app(settings=settings, repository=repo, pbkdf2_iterations=1_000)
    pin_p001 = bundle.pins_by_giver_id["p_001"]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 1) Unauthenticated or forged dispatch-status request is blocked (403)
        unauth_resp = await client.post(
            "/dispatch-status",
            data={"giver_id": "p_001", "dispatched": "yes", "dispatch_token": "forged.token"},
            headers={"Accept": "application/json"},
        )
        assert unauth_resp.status_code == 403

        # 2) Invalid dispatched value is rejected (400)
        bad_val_resp = await client.post(
            "/dispatch-status",
            data={"giver_id": "p_001", "dispatched": "maybe", "dispatch_token": "forged.token"},
            headers={"Accept": "application/json"},
        )
        assert bad_val_resp.status_code == 400

        # 3) Participant p_001 unwraps their match -> page renders Yes/No dispatch prompt + token
        rev_resp = await client.post(
            "/reveal",
            data={"giver_id": "p_001", "pin": pin_p001},
        )
        assert rev_resp.status_code == 200
        assert "Have you dispatched your Secret Santa gift yet?" in rev_resp.text
        assert "Awaiting Confirmation" in rev_resp.text

        token_match = re.search(r'name="dispatch_token"\s+value="([^"]+)"', rev_resp.text)
        assert token_match is not None
        p001_token = token_match.group(1)

        # 4) IDOR check: p_001 cannot use their token to mark p_002 as dispatched!
        idor_resp = await client.post(
            "/dispatch-status",
            data={"giver_id": "p_002", "dispatched": "yes", "dispatch_token": p001_token},
            headers={"Accept": "application/json"},
        )
        assert idor_resp.status_code == 403

        # 5) p_001 answers "No, Not Yet" via JSON fetch
        no_resp = await client.post(
            "/dispatch-status",
            data={"giver_id": "p_001", "dispatched": "no", "dispatch_token": p001_token},
            headers={"Accept": "application/json"},
        )
        assert no_resp.status_code == 200
        assert no_resp.json()["dispatched"] is False

        manifest_after_no = await repo.fetch_manifest()
        assert manifest_after_no is not None
        assert manifest_after_no.entries[0].dispatched is False
        assert manifest_after_no.entries[0].dispatched_at is not None
        assert manifest_after_no.entries[1].dispatched is None

        # 6) Later, p_001 answers "Yes, I've Dispatched It!" via standard HTML SSR form
        yes_ssr_resp = await client.post(
            "/dispatch-status",
            data={"giver_id": "p_001", "dispatched": "yes", "dispatch_token": p001_token},
        )
        assert yes_ssr_resp.status_code == 200
        assert "Dispatched (Yes)" in yes_ssr_resp.text

        manifest_after_yes = await repo.fetch_manifest()
        assert manifest_after_yes is not None
        assert manifest_after_yes.entries[0].dispatched is True
        assert manifest_after_yes.manifest_hash == bundle.manifest.manifest_hash

        # 7) Token-only request derives identity directly from the signed token
        p002_token = create_dispatch_token(
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id=bundle.manifest.draw_id,
            giver_id="p_002",
        )
        parsed_claim = parse_dispatch_token(
            p002_token,
            secret_key=settings.admin_session_secret.get_secret_value(),
        )
        assert parsed_claim == (bundle.manifest.draw_id, "p_002")
        assert verify_dispatch_token(
            p002_token,
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id=bundle.manifest.draw_id,
            giver_id="p_002",
        )

        token_only_resp = await client.post(
            "/dispatch-status",
            data={"dispatched": "yes", "dispatch_token": p002_token},
            headers={"Accept": "application/json"},
        )
        assert token_only_resp.status_code == 200
        assert token_only_resp.json()["giver_id"] == "p_002"
        assert token_only_resp.json()["dispatched"] is True

        # 8) Validly signed token for a stale draw_id is rejected (403)
        stale_draw_token = create_dispatch_token(
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id="ss-stale-draw-000",
            giver_id="p_002",
        )
        stale_resp = await client.post(
            "/dispatch-status",
            data={"dispatched": "no", "dispatch_token": stale_draw_token},
            headers={"Accept": "application/json"},
        )
        assert stale_resp.status_code == 403

    with pytest.raises(ValueError, match="must not contain ':'"):
        create_dispatch_token(secret_key="s" * 32, draw_id="bad:draw", giver_id="p_001")
