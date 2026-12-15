"""TDD tests for crimson/cream HTML email drafting and CLI init-draw / send-unrevealed workflows."""

from __future__ import annotations

import asyncio
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import openpyxl
import pytest
from pydantic import SecretStr

import cli
from app.constants import (
    BRAND_CREAM,
    BRAND_CRIMSON,
    DEFAULT_BUDGET_LABEL,
    DEFAULT_DISPATCH_DATE,
    DEFAULT_REVEAL_DATE,
    EXPECTED_INPUT_HEADERS,
    AppEnv,
    DispatchAnswer,
    OutlookMode,
    ParticipantStatus,
)
from app.models.domain import DrawManifest, RecipientPayload
from app.repositories.gist_store import GitHubGistRepository
from app.security.dispatch_email import verify_dispatch_email_token
from app.services.excel_io import export_unrevealed_excel_bytes
from app.services.mailer import (
    build_direct_reveal_email,
    build_invite_pin_email,
    build_reminder_email,
    dispatch_messages_via_outlook,
)
from app.settings import AppSettings
from cli import run_init_draw, run_send_dispatch_reminders, run_send_reminders, run_send_unrevealed
from tests.conftest import MockGistBackend


def _extract_html_body(eml_bytes: bytes) -> str:
    msg = BytesParser(policy=policy.default).parsebytes(eml_bytes)
    html_part = msg.get_body(preferencelist=("html",))
    assert html_part is not None
    content = html_part.get_content()
    assert isinstance(content, str)
    return content


def _write_team_excel(path: Path) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Participants"
    ws.append(list(EXPECTED_INPUT_HEADERS))
    ws.append(
        [
            "johndoe",
            "Board games, coffee",
            "101 Oak Street",
            9876543210,
            "johndoe@example.com",
            "Perfumes",
        ]
    )
    ws.append(["janedoe", "", "202 Pine Street", 9876543211, "janedoe@example.com", ""])
    ws.append(["alexroe", "Sci-fi books", "303 Cedar Lane", 9876543212, "alexroe@example.com", ""])
    ws.append(["samroe", "", "404 Birch Road", 9876543213, "samroe@example.com", "Nuts"])
    wb.save(path)
    wb.close()
    return path


async def _dispatch_draw(
    tmp_path: Path,
) -> tuple[AppSettings, GitHubGistRepository, DrawManifest]:
    gist = MockGistBackend()
    repo = gist.make_repo(master_key="m" * 40)
    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=gist.gist_id,
        master_encryption_key=SecretStr("m" * 40),
        deterministic_seed=2026,
        test_safe_recipient_override="preview@example.com",
        portal_base_url="https://example.com",
    )
    await run_init_draw(
        excel_path=_write_team_excel(tmp_path / "team.xlsx"),
        output_dir=tmp_path / "invites",
        settings=settings,
        draft_only=True,
        pbkdf2_iterations=1_000,
        repository=repo,
    )
    manifest = await repo.fetch_manifest()
    assert manifest is not None
    await repo.record_dispatch_status(
        "p_001", draw_id=manifest.draw_id, dispatched=True, updated_at_iso="now"
    )
    await repo.record_dispatch_status(
        "p_002", draw_id=manifest.draw_id, dispatched=False, updated_at_iso="now"
    )
    return settings, repo, manifest


async def test_initial_dispatch_cli_drafts_for_everyone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, repo, manifest = await _dispatch_draw(tmp_path)
    settings.outlook_mode = OutlookMode.SEND
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "build_manifest_repository", lambda config: repo)
    outlook = AsyncMock(return_value=0)
    monkeypatch.setattr(cli, "dispatch_messages_via_outlook", outlook)
    target = tmp_path / "requests"
    arguments = ["send-dispatch-request", "--output-dir", str(target)]
    assert await asyncio.to_thread(cli.main, arguments) == 0
    outlook.assert_not_awaited()
    files = list(target.glob("*_dispatch_request.eml"))
    assert len(files) == len(manifest.entries)
    for entry in manifest.entries:
        path = next(path for path in files if entry.giver_id in path.name)
        html = _extract_html_body(path.read_bytes())
        assert entry.giver_name in html
        assert "Have you dispatched your gift?" in html
        assert "Reminder" not in html
        assert "PIN" not in html
    assert await asyncio.to_thread(cli.main, [*arguments, "--outlook-drafts"]) == 0
    outlook.assert_awaited_once()
    assert outlook.await_args is not None
    assert outlook.await_args.kwargs["mode"] == OutlookMode.DRAFTS


