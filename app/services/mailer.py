"""Branded crimson-and-cream HTML .eml drafter and optional fail-safe async SMTP sender."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from email.message import EmailMessage
from pathlib import Path

import aiosmtplib
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.constants import (
    BRAND_CREAM,
    BRAND_CRIMSON,
    BRAND_FOREST,
    HTTP_CONNECT_TIMEOUT,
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
        f"Your Private Base62 PIN: {pin}\n"
        f"Unwrap your match at: {portal_url}\n\n"
        f"Budget: {settings.budget_label}\n"
        f"Dispatch by: {settings.dispatch_date_label} | Reveal: {settings.reveal_date_label}\n"
    )

    subject_prefix = "[TEST] " if settings.is_test else ""
    msg = EmailMessage()
    msg["Subject"] = f"{subject_prefix}{settings.event_title} — Your Private Reveal PIN"
    msg["From"] = settings.smtp_sender_email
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
    msg["From"] = settings.smtp_sender_email
    msg["To"] = _resolve_target_recipient(giver_email, settings)
    msg["X-Unsent"] = "1"
    msg.set_content("\n".join(lines))
    msg.add_alternative(html_body, subtype="html")
    return msg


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


SmtpSenderCallable = Callable[[EmailMessage, AppSettings], Awaitable[None]]


async def _default_smtp_send(message: EmailMessage, settings: AppSettings) -> None:
    del message["X-Unsent"]
    await aiosmtplib.send(
        message,
        hostname=settings.smtp_host,
        port=settings.smtp_port,
        username=settings.smtp_username or None,
        password=settings.smtp_password.get_secret_value() or None,
        start_tls=settings.smtp_use_tls,
        timeout=HTTP_CONNECT_TIMEOUT,
    )


async def send_messages_via_smtp(
    messages: Sequence[EmailMessage],
    settings: AppSettings,
    *,
    sender_fn: SmtpSenderCallable | None = None,
) -> int:
    """Send messages over SMTP ONLY when explicitly enabled in both settings and CLI."""
    if not settings.smtp_send_enabled:
        msg = "SMTP sending is disabled in settings (SMTP_SEND_ENABLED=false)."
        raise RuntimeError(msg)
    if not settings.smtp_host.strip() and sender_fn is None:
        msg = "SMTP_HOST must be configured when SMTP sending is enabled."
        raise RuntimeError(msg)

    dispatch = sender_fn or _default_smtp_send
    sent = 0
    for email_msg in messages:
        await dispatch(email_msg, settings)
        sent += 1
    return sent
