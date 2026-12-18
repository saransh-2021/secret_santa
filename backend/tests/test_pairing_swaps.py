"""Organizer-only changes to unopened assignments on synthetic draws."""

import asyncio
import re
from http import HTTPStatus
from unittest.mock import Mock

import httpx
import pytest

import cli
from backend.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryState,
)
from backend.database import ManifestOverwriteError
from backend.main import create_app
from backend.models.domain import DrawManifest
from backend.security.crypto import build_entry_aad, decrypt_recipient_payload
from backend.security.mfa import AdminAuthenticator
from backend.services.matcher import DrawGenerationBundle, generate_verified_draw
from backend.services.pairing_swaps import SwapError, plan_reroll, prepare_swap
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryAsyncRedisClient, InMemoryDatabasePlugin, InMemoryDriver
from backend.tests.test_matcher_and_proof import _make_participants

ITERATIONS = 1_000


@pytest.fixture
def draw() -> tuple[AppSettings, DrawGenerationBundle]:
    """Build settings and a verified nine person draw with swaps turned on."""
    settings = AppSettings(deterministic_seed=55, pairing_swaps_enabled=True)
    return settings, generate_verified_draw(
        _make_participants(9), settings, pbkdf2_iterations=ITERATIONS
    )


def _cycle(bundle: DrawGenerationBundle, manifest: DrawManifest) -> list[str]:
    """Return the giver ids in gift chain order, starting from the first entry."""
    ids = {entry.giver_name: entry.giver_id for entry in manifest.entries}
    links = {}
    for entry in manifest.entries:
        recipient = decrypt_recipient_payload(
            entry.user_encrypted_blob,
            bundle.pins_by_giver_id[entry.giver_id],
            associated_data=build_entry_aad(manifest.draw_id, entry.giver_id),
            iterations=ITERATIONS,
        )
        links[entry.giver_id] = ids[recipient.name]
    order = [manifest.entries[0].giver_id]
    while links[order[-1]] not in order:
        order.append(links[order[-1]])
    return order