async def test_dispatch_reminders_only_include_no_and_unanswered(tmp_path: Path) -> None:
    settings, repo, manifest = await _dispatch_draw(tmp_path)
    result = await run_send_dispatch_reminders(
        output_dir=tmp_path / "dispatch",
        settings=settings,
        draft_only=True,
        invites_dir=tmp_path / "invites",
        repository=repo,
    )
    assert result.drafted_count == 3
    assert result.skipped_dispatched_count == 1
    files = sorted((tmp_path / "dispatch").glob("*.eml"))
    assert len(files) == 3
    assert not any("p_001" in path.name for path in files)
    assert any("p_002" in path.name for path in files)
    assert all("Gift Dispatch Reminder" in _extract_html_body(path.read_bytes()) for path in files)
    for path in files:
        message = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        assert message["To"] == settings.test_safe_recipient_override
        plain_part = message.get_body(preferencelist=("plain",))
        assert plain_part is not None
        text = str(plain_part.get_content())
        html = _extract_html_body(path.read_bytes())
        assert "PIN" not in html + text
        assert "TEST ENVIRONMENT" in html
        assert settings.dispatch_date_label in html and settings.dispatch_date_label in text
        links = [word for word in text.split() if word.startswith(settings.portal_base_url)]
        assert len(links) == 2
        for link, answer, label in zip(
            links, (DispatchAnswer.YES, DispatchAnswer.NO), ("Dispatched!", "Not Yet"), strict=True
        ):
            assert f'href="{link}"' in html
            assert label in text and label in html
            claim = verify_dispatch_email_token(
                urlsplit(link).fragment, settings=settings, draw_id=manifest.draw_id
            )
            assert claim is not None and claim.answer == answer
            assert f"_{claim.giver_id}_" in path.name


