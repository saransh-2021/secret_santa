"""Branded crimson-and-cream .eml drafter and Desktop Classic Outlook COM automation."""

from __future__ import annotations

import asyncio
import importlib
import os
import re
import zipfile
from collections.abc import Callable, Sequence
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from typing import Protocol

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.constants import (
    BRAND_CREAM,
    BRAND_CRIMSON,
    BRAND_FOREST,
    HTTP_CONNECT_TIMEOUT,
    HTTP_POOL_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    OUTLOOK_OL_MAIL_ITEM,
    RENDER_PLATFORM_ENV,
    TRUTHY_ENV_VALUES,
    OutlookMode,
    ParticipantStatus,
)
from app.models.domain import EncryptedEntry, RecipientPayload
from app.settings import AppSettings

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

_EMAIL_JINJA_ENV = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_filename_slug(raw: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("_", raw).strip("_")
    return cleaned[:48] or "participant"


def _resolve_target_recipient(original_email: str, settings: AppSettings) -> str:
    if settings.is_test and settings.test_safe_recipient_override.strip():
        return settings.test_safe_recipient_override.strip()
    return original_email


def build_invite_pin_email(
    *,
    giver_name: str,
    giver_email: str,
    pin: str,
    settings: AppSettings,
) -> EmailMessage:
    """Build an RFC-compliant multipart EmailMessage with the participant's Base62 PIN."""
    template = _EMAIL_JINJA_ENV.get_template("emails/invite_pin.html")
    portal_url = settings.portal_base_url.rstrip("/") + "/"
    html_body = template.render(
        event_title=settings.event_title,
        giver_name=giver_name,
        pin=pin,
        portal_url=portal_url,
        budget_label=settings.budget_label,
        dispatch_date_label=settings.dispatch_date_label,
        reveal_date_label=settings.reveal_date_label,
        brand_crimson=BRAND_CRIMSON,
        brand_cream=BRAND_CREAM,
        brand_forest=BRAND_FOREST,
        is_test=settings.is_test,
    )

    plain_body = (
        f"Hi {giver_name},\n\n"
        f"Welcome to {settings.event_title}!\n"
        f"Your Private PIN: {pin}\n"
        f"Unwrap your match at: {portal_url}\n\n"
        f"Budget: {settings.budget_label}\n"
        f"Dispatch by: {settings.dispatch_date_label} | Reveal: {settings.reveal_date_label}\n"
    )

    subject_prefix = "[TEST] " if settings.is_test else ""
    msg = EmailMessage()
    msg["Subject"] = f"{subject_prefix}{settings.event_title} — Your Private Reveal PIN"
    msg["To"] = _resolve_target_recipient(giver_email, settings)
    msg["X-Unsent"] = "1"
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    return msg


def build_direct_reveal_email(
    *,
    giver_name: str,
    giver_email: str,
    recipient: RecipientPayload,
    settings: AppSettings,
) -> EmailMessage:
    """Build a direct fallback reveal EmailMessage for an unrevealed participant."""
    template = _EMAIL_JINJA_ENV.get_template("emails/direct_reveal.html")
    html_body = template.render(
        event_title=settings.event_title,
        giver_name=giver_name,
        recipient=recipient,
        budget_label=settings.budget_label,
        dispatch_date_label=settings.dispatch_date_label,
        reveal_date_label=settings.reveal_date_label,
        brand_crimson=BRAND_CRIMSON,
        brand_cream=BRAND_CREAM,
        brand_forest=BRAND_FOREST,
        is_test=settings.is_test,
    )

    lines = [
        f"Hi {giver_name},",
        "",
        f"You are Secret Santa for: {recipient.name}",
    ]
    if recipient.interests:
        lines.append(f"Interests (helpful hint): {recipient.interests}")
    if recipient.please_avoid:
        lines.append(f"Please Avoid: {recipient.please_avoid}")
    lines.extend(
        [
            f"Email-id: {recipient.email}",
            f"Delivery Address: {recipient.address}",
            f"Phone Number: {recipient.phone}",
            "",
            f"Budget: {settings.budget_label} | Dispatch: {settings.dispatch_date_label} | "
            f"Reveal: {settings.reveal_date_label}",
        ]
    )

    subject_prefix = "[TEST] " if settings.is_test else ""
    msg = EmailMessage()
    msg["Subject"] = f"{subject_prefix}{settings.event_title} — Your Secret Santa Match"
    msg["To"] = _resolve_target_recipient(giver_email, settings)
    msg["X-Unsent"] = "1"
    msg.set_content("\n".join(lines))
    msg.add_alternative(html_body, subtype="html")
    return msg


def build_reminder_email(
    *,
    giver_name: str,
    giver_email: str,
    pin: str | None,
    has_revealed: bool,
    settings: AppSettings,
) -> EmailMessage:
    """Build an individualistic Secret Santa reminder EmailMessage."""
    template = _EMAIL_JINJA_ENV.get_template("emails/reminder.html")
    portal_url = settings.portal_base_url.rstrip("/") + "/"
    html_body = template.render(
        event_title=settings.event_title,
        giver_name=giver_name,
        pin=pin,
        has_revealed=has_revealed,
        portal_url=portal_url,
        dispatch_date_label=settings.dispatch_date_label,
        brand_crimson=BRAND_CRIMSON,
        brand_cream=BRAND_CREAM,
        brand_forest=BRAND_FOREST,
        is_test=settings.is_test,
    )

    lines = [f"Hi {giver_name},", ""]
    if has_revealed:
        lines.extend(
            [
                "Thank you for unwrapping your Secret Santa match!",
                f"Portal Link: {portal_url}",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "We noticed you haven't unwrapped your Secret Santa match on the portal yet!",
                "Please check your match now and start sending your gift.",
            ]
        )
        if pin:
            lines.append(f"Your Private PIN: {pin}")
        lines.extend([f"Unwrap your match at: {portal_url}", ""])

    lines.extend(
        [
            f"Make sure the gift arrives by {settings.dispatch_date_label}.",
            "",
            "Key detail while ordering:",
            "- Enter the receiver's name, address and phone number as the delivery details.",
            "- Make sure your identity is not revealed and that you are their Santa. "
            "Don't add your name, number or any message that gives you away.",
            "",
            "If anything doesn't work or you have questions, message me.",
            "Happy gifting!",
        ]
    )

    subject_prefix = "[TEST] " if settings.is_test else ""
    msg = EmailMessage()
    msg["Subject"] = f"{subject_prefix}{settings.event_title} — Secret Santa Reminder"
    msg["To"] = _resolve_target_recipient(giver_email, settings)
    msg["X-Unsent"] = "1"
    msg.set_content("\n".join(lines))
    msg.add_alternative(html_body, subtype="html")
    return msg


def build_dispatch_reminder_email(
    *,
    giver_name: str,
    giver_email: str,
    pin: str | None,
    has_revealed: bool,
    dispatched: bool | None,
    settings: AppSettings,
) -> EmailMessage:
    """Build an urgent gift-dispatch reminder EmailMessage for undispatched participants."""
    template = _EMAIL_JINJA_ENV.get_template("emails/dispatch_reminder.html")
    portal_url = settings.portal_base_url.rstrip("/") + "/"
    html_body = template.render(
        event_title=settings.event_title,
        giver_name=giver_name,
        pin=pin,
        has_revealed=has_revealed,
        dispatched=dispatched,
        portal_url=portal_url,
        dispatch_date_label=settings.dispatch_date_label,
        brand_crimson=BRAND_CRIMSON,
        brand_cream=BRAND_CREAM,
        brand_forest=BRAND_FOREST,
        is_test=settings.is_test,
    )

    lines = [f"Hi {giver_name},", ""]
    if dispatched is False:
        lines.append(
            "You marked your Secret Santa gift status as 'No, Not Dispatched Yet'. "
            "Please send your gift as soon as possible!"
        )
    elif has_revealed:
        lines.append(
            "We haven't received your gift dispatch confirmation yet! "
            "Please send your Secret Santa gift as soon as possible."
        )
    else:
        lines.append(
            "You haven't unwrapped your Secret Santa match or confirmed dispatch yet! "
            "Please open your match right away and send your gift as soon as possible."
        )

    if pin:
        lines.append(f"Your Private PIN: {pin}")
    lines.extend(
        [
            f"Portal Link: {portal_url}",
            "",
            f"Target arrival deadline: {settings.dispatch_date_label} — please ship ASAP!",
            "Once sent, open the portal and click 'Yes, I've Dispatched It!' to confirm.",
            "",
            "Happy gifting!",
        ]
    )

    subject_prefix = "[TEST] " if settings.is_test else ""
    msg = EmailMessage()
    msg["Subject"] = (
        f"{subject_prefix}{settings.event_title} — Urgent: Please Dispatch Your Gift ASAP"
    )
    msg["To"] = _resolve_target_recipient(giver_email, settings)
    msg["X-Unsent"] = "1"
    msg.set_content("\n".join(lines))
    msg.add_alternative(html_body, subtype="html")
    return msg


def load_pins_from_invite_dir(invites_dir: Path | None) -> dict[str, str]:
    """Load previously generated Base62 PINs by giver_id from local invite .eml files."""
    if invites_dir is None or not invites_dir.exists():
        return {}
    pins_by_giver_id: dict[str, str] = {}
    for eml_path in sorted(invites_dir.glob("*_invite.eml")):
        match = re.search(r"_(p_\d{3})_invite\.eml$", eml_path.name)
        if not match:
            continue
        giver_id = match.group(1)
        parsed = BytesParser(policy=policy.default).parsebytes(eml_path.read_bytes())
        plain_part = parsed.get_body(preferencelist=("plain",))
        if plain_part is None:
            continue
        content = str(plain_part.get_content())
        pin_match = re.search(r"Your Private PIN:\s*([A-Za-z0-9]+)", content)
        if pin_match:
            pins_by_giver_id[giver_id] = pin_match.group(1).strip()
    return pins_by_giver_id


def _write_eml_sync(file_path: Path, payload: bytes) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(payload)


async def draft_invite_eml_files(
    *,
    entries: Sequence[EncryptedEntry],
    pins_by_giver_id: dict[str, str],
    output_dir: Path,
    settings: AppSettings,
) -> list[tuple[Path, EmailMessage]]:
    """Write initial Base62 PIN invite .eml files locally without sending network mail."""
    written: list[tuple[Path, EmailMessage]] = []
    for idx, entry in enumerate(entries, start=1):
        pin = pins_by_giver_id[entry.giver_id]
        msg = build_invite_pin_email(
            giver_name=entry.giver_name,
            giver_email=entry.giver_email,
            pin=pin,
            settings=settings,
        )
        slug = _safe_filename_slug(entry.giver_id)
        eml_path = output_dir / f"{idx:03d}_{slug}_invite.eml"
        await asyncio.to_thread(_write_eml_sync, eml_path, msg.as_bytes())
        written.append((eml_path, msg))
    return written


async def draft_direct_reveal_eml_files(
    *,
    items: Sequence[tuple[EncryptedEntry, RecipientPayload]],
    output_dir: Path,
    settings: AppSettings,
) -> list[tuple[Path, EmailMessage]]:
    """Write direct reveal .eml draft files ONLY for targeted unrevealed participants."""
    written: list[tuple[Path, EmailMessage]] = []
    for idx, (entry, recipient) in enumerate(items, start=1):
        msg = build_direct_reveal_email(
            giver_name=entry.giver_name,
            giver_email=entry.giver_email,
            recipient=recipient,
            settings=settings,
        )
        slug = _safe_filename_slug(entry.giver_id)
        eml_path = output_dir / f"{idx:03d}_{slug}_direct_reveal.eml"
        await asyncio.to_thread(_write_eml_sync, eml_path, msg.as_bytes())
        written.append((eml_path, msg))
    return written


async def draft_reminder_eml_files(
    *,
    entries: Sequence[EncryptedEntry],
    pins_by_giver_id: dict[str, str],
    output_dir: Path,
    settings: AppSettings,
) -> list[tuple[Path, EmailMessage]]:
    """Write individualistic reminder .eml draft files without altering reveal status."""
    written: list[tuple[Path, EmailMessage]] = []
    for idx, entry in enumerate(entries, start=1):
        msg = build_reminder_email(
            giver_name=entry.giver_name,
            giver_email=entry.giver_email,
            pin=pins_by_giver_id.get(entry.giver_id),
            has_revealed=entry.status == ParticipantStatus.REVEALED,
            settings=settings,
        )
        slug = _safe_filename_slug(entry.giver_id)
        eml_path = output_dir / f"{idx:03d}_{slug}_reminder.eml"
        await asyncio.to_thread(_write_eml_sync, eml_path, msg.as_bytes())
        written.append((eml_path, msg))
    return written


async def draft_dispatch_reminder_eml_files(
    *,
    entries: Sequence[EncryptedEntry],
    pins_by_giver_id: dict[str, str],
    output_dir: Path,
    settings: AppSettings,
) -> list[tuple[Path, EmailMessage]]:
    """Write urgent gift-dispatch reminder .eml draft files for undispatched participants."""
    written: list[tuple[Path, EmailMessage]] = []
    for idx, entry in enumerate(entries, start=1):
        msg = build_dispatch_reminder_email(
            giver_name=entry.giver_name,
            giver_email=entry.giver_email,
            pin=pins_by_giver_id.get(entry.giver_id),
            has_revealed=entry.status == ParticipantStatus.REVEALED,
            dispatched=entry.dispatched,
            settings=settings,
        )
        slug = _safe_filename_slug(entry.giver_id)
        eml_path = output_dir / f"{idx:03d}_{slug}_dispatch_reminder.eml"
        await asyncio.to_thread(_write_eml_sync, eml_path, msg.as_bytes())
        written.append((eml_path, msg))
    return written


def _is_render_runtime() -> bool:
    """Return True when running inside the hosted Render web platform."""
    return os.environ.get(RENDER_PLATFORM_ENV, "").strip().lower() in TRUTHY_ENV_VALUES


class OutlookMailItemProtocol(Protocol):
    """Typed protocol for a Desktop Outlook MailItem COM object."""

    To: str
    Subject: str
    Body: str
    HTMLBody: str

    def Save(self) -> None:  # noqa: N802
        """Save mail item to the user's Outlook Drafts folder."""

    def Send(self) -> None:  # noqa: N802
        """Queue and send mail item via the user's authenticated Outlook session."""


class OutlookApplicationProtocol(Protocol):
    """Typed protocol for the Desktop Outlook Application COM object."""

    def CreateItem(self, item_type: int) -> OutlookMailItemProtocol:  # noqa: N802
        """Create a new Outlook item (0 = olMailItem)."""


OutlookAppFactory = Callable[[], OutlookApplicationProtocol]


def _extract_plain_and_html(message: EmailMessage) -> tuple[str, str]:
    parsed = BytesParser(policy=policy.default).parsebytes(message.as_bytes())
    plain_part = parsed.get_body(preferencelist=("plain",))
    html_part = parsed.get_body(preferencelist=("html",))
    plain_text = str(plain_part.get_content()) if plain_part is not None else ""
    html_text = str(html_part.get_content()) if html_part is not None else ""
    return plain_text, html_text


def _dispatch_outlook_sync(
    messages: Sequence[EmailMessage],
    mode: OutlookMode,
    app_factory: OutlookAppFactory | None,
) -> int:
    coinit_done = False
    pythoncom_mod: object | None = None
    if app_factory is None:
        try:
            pythoncom_mod = importlib.import_module("pythoncom")
            win32_client = importlib.import_module("win32com.client")
        except ImportError as exc:
            msg = (
                "Desktop Outlook automation requires Windows + pywin32 installed "
                "('uv pip install pywin32')."
            )
            raise RuntimeError(msg) from exc

        co_init = getattr(pythoncom_mod, "CoInitialize", None)
        if callable(co_init):
            co_init()
            coinit_done = True
        dispatch_fn = getattr(win32_client, "Dispatch")  # noqa: B009
        outlook_app: OutlookApplicationProtocol = dispatch_fn("Outlook.Application")
    else:
        outlook_app = app_factory()

    try:
        processed = 0
        for email_msg in messages:
            plain_body, html_body = _extract_plain_and_html(email_msg)
            item = outlook_app.CreateItem(OUTLOOK_OL_MAIL_ITEM)
            item.To = str(email_msg["To"] or "")
            item.Subject = str(email_msg["Subject"] or "")
            item.Body = plain_body
            if html_body:
                item.HTMLBody = html_body

            if mode == OutlookMode.DRAFTS:
                item.Save()
            elif mode == OutlookMode.SEND:
                item.Send()
            processed += 1
        return processed
    finally:
        if coinit_done and pythoncom_mod is not None:
            co_uninit = getattr(pythoncom_mod, "CoUninitialize", None)
            if callable(co_uninit):
                co_uninit()


async def dispatch_messages_via_outlook(
    messages: Sequence[EmailMessage],
    *,
    mode: OutlookMode,
    app_factory: OutlookAppFactory | None = None,
) -> int:
    """Create Drafts or Send participant mails via Desktop Classic Outlook (local Windows only)."""
    if mode == OutlookMode.NONE:
        return 0
    if _is_render_runtime():
        msg = "Desktop Outlook automation is strictly disabled on the Render platform."
        raise RuntimeError(msg)
    return await asyncio.to_thread(_dispatch_outlook_sync, messages, mode, app_factory)


def build_eml_zip_bytes(
    named_messages: Sequence[tuple[str, EmailMessage]],
) -> bytes:
    """Bundle named EmailMessage objects into an in-memory .zip archive for browser download."""
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for filename, email_msg in named_messages:
            safe_name = Path(filename).name
            zf.writestr(safe_name, email_msg.as_bytes())
    return buffer.getvalue()


async def dispatch_messages_via_google_script(
    messages: Sequence[EmailMessage],
    *,
    webhook_url: str,
    webhook_secret: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Send HTML/plain emails online over HTTPS (port 443) via a Google Apps Script Web App."""
    cleaned_url = webhook_url.strip()
    cleaned_secret = webhook_secret.strip()
    if not cleaned_url or not cleaned_secret:
        msg = "Google Apps Script webhook URL and secret must both be configured."
        raise RuntimeError(msg)
    if not messages:
        return 0

    serialized_msgs: list[dict[str, str]] = []
    for email_msg in messages:
        plain_body, html_body = _extract_plain_and_html(email_msg)
        serialized_msgs.append(
            {
                "to": str(email_msg["To"] or ""),
                "subject": str(email_msg["Subject"] or ""),
                "plain_body": plain_body,
                "html_body": html_body,
            }
        )

    payload = {
        "secret": cleaned_secret,
        "messages": serialized_msgs,
    }
    timeout = httpx.Timeout(
        connect=HTTP_CONNECT_TIMEOUT,
        read=HTTP_READ_TIMEOUT * 2,
        write=HTTP_WRITE_TIMEOUT,
        pool=HTTP_POOL_TIMEOUT,
    )
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            follow_redirects=True,
        ) as client:
            response = await client.post(cleaned_url, json=payload)
    except httpx.HTTPError as exc:
        msg = f"Google Apps Script webhook network error ({type(exc).__name__})."
        raise RuntimeError(msg) from exc

    if response.status_code != HTTPStatus.OK:
        msg = f"Google Apps Script webhook failed with HTTP {response.status_code}."
        raise RuntimeError(msg)

    try:
        data = response.json()
    except ValueError as exc:
        msg = "Google Apps Script webhook returned non-JSON response."
        raise RuntimeError(msg) from exc

    if not isinstance(data, dict) or data.get("ok") is not True:
        err_detail = data.get("error", "unknown error") if isinstance(data, dict) else "invalid"
        msg = f"Google Apps Script webhook rejected request: {err_detail}"
        raise RuntimeError(msg)

    sent_raw = data.get("sent_count", len(serialized_msgs))
    return int(sent_raw) if isinstance(sent_raw, int) else len(serialized_msgs)