async def test_reroll_samples_recipients_once_and_confirms_without_redrawing(
    draw: tuple[AppSettings, DrawGenerationBundle], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reroll picks recipients once, and confirming it reuses that preview."""
    settings, bundle = draw
    original = bundle.manifest.model_copy(deep=True)
    order = _cycle(bundle, original)
    choose = Mock(side_effect=lambda options: options[0])
    monkeypatch.setattr("backend.services.pairing_swaps.choice", choose)
    preview = await plan_reroll(original, order[0], settings, pbkdf2_iterations=ITERATIONS)
    assert list(choose.call_args_list[0].args[0]) == order[2:]
    assert len(set(preview.order)) == 3
    assert preview.order[0] == order[0]
    repeat = await plan_reroll(
        original, order[0], settings, previous=preview.confirmation, pbkdf2_iterations=ITERATIONS
    )
    assert repeat.changes[0] != preview.changes[0]
    choose.reset_mock()
    approved = await plan_reroll(
        original,
        order[0],
        settings,
        confirmation=preview.confirmation,
        pbkdf2_iterations=ITERATIONS,
    )
    choose.assert_not_called()
    assert approved == preview
    assert original == bundle.manifest
    for giver, recipients in ((order[1], None), (order[0], (order[2],))):
        with pytest.raises(ManifestOverwriteError):
            await plan_reroll(
                original,
                giver,
                settings,
                recipients=recipients,
                confirmation=preview.confirmation,
                pbkdf2_iterations=ITERATIONS,
            )


async def test_shortlist_uses_recipient_ids_and_never_expands(
    draw: tuple[AppSettings, DrawGenerationBundle],
) -> None:
    """A shortlist is matched by recipient id and is never widened."""
    settings, bundle = draw
    manifest = bundle.manifest
    order = _cycle(bundle, manifest)
    by_id = {entry.giver_id: entry for entry in manifest.entries}
    by_id[order[1]].status = ParticipantStatus.FALLBACK_SENT
    by_id[order[4]].status = ParticipantStatus.REVEALED
    targets = (order[0], order[1], order[2], order[4], order[4])
    plan = await plan_reroll(
        manifest, order[0], settings, recipients=targets, pbkdf2_iterations=ITERATIONS
    )
    assert plan.changes[0][1] == by_id[order[4]].giver_name
    assert plan.order[1] == order[3]
    assert all(by_id[giver].swap_eligible for giver in plan.order)
    changed = await prepare_swap(manifest, plan, settings, pbkdf2_iterations=ITERATIONS)
    assert _cycle(bundle, changed)[1] == order[4]
    for invalid in ((), (order[0], order[1], order[2]), ("missing",)):
        with pytest.raises(SwapError):
            await plan_reroll(
                manifest, order[0], settings, recipients=invalid, pbkdf2_iterations=ITERATIONS
            )
    with pytest.raises(SwapError):
        await plan_reroll(manifest, order[4], settings, pbkdf2_iterations=ITERATIONS)
    for giver in order[3:]:
        by_id[giver].dispatched = True
    with pytest.raises(SwapError):
        await plan_reroll(manifest, order[0], settings, pbkdf2_iterations=ITERATIONS)


async def test_rotate_preserves_pins_and_untouched_assignments(
    draw: tuple[AppSettings, DrawGenerationBundle],
) -> None:
    """A swap keeps every PIN and leaves givers outside the swap unchanged."""
    settings, bundle = draw
    original = bundle.manifest.model_copy(deep=True)
    order = _cycle(bundle, original)
    plan = await plan_reroll(bundle.manifest, order[0], settings, pbkdf2_iterations=ITERATIONS)
    result = await prepare_swap(bundle.manifest, plan, settings, pbkdf2_iterations=ITERATIONS)
    assert bundle.manifest == original
    assert result.verify_integrity()
    assert result.manifest_hash != original.manifest_hash
    assert result.proof_report.single_cycle_verified
    assert len(_cycle(bundle, result)) == len(original.entries)
    for before, after in zip(original.entries, result.entries, strict=True):
        assert after.pin_encrypted_blob == before.pin_encrypted_blob
        if before.giver_id not in plan.order:
            assert after == before
        else:
            assert after.user_encrypted_blob != before.user_encrypted_blob
            assert after.fallback_encrypted_blob != before.fallback_encrypted_blob


async def test_swap_rejects_invalid_or_opened_givers(
    draw: tuple[AppSettings, DrawGenerationBundle],
) -> None:
    """A swap is refused for unknown givers and for givers who already opened."""
    settings, bundle = draw
    manifest = bundle.manifest
    order = _cycle(bundle, manifest)
    for invalid in ("", "unknown"):
        with pytest.raises(SwapError):
            await plan_reroll(manifest, invalid, settings, pbkdf2_iterations=ITERATIONS)
    entry = manifest.entries[0]
    for status in (ParticipantStatus.REVEALED, ParticipantStatus.FALLBACK_SENT):
        entry.status = status
        with pytest.raises(SwapError):
            await plan_reroll(manifest, order[0], settings, pbkdf2_iterations=ITERATIONS)
    entry.status = ParticipantStatus.PENDING
    entry.reveal_count = 1
    with pytest.raises(SwapError):
        await plan_reroll(manifest, order[0], settings, pbkdf2_iterations=ITERATIONS)


@pytest.mark.parametrize("store", ["in_memory", "redis"])
async def test_swap_write_is_conditional_and_future_reveals_persist(
    draw: tuple[AppSettings, DrawGenerationBundle], store: str
) -> None:
    """Saving a swap fails if the manifest changed, and later reveals still persist."""
    settings, bundle = draw
    plugin = InMemoryDatabasePlugin(
        redis_client=InMemoryAsyncRedisClient() if store == "redis" else None
    )
    repo = plugin.manifests
    try:
        original = await repo.initialize_manifest(bundle.manifest)
        order = _cycle(bundle, original)
        plan = await plan_reroll(original, order[0], settings, pbkdf2_iterations=ITERATIONS)
        updated = await prepare_swap(original, plan, settings, pbkdf2_iterations=ITERATIONS)
        await repo.record_reveal(order[1], "now")
        with pytest.raises(ManifestOverwriteError):
            await repo.replace_pairings(original, updated, plan.order)
        current = await repo.refresh_if_clean()
        assert current is not None
        plan = await plan_reroll(current, order[0], settings, pbkdf2_iterations=ITERATIONS)
        updated = await prepare_swap(current, plan, settings, pbkdf2_iterations=ITERATIONS)
        await repo.replace_pairings(current, updated, plan.order)
        assert await repo.refresh_if_clean() == updated
        with pytest.raises(ManifestOverwriteError):
            await repo.record_current_reveal(original.entries[0], "during swap")
        assert await repo.fetch_manifest() == updated
        with pytest.raises(ManifestOverwriteError):
            await repo.replace_pairings(current, updated, plan.order)
        await repo.record_reveal(order[0], "later")
        assert await repo.flush()
        saved = await repo.refresh_if_clean()
        assert saved is not None
        assert saved.entries[0].reveal_count == 1
        reset = await repo.reset_status(giver_ids=[order[0]])
        assert not reset.entries[0].swap_eligible
    finally:
        await plugin.disconnect()


async def test_swap_preserves_queued_recovery_scope(
    draw: tuple[AppSettings, DrawGenerationBundle],
) -> None:
    """A swap keeps the recovery queue scope, while a new draw id changes it."""
    settings, bundle = draw
    queue = InMemoryDriver(environment=settings.app_env).queue
    original = bundle.manifest
    plan = await plan_reroll(
        original, original.entries[0].giver_id, settings, pbkdf2_iterations=ITERATIONS
    )
    updated = await prepare_swap(original, plan, settings, pbkdf2_iterations=ITERATIONS)
    assert queue.scope(updated) == queue.scope(original)
    assert queue.scope(updated) != queue.scope(original.model_copy(update={"draw_id": "new"}))


async def test_editor_requires_flag_and_admin_and_applies_preview_once(
    draw: tuple[AppSettings, DrawGenerationBundle],
) -> None:
    """The editor needs the flag and an admin session, and a preview applies once."""
    settings, bundle = draw
    repo = InMemoryDriver().fresh_repository()
    original = await repo.initialize_manifest(bundle.manifest)
    api_root = settings.admin_secret_path + "/api"
    route = api_root + "/pairing-editor"
    order = _cycle(bundle, original)
    giver = order[0]
    auth = AdminAuthenticator(settings=settings)
    headers = {"Origin": "http://test", "X-Requested-With": "XMLHttpRequest"}

    def client_for(config: AppSettings) -> httpx.AsyncClient:
        """Build a test client for an app that uses the given settings."""
        app = create_app(
            settings=config,
            database=InMemoryDatabasePlugin(manifests=repo),
            admin_authenticator=auth,
            pbkdf2_iterations=ITERATIONS,
        )
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        )

    cookie = auth.sessions.create_session_token()
    async with client_for(settings.model_copy(update={"pairing_swaps_enabled": False})) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, cookie)
        assert (await client.get(route)).status_code == HTTPStatus.NOT_FOUND
        assert (await client.post(route)).status_code == HTTPStatus.NOT_FOUND
        assert (await client.get(api_root)).json()["editor"] is False
    async with client_for(settings) as client:
        data = {"giver_id": giver, "preference": "shortlist", "recipients": [order[4]]}
        assert (await client.get(route)).status_code == HTTPStatus.UNAUTHORIZED
        assert (await client.post(route, data=data)).status_code == HTTPStatus.UNAUTHORIZED
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, cookie)
        board = await client.get(route)
        assert board.status_code == HTTPStatus.OK
        assert "no-store" in board.headers["cache-control"]
        assert original.entries[0].giver_name in board.text
        assert original.entries[0].giver_email not in board.text
        assert bundle.pins_by_giver_id[giver] not in board.text
        for invalid in (
            {"giver_ids": order[::3]},
            {"giver_id": giver, "preference": "shortlist"},
            {**data, "preference": "any"},
            {**data, "recipients": [order[1]]},
        ):
            assert (await client.post(route, data=invalid)).status_code == HTTPStatus.BAD_REQUEST
        automatic = await client.post(route, data={"giver_id": giver, "preference": "any"})
        assert automatic.status_code == HTTPStatus.OK
        assert len(automatic.json()["changes"]) == 3
        preview = await client.post(route, data=data)
        assert preview.status_code == HTTPStatus.OK
        assert await repo.refresh_if_clean() == original
        confirmation = preview.json()["confirmation"]
        assert confirmation
        rerolled = await client.post(route, data={**data, "previous": confirmation})
        assert rerolled.status_code == HTTPStatus.OK
        assert len(rerolled.json()["changes"]) == 3
        assert await repo.refresh_if_clean() == original
        confirm = {**data, "confirmation": confirmation}
        assert (
            await client.post(route, data={**confirm, "recipients": [order[2]]})
        ).status_code == HTTPStatus.CONFLICT
        applied = await client.post(route, data=confirm)
        assert applied.status_code == HTTPStatus.OK
        assert applied.json()["destination"].endswith("/pairing-editor?saved=1")
        assert (await client.post(route, data=confirm)).status_code == HTTPStatus.CONFLICT
        saved = await repo.refresh_if_clean()
        assert saved is not None
        next_id = _cycle(bundle, saved)[1]
        recipient = next(entry for entry in saved.entries if entry.giver_id == next_id)
        assert next_id == _cycle(bundle, original)[4]
        reveal = await client.post(
            "/api/reveal", data={"giver_id": giver, "pin": bundle.pins_by_giver_id[giver]}
        )
        assert reveal.status_code == HTTPStatus.OK
        assert reveal.json()["recipient"]["name"] == recipient.giver_name
        assert (await client.post(route, data=data)).status_code == HTTPStatus.BAD_REQUEST
    await repo.close()


async def test_pairing_confirmation_waits_for_direct_reveal_queue(
    draw: tuple[AppSettings, DrawGenerationBundle], monkeypatch: pytest.MonkeyPatch
) -> None:
    """API and CLI pairing confirmation refuse active direct-reveal intent rows."""
    settings, bundle = draw
    driver = InMemoryDriver()
    repo = driver.fresh_repository()
    original = await repo.initialize_manifest(bundle.manifest)
    order = _cycle(bundle, original)
    await driver.queue.enqueue_campaign(
        original,
        giver_ids=(original.entries[0].giver_id,),
        kind=EmailCampaignKind.UNREVEALED_FALLBACK,
    )
    database = InMemoryDatabasePlugin(driver=driver, manifests=repo)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "build_database", lambda _settings: database)
    monkeypatch.setattr(cli, "PBKDF2_ITERATIONS", ITERATIONS)

    plan = await plan_reroll(original, order[0], settings, pbkdf2_iterations=ITERATIONS)
    confirmation = ["pairings", "--reroll", order[0], "--confirm", plan.confirmation, "--exclusive"]
    assert await asyncio.to_thread(cli.main, confirmation) == 1

    auth = AdminAuthenticator(settings=settings)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=ITERATIONS,
    )
    route = f"{settings.admin_secret_path}/api/pairing-editor"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Origin": "http://test", "X-Requested-With": "XMLHttpRequest"},
    ) as client:
        client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
        blocked = await client.post(
            route,
            data={
                "giver_id": order[0],
                "preference": "any",
                "confirmation": plan.confirmation,
            },
        )
    assert blocked.status_code == HTTPStatus.CONFLICT
    assert await repo.refresh_if_clean() == original

    jobs = await driver.queue.ready_jobs(original, retry_failed=False)
    claim = await driver.queue.claim(jobs[0], retry_failed=False)
    assert claim is not None
    await driver.queue.finish(claim, sent=False, state=RecoveryState.SKIPPED)
    assert await asyncio.to_thread(cli.main, confirmation) == 0


async def test_cli_lists_previews_and_confirms_recipient_rerolls(
    draw: tuple[AppSettings, DrawGenerationBundle],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The pairings command lists, previews and confirms rerolls only when enabled."""
    settings, bundle = draw
    repo = InMemoryDriver().fresh_repository()
    original = await repo.initialize_manifest(bundle.manifest)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(
        cli, "build_database", lambda config: InMemoryDatabasePlugin(manifests=repo)
    )
    monkeypatch.setattr(cli, "PBKDF2_ITERATIONS", ITERATIONS)
    settings.pairing_swaps_enabled = False
    assert await asyncio.to_thread(cli.main, ["pairings"]) == 1
    assert original.entries[0].giver_name not in capsys.readouterr().out
    settings.pairing_swaps_enabled = True
    assert await asyncio.to_thread(cli.main, ["pairings"]) == 0
    assert original.entries[0].giver_name in capsys.readouterr().out
    order = _cycle(bundle, original)
    automatic = ["pairings", "--reroll", order[0]]
    with pytest.raises(SystemExit):
        cli.main(["pairings", "--swap", *order[::3]])
    with pytest.raises(SystemExit):
        cli.main([*automatic, "--recipients"])
    assert await asyncio.to_thread(cli.main, ["pairings", "--recipients", order[4]]) == 1
    assert await asyncio.to_thread(cli.main, automatic) == 0
    assert "Preview only" in capsys.readouterr().out
    args = [*automatic, "--recipients", order[1], order[4]]
    assert await asyncio.to_thread(cli.main, args) == 0
    output = capsys.readouterr().out
    assert output.count("--confirm") == 1
    match = re.search(r"--confirm (\S+)", output)
    assert match
    assert await asyncio.to_thread(cli.main, [*args, "--again", match.group(1)]) == 0
    assert "Preview only" in capsys.readouterr().out
    confirm = [*args, "--confirm", match.group(1)]
    assert await asyncio.to_thread(cli.main, confirm) == 1
    assert await repo.refresh_if_clean() == original
    assert await asyncio.to_thread(cli.main, [*confirm, "--exclusive"]) == 0
    saved = await repo.refresh_if_clean()
    assert saved is not None
    assert _cycle(bundle, saved)[1] == order[4]
    assert saved.manifest_hash != original.manifest_hash
    assert await asyncio.to_thread(cli.main, [*confirm, "--exclusive"]) == 1
    assert await repo.refresh_if_clean() == saved
    await repo.close()