def test_invite_email_theme_content_and_xss_autoescaping() -> None:
    """Invite email uses crimson/cream branding, event guidelines, and escapes HTML injection."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        portal_base_url="https://santa.example.com",
    )
    msg = build_invite_pin_email(
        giver_name="johndoe <script>alert('xss')</script>",
        giver_email="johndoe@example.com",
        pin="Ab3Def9Z",
        settings=settings,
    )
    raw_bytes = msg.as_bytes()
    html = _extract_html_body(raw_bytes)

    assert BRAND_CRIMSON in html
    assert BRAND_CREAM in html
    assert DEFAULT_BUDGET_LABEL in html
    assert DEFAULT_DISPATCH_DATE in html
    assert DEFAULT_REVEAL_DATE in html
    assert "Ab3Def9Z" in html
    assert "https://santa.example.com" in html
    assert "TEST ENVIRONMENT" in html
    assert "Base62" not in html
    assert "Base62" not in raw_bytes.decode("utf-8", errors="ignore")
    assert 'id="invitePinCode"' in html
    assert "user-select:all" in html
    assert ">Ab3Def9Z<" in html
    assert "Double-click the PIN above to copy" in html
    assert "<script>alert(" not in html
    assert "&lt;script&gt;" in html
    assert msg["X-Unsent"] == "1"


def test_direct_reveal_email_renders_optional_hints_and_escapes_xss() -> None:
    """Direct reveal email shows Name, Email, Address, Phone always + optional hints iff present."""
    settings = AppSettings(app_env=AppEnv.TEST)
    payload_with_hints = RecipientPayload(
        name="janedoe",
        email="janedoe@example.com",
        address="202 Pine Street <img src=x onerror=alert(1)>",
        phone="9876543211",
        interests="Watercolor painting",
        please_avoid="Candles",
    )
    msg = build_direct_reveal_email(
        giver_name="johndoe",
        giver_email="johndoe@example.com",
        recipient=payload_with_hints,
        settings=settings,
    )
    html = _extract_html_body(msg.as_bytes())
    assert BRAND_CRIMSON in html
    assert BRAND_CREAM in html
    assert "janedoe" in html
    assert "janedoe@example.com" in html
    assert "Watercolor painting" in html
    assert "Candles" in html
    assert "9876543211" in html
    assert "<img src=x" not in html
    assert "&lt;img src=x" in html

    # When optional fields are empty, Name + Email + Address + Phone render; optional boxes omitted
    payload_minimal = RecipientPayload(
        name="alexroe",
        email="alexroe@example.com",
        address="303 Cedar Lane",
        phone="9876543212",
    )
    msg_min = build_direct_reveal_email(
        giver_name="samroe",
        giver_email="samroe@example.com",
        recipient=payload_minimal,
        settings=settings,
    )
    html_min = _extract_html_body(msg_min.as_bytes())
    assert "alexroe" in html_min
    assert "alexroe@example.com" in html_min
    assert "303 Cedar Lane" in html_min
    assert "9876543212" in html_min
    assert "Interests (Helpful hint" not in html_min
    assert "Please Avoid (Optional note)" not in html_min


async def test_cli_init_draw_and_targeted_send_unrevealed_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify init-draw, overwrite guard, and targeted send-unrevealed (.eml drafts only)."""
    excel_path = _write_team_excel(tmp_path / "team.xlsx")
    invite_dir = tmp_path / "drafts_invites"
    fallback_dir = tmp_path / "drafts_unrevealed"

    master_key = "m" * 40
    gist_sim = MockGistBackend()
    cli_repo = gist_sim.make_repo(master_key=master_key)

    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=gist_sim.gist_id,
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=2026,
    )

    summary = await run_init_draw(
        excel_path=excel_path,
        output_dir=invite_dir,
        settings=settings,
        force_reinitialize=False,
        pbkdf2_iterations=1_000,
        repository=cli_repo,
    )
    captured = capsys.readouterr()

    eml_files = sorted(invite_dir.glob("*.eml"))
    assert len(eml_files) == 4
    assert summary.drafted_count == 4
    assert summary.outlook_count == 0

    # Extract each participant's PIN from their .eml plain text and ensure zero stdout leakage
    import re

    for eml_path in eml_files:
        parsed = BytesParser(policy=policy.default).parsebytes(eml_path.read_bytes())
        assert parsed["From"] is None
        assert parsed["X-Unsent"] == "1"
        plain_part = parsed.get_body(preferencelist=("plain",))
        assert plain_part is not None
        pin_match = re.search(r"Your Private PIN:\s*([A-Za-z0-9]+)", plain_part.get_content())
        assert pin_match is not None
        extracted_pin = pin_match.group(1)
        assert extracted_pin not in captured.out
        assert extracted_pin not in repr(summary)

    # Attempting second init-draw without force_reinitialize fails closed
    with pytest.raises(RuntimeError, match="already exists"):
        await run_init_draw(
            excel_path=excel_path,
            output_dir=invite_dir,
            settings=settings,
            force_reinitialize=False,
            pbkdf2_iterations=1_000,
            repository=gist_sim.make_repo(master_key=master_key),
        )

    # Simulate p_001 revealing on the web portal and flushing
    web_repo = gist_sim.make_repo(master_key=master_key)
    await web_repo.record_reveal("p_001", "2026-12-12T10:00:00+00:00")
    await web_repo.flush()

    manifest_mid = await web_repo.fetch_manifest()
    assert manifest_mid is not None

    # Admin downloads unrevealed .xlsx (contains p_002, p_003, p_004)
    unrevealed_xlsx = tmp_path / "unrevealed_export.xlsx"
    unrevealed_xlsx.write_bytes(export_unrevealed_excel_bytes(manifest_mid))

    # Race condition simulation: p_002 reveals and flushes right BEFORE send-unrevealed runs
    await web_repo.record_reveal("p_002", "2026-12-12T10:05:00+00:00")
    await web_repo.flush()

    fallback_result = await run_send_unrevealed(
        unrevealed_excel_path=unrevealed_xlsx,
        output_dir=fallback_dir,
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=gist_sim.make_repo(master_key=master_key),
    )

    # Only p_003 and p_004 remain unrevealed, so exactly 2 direct reveal .eml drafts are written
    assert fallback_result.drafted_count == 2
    fallback_emls = sorted(fallback_dir.glob("*.eml"))
    assert len(fallback_emls) == 2

    fresh_repo = gist_sim.make_repo(master_key=master_key)
    final_manifest = await fresh_repo.fetch_manifest()
    assert final_manifest is not None
    status_by_id = {e.giver_id: e.status for e in final_manifest.entries}
    assert status_by_id["p_001"] == ParticipantStatus.REVEALED
    assert status_by_id["p_002"] == ParticipantStatus.REVEALED
    assert status_by_id["p_003"] == ParticipantStatus.FALLBACK_SENT
    assert status_by_id["p_004"] == ParticipantStatus.FALLBACK_SENT


