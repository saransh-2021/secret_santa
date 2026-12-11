"""TDD tests for crimson/cream HTML email drafting and CLI init-draw / send-unrevealed workflows."""

from __future__ import annotations

from email import policy
from email.parser import BytesParser
from pathlib import Path

import openpyxl
import pytest
from pydantic import SecretStr

from app.constants import (
    BRAND_CREAM,
    BRAND_CRIMSON,
    DEFAULT_BUDGET_LABEL,
    DEFAULT_DISPATCH_DATE,
    DEFAULT_REVEAL_DATE,
    EXPECTED_INPUT_HEADERS,
    AppEnv,
    OutlookMode,
    ParticipantStatus,
)
from app.models.domain import RecipientPayload
from app.services.excel_io import export_unrevealed_excel_bytes
from app.services.mailer import (
    build_direct_reveal_email,
    build_invite_pin_email,
    dispatch_messages_via_outlook,
    send_messages_via_smtp,
)
from app.settings import AppSettings
from cli import run_init_draw, run_send_unrevealed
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
    assert "<script>alert(" not in html
    assert "&lt;script&gt;" in html
    assert msg["X-Unsent"] == "1"


def test_direct_reveal_email_renders_optional_hints_and_escapes_xss() -> None:
    """Direct reveal email shows recipient card, optional hints, and escapes XSS strings."""
    settings = AppSettings(app_env=AppEnv.TEST)
    payload_with_hints = RecipientPayload(
        name="janedoe",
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
    assert "Watercolor painting" in html
    assert "Candles" in html
    assert "9876543211" in html
    assert "<img src=x" not in html
    assert "&lt;img src=x" in html

    # When optional fields are empty, still renders cleanly
    payload_minimal = RecipientPayload(
        name="alexroe",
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
    assert "303 Cedar Lane" in html_min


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
        smtp_send_enabled=False,
    )

    summary = await run_init_draw(
        excel_path=excel_path,
        output_dir=invite_dir,
        settings=settings,
        force_reinitialize=False,
        send_smtp=False,
        pbkdf2_iterations=1_000,
        repository=cli_repo,
    )
    captured = capsys.readouterr()

    eml_files = sorted(invite_dir.glob("*.eml"))
    assert len(eml_files) == 4
    assert summary.drafted_count == 4
    assert summary.sent_count == 0

    # Extract each participant's PIN from their .eml plain text and ensure zero stdout leakage
    import re

    for eml_path in eml_files:
        parsed = BytesParser(policy=policy.default).parsebytes(eml_path.read_bytes())
        plain_part = parsed.get_body(preferencelist=("plain",))
        assert plain_part is not None
        pin_match = re.search(
            r"Your Private Base62 PIN:\s*([A-Za-z0-9]+)", plain_part.get_content()
        )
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
            send_smtp=False,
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
        send_smtp=False,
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


async def test_local_cli_smtp_sending_works_and_render_runtime_blocks_mail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local CLI sends participant mails via SMTP, while RENDER=true hard-blocks all SMTP sends."""
    from email.message import EmailMessage

    excel_path = _write_team_excel(tmp_path / "team_smtp.xlsx")
    invite_dir = tmp_path / "smtp_invites"
    gist_sim = MockGistBackend()

    dispatched: list[EmailMessage] = []

    async def fake_smtp_sender(msg: EmailMessage, _cfg: AppSettings) -> None:
        dispatched.append(msg)

    # When SMTP_SEND_ENABLED=true locally, run_init_draw automatically sends to participants
    settings = AppSettings(
        app_env=AppEnv.TEST,
        github_gist_id_test=gist_sim.gist_id,
        master_encryption_key=SecretStr("m" * 40),
        deterministic_seed=101,
        smtp_send_enabled=True,
        smtp_host="smtp.example.com",
        smtp_port=587,
        test_safe_recipient_override="sandbox-inbox@example.com",
    )

    res = await run_init_draw(
        excel_path=excel_path,
        output_dir=invite_dir,
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=gist_sim.make_repo(master_key="m" * 40),
        smtp_sender_fn=fake_smtp_sender,
    )
    assert res.drafted_count == 4
    assert res.sent_count == 4
    assert len(dispatched) == 4
    # Transmitted SMTP messages must NOT carry X-Unsent, whereas saved .eml drafts retain X-Unsent=1
    assert all(m["X-Unsent"] is None for m in dispatched)
    assert all(m["To"] == "sandbox-inbox@example.com" for m in dispatched)
    saved_eml = BytesParser(policy=policy.default).parsebytes(
        next(invite_dir.glob("*.eml")).read_bytes()
    )
    assert saved_eml["X-Unsent"] == "1"

    # Passing draft_only=True suppresses SMTP even when SMTP_SEND_ENABLED=true
    dispatched.clear()
    res_draft_only = await run_init_draw(
        excel_path=excel_path,
        output_dir=tmp_path / "draft_only_invites",
        settings=settings,
        force_reinitialize=True,
        draft_only=True,
        pbkdf2_iterations=1_000,
        repository=gist_sim.make_repo(master_key="m" * 40),
        smtp_sender_fn=fake_smtp_sender,
    )
    assert res_draft_only.sent_count == 0
    assert len(dispatched) == 0

    # On Render (RENDER=true), mail sending is strictly forbidden even if called directly
    monkeypatch.setenv("RENDER", "true")
    sample_msg = build_invite_pin_email(
        giver_name="johndoe",
        giver_email="johndoe@example.com",
        pin="AbCdEf12",
        settings=settings,
    )
    with pytest.raises(RuntimeError, match="Render"):
        await send_messages_via_smtp([sample_msg], settings, sender_fn=fake_smtp_sender)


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