async def test_eml_double_click_plus_desktop_outlook_drafts_and_send_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify .eml double-click files + Desktop Outlook COM both in 'drafts' and 'send' modes."""
    excel_path = _write_team_excel(tmp_path / "team_outlook.xlsx")
    invite_dir = tmp_path / "outlook_invites"
    gist_sim = MockGistBackend()

    class FakeOutlookMailItem:
        def __init__(self) -> None:
            self.To = ""
            self.Subject = ""
            self.Body = ""
            self.HTMLBody = ""
            self.saved = False
            self.sent = False

        def Save(self) -> None:  # noqa: N802
            self.saved = True

        def Send(self) -> None:  # noqa: N802
            self.sent = True

    created_items: list[FakeOutlookMailItem] = []

    class FakeOutlookApp:
        def CreateItem(self, item_type: int) -> FakeOutlookMailItem:  # noqa: N802
            assert item_type == 0
            item = FakeOutlookMailItem()
            created_items.append(item)
            return item

    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=gist_sim.gist_id,
        master_encryption_key=SecretStr("m" * 40),
        deterministic_seed=303,
        test_safe_recipient_override="my-outlook-test@example.com",
    )

    # 1) --outlook-drafts mode: writes .eml files (X-Unsent: 1) AND saves 4 items in Outlook Drafts
    res_drafts = await run_init_draw(
        excel_path=excel_path,
        output_dir=invite_dir,
        settings=settings,
        outlook_mode=OutlookMode.DRAFTS,
        pbkdf2_iterations=1_000,
        repository=gist_sim.make_repo(master_key="m" * 40),
        outlook_app_factory=FakeOutlookApp,
    )
    assert res_drafts.drafted_count == 4
    assert res_drafts.outlook_count == 4
    assert len(list(invite_dir.glob("*.eml"))) == 4
    assert len(created_items) == 4
    assert all(item.saved is True and item.sent is False for item in created_items)
    assert all(item.To == "my-outlook-test@example.com" for item in created_items)
    assert all(
        BRAND_CRIMSON in item.HTMLBody and BRAND_CREAM in item.HTMLBody for item in created_items
    )

    # 2) --outlook-send mode: writes .eml files AND calls .Send() on all 4 items via Outlook
    created_items.clear()
    res_send = await run_init_draw(
        excel_path=excel_path,
        output_dir=tmp_path / "outlook_send_invites",
        settings=settings,
        force_reinitialize=True,
        outlook_mode=OutlookMode.SEND,
        pbkdf2_iterations=1_000,
        repository=gist_sim.make_repo(master_key="m" * 40),
        outlook_app_factory=FakeOutlookApp,
    )
    assert res_send.drafted_count == 4
    assert res_send.outlook_count == 4
    assert len(created_items) == 4
    assert all(item.sent is True and item.saved is False for item in created_items)

    # 3) Render platform strictly blocks Desktop Outlook automation
    monkeypatch.setenv("RENDER", "true")
    msg = build_invite_pin_email(
        giver_name="johndoe",
        giver_email="johndoe@example.com",
        pin="AbCdEf99",
        settings=settings,
    )
    with pytest.raises(RuntimeError, match="Render"):
        await dispatch_messages_via_outlook(
            [msg],
            mode=OutlookMode.SEND,
            app_factory=FakeOutlookApp,
        )


def test_reminder_email_individualistic_content_and_xss_autoescaping() -> None:
    """Reminder email personalizes greeting, includes PIN, and matches reminder design."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        portal_base_url="https://santa.example.com",
        dispatch_date_label="20th Dec",
    )
    msg_with_pin = build_reminder_email(
        giver_name="johndoe <script>alert(1)</script>",
        giver_email="johndoe@example.com",
        pin="Xy9Za2Bc",
        has_revealed=False,
        settings=settings,
    )
    html = _extract_html_body(msg_with_pin.as_bytes())

    assert BRAND_CRIMSON in html
    assert BRAND_CREAM in html
    assert "Secret Santa Reminder" in html
    assert "Time to get gifting!" in html
    assert "Make sure the gift arrives by 20th Dec." in html
    assert "Key detail while ordering" in html
    assert "name, address and phone number" in html
    assert "your identity is not revealed" in html
    assert "Happy gifting!" in html
    assert "Xy9Za2Bc" in html
    assert "https://santa.example.com/" in html
    assert "<script>alert(1)" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert msg_with_pin["X-Unsent"] == "1"


async def test_cli_send_reminders_targets_pending_and_keeps_status_pending(
    tmp_path: Path,
) -> None:
    """Verify send-reminders drafts reminders for PENDING users without changing status."""
    excel_path = _write_team_excel(tmp_path / "team_rem.xlsx")
    invite_dir = tmp_path / "invites"
    reminder_dir = tmp_path / "reminders"

    master_key = "m" * 40
    gist_sim = MockGistBackend()
    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=gist_sim.gist_id,
        master_encryption_key=SecretStr(master_key),
        deterministic_seed=2026,
    )

    await run_init_draw(
        excel_path=excel_path,
        output_dir=invite_dir,
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=gist_sim.make_repo(master_key=master_key),
    )

    # Simulate p_001 revealing on the web portal
    web_repo = gist_sim.make_repo(master_key=master_key)
    await web_repo.record_reveal("p_001", "2026-12-13T09:00:00+00:00")
    await web_repo.flush()

    # Run send-reminders (without needing an Excel file, or with optional unrevealed_excel_path)
    rem_result = await run_send_reminders(
        output_dir=reminder_dir,
        invites_dir=invite_dir,
        settings=settings,
        repository=gist_sim.make_repo(master_key=master_key),
    )

    # 3 participants are still PENDING, 1 is REVEALED (skipped)
    assert rem_result.drafted_count == 3
    assert rem_result.skipped_revealed_count == 1
    rem_files = sorted(reminder_dir.glob("*_reminder.eml"))
    assert len(rem_files) == 3

    # Each reminder EML contains that participant's name and re-includes their Private PIN
    for eml_path in rem_files:
        html = _extract_html_body(eml_path.read_bytes())
        assert "Secret Santa Reminder" in html
        assert "Your Private PIN" in html

    # Crucially, status in Gist remains PENDING (not FALLBACK_SENT)
    check_manifest = await gist_sim.make_repo(master_key=master_key).fetch_manifest()
    assert check_manifest is not None
    status_by_id = {e.giver_id: e.status for e in check_manifest.entries}
    assert status_by_id["p_001"] == ParticipantStatus.REVEALED
    assert status_by_id["p_002"] == ParticipantStatus.PENDING
    assert status_by_id["p_003"] == ParticipantStatus.PENDING
    assert status_by_id["p_004"] == ParticipantStatus.PENDING
