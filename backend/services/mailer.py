"""Branded crimson-and-cream .eml drafter and Desktop Classic Outlook COM automation."""

from __future__ import annotations

import asyncio
import base64
import re
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, formataddr, make_msgid
from http import HTTPStatus
from io import BytesIO
from pathlib import Path

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape

from backend.constants import (
    BRAND_CREAM,
    BRAND_CRIMSON,
    BRAND_FOREST,
    CHECK_IN_SPECS,
    DISPATCH_BUTTON_TEXT,
    DRAFT_STEMS,
    HTTP_READ_TIMEOUT,
    MAX_DOWNLOAD_SLUG_LENGTH,
    ROUTE_FORGOT_PIN,
    ROUTE_INDEX,
    ROUTE_RECOVER_PIN,
    SECONDS_PER_DAY,
    CheckInPurpose,
    EmailCampaignKind,
    OutlookMode,
    ParticipantStatus,
    ParticipantText,
)
from backend.email.exceptions import EmailConfigurationError as EmailConfigurationError
from backend.email.exceptions import (
    PartialDeliveryError as PartialDeliveryError,
)
from backend.email.exceptions import SeedBlocksMailError as SeedBlocksMailError
from backend.email.interface import OutlookAppFactory as OutlookAppFactory
from backend.models.domain import EncryptedEntry, RecipientPayload
from backend.security.check_in_email import create_check_in_update_link
from backend.security.sanitize import validate_and_normalize_email, validate_https_webhook_url
from backend.services.outbound_http import outbound_timeout
from backend.services.progress import track
from backend.settings import AppSettings

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

_EMAIL_JINJA_ENV = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass(frozen=True)
class EmailAttachment:
    """One in-memory MIME attachment; the queue stores no attachment bytes."""

    filename: str
    content_type: str
    data: bytes


@dataclass(frozen=True)
class PreparedEmail:
    """Structured email payload avoiding redundant MIME serialization/parsing."""

    to: str
    subject: str
    plain_body: str
    html_body: str
    attachments: tuple[EmailAttachment, ...] = ()
    recipients: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Validate and normalize every address, then derive canonical display forms."""
        raw_recipients = self.recipients or (self.to,)
        normalized = tuple(validate_and_normalize_email(value) for value in raw_recipients)
        if not normalized:
            raise ValueError("Email must have at least one recipient.")
        object.__setattr__(self, "recipients", normalized)
        object.__setattr__(self, "to", ", ".join(normalized))

    @property
    def outlook_to(self) -> str:
        """Return the recipient separator required by Classic Outlook COM."""
        return "; ".join(self.recipients)

    def to_email_message(self) -> EmailMessage:
        """Construct an RFC-compliant multipart EmailMessage (marked X-Unsent: 1)."""
        msg = EmailMessage()
        msg["Subject"] = self.subject
        msg["To"] = self.to
        msg["X-Unsent"] = "1"
        msg.set_content(self.plain_body)
        msg.add_alternative(self.html_body, subtype="html")
        for attachment in self.attachments:
            maintype, _, subtype = attachment.content_type.partition("/")
            msg.add_attachment(
                attachment.data,
                maintype=maintype,
                subtype=subtype,
                filename=attachment.filename,
            )
        return msg

    def to_smtp_message(self, *, sender_email: str, sender_name: str) -> EmailMessage:
        """Construct an outbound RFC 5322 MIME message without draft-only headers."""
        sender = validate_and_normalize_email(sender_email)
        recipients = tuple(validate_and_normalize_email(value) for value in self.recipients)
        for label, value in (
            ("subject", self.subject),
            ("sender_name", sender_name),
        ):
            if "\r" in value or "\n" in value or "\x00" in value:
                raise ValueError(f"Email {label} contains forbidden control characters.")
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = formataddr((sender_name.strip(), sender))
        message["To"] = ", ".join(recipients)
        message["Subject"] = self.subject
        message["Date"] = format_datetime(datetime.now(UTC))
        message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2])
        message.set_content(self.plain_body)
        message.add_alternative(self.html_body, subtype="html")
        for attachment in self.attachments:
            maintype, _, subtype = attachment.content_type.partition("/")
            message.add_attachment(
                attachment.data,
                maintype=maintype,
                subtype=subtype,
                filename=attachment.filename,
            )
        return message

    def as_bytes(self) -> bytes:
        """Serialize as RFC-compliant .eml bytes."""
        return self.to_email_message().as_bytes()


type MailMessageInput = PreparedEmail | EmailMessage


def safe_filename_slug(raw: str) -> str:
    """Sanitize an identifier into a filesystem- and zip-safe filename slug."""
    cleaned = _SAFE_SLUG_RE.sub("_", raw).strip("_")
    return cleaned[:MAX_DOWNLOAD_SLUG_LENGTH] or "participant"


def draft_filename(index: int, giver_id: str, kind: EmailCampaignKind) -> str:
    """Use identical safe participant filenames in local and archived campaigns."""
    return f"{index:03d}_{safe_filename_slug(giver_id)}_{DRAFT_STEMS[kind]}.eml"


def _resolve_target_recipients(
    original_emails: Sequence[str], settings: AppSettings
) -> tuple[str, ...]:
    """Validate recipient lists and collapse all test mail to the safe override inbox."""
    normalized = tuple(validate_and_normalize_email(value) for value in original_emails)
    if settings.is_test and settings.test_safe_recipient_override.strip():
        return (validate_and_normalize_email(settings.test_safe_recipient_override),)
    return normalized


def _render_prepared_email(
    *,
    giver_email: str | None = None,
    recipient_emails: Sequence[str] = (),
    subject_suffix: str,
    plain_body: str,
    template_name: str,
    context: Mapping[str, object],
    settings: AppSettings,
    attachments: tuple[EmailAttachment, ...] = (),
) -> PreparedEmail:
    template = _EMAIL_JINJA_ENV.get_template(template_name)
    html_body = template.render(
        ParticipantText=ParticipantText,
        event_title=settings.event_title,
        brand_crimson=BRAND_CRIMSON,
        brand_cream=BRAND_CREAM,
        brand_forest=BRAND_FOREST,
        is_test=settings.is_test,
        **context,
    )
    subject_prefix = "[TEST] " if settings.is_test else ""
    originals = tuple(recipient_emails) or ((giver_email,) if giver_email else ())
    recipients = _resolve_target_recipients(originals, settings)
    return PreparedEmail(
        to=recipients[0] if recipients else "",
        recipients=recipients,
        subject=f"{subject_prefix}{settings.event_title} — {subject_suffix}",
        plain_body=plain_body,
        html_body=html_body,
        attachments=attachments,
    )


def prepare_invite_pin_email(
    *,
    giver_name: str,
    giver_email: str,
    pin: str,
    settings: AppSettings,
) -> PreparedEmail:
    """Prepare a participant's initial PIN invitation email."""
    portal_url = settings.email_portal_url(ROUTE_INDEX)
    plain_body = (
        f"Hi {giver_name},\n\n"
        f"Welcome to {settings.event_title}!\n"
        f"Your Private PIN: {pin}\n"
        f"Unwrap your match at: {portal_url}\n\n"
        f"Budget: {settings.budget_label}\n"
        f"Dispatch by: {settings.dispatch_date_label} | "
        f"Arrive by: {settings.arrival_date_label} | "
        f"Reveal: {settings.reveal_date_label}\n"
    )
    return _render_prepared_email(
        giver_email=giver_email,
        subject_suffix="Your Private Reveal PIN",
        plain_body=plain_body,
        template_name="emails/invite_pin.html",
        context={
            "giver_name": giver_name,
            "pin": pin,
            "portal_url": portal_url,
            "budget_label": settings.budget_label,
            "dispatch_date_label": settings.dispatch_date_label,
            "arrival_date_label": settings.arrival_date_label,
            "reveal_date_label": settings.reveal_date_label,
        },
        settings=settings,
    )


def build_invite_pin_email(
    *,
    giver_name: str,
    giver_email: str,
    pin: str,
    settings: AppSettings,
) -> EmailMessage:
    """Build an RFC-compliant multipart EmailMessage with the participant's PIN."""
    return prepare_invite_pin_email(
        giver_name=giver_name,
        giver_email=giver_email,
        pin=pin,
        settings=settings,
    ).to_email_message()


def prepare_direct_reveal_email(
    *,
    giver_name: str,
    giver_email: str,
    recipient: RecipientPayload,
    settings: AppSettings,
) -> PreparedEmail:
    """Prepare a direct fallback reveal email for an unrevealed participant."""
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
            f"Arrive by: {settings.arrival_date_label} | Reveal: {settings.reveal_date_label}",
        ]
    )
    return _render_prepared_email(
        giver_email=giver_email,
        subject_suffix="Your Secret Santa Match",
        plain_body="\n".join(lines),
        template_name="emails/direct_reveal.html",
        context={
            "giver_name": giver_name,
            "recipient": recipient,
            "budget_label": settings.budget_label,
            "dispatch_date_label": settings.dispatch_date_label,
            "arrival_date_label": settings.arrival_date_label,
            "reveal_date_label": settings.reveal_date_label,
        },
        settings=settings,
    )


def build_direct_reveal_email(
    *,
    giver_name: str,
    giver_email: str,
    recipient: RecipientPayload,
    settings: AppSettings,
) -> EmailMessage:
    """Build a direct fallback reveal EmailMessage for an unrevealed participant."""
    return prepare_direct_reveal_email(
        giver_name=giver_name,
        giver_email=giver_email,
        recipient=recipient,
        settings=settings,
    ).to_email_message()


def prepare_reminder_email(
    *,
    giver_name: str,
    giver_email: str,
    pin: str | None,
    has_revealed: bool,
    settings: AppSettings,
    arrival_date_label: str | None = None,
) -> PreparedEmail:
    """Prepare an individualistic Secret Santa reminder email."""
    arrival = settings.target_arrival(arrival_date_label)
    portal_url = settings.email_portal_url(ROUTE_INDEX)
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
            f"Dispatch by: {settings.dispatch_date_label}.",
            f"Make sure the gift arrives by {arrival}.",
            f"Reveal day: {settings.reveal_date_label}.",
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
    return _render_prepared_email(
        giver_email=giver_email,
        subject_suffix=ParticipantText.REMINDER,
        plain_body="\n".join(lines),
        template_name="emails/reminder.html",
        context={
            "giver_name": giver_name,
            "pin": pin,
            "has_revealed": has_revealed,
            "portal_url": portal_url,
            "dispatch_date_label": settings.dispatch_date_label,
            "arrival_date_label": arrival,
            "reveal_date_label": settings.reveal_date_label,
        },
        settings=settings,
    )


def build_reminder_email(
    *,
    giver_name: str,
    giver_email: str,
    pin: str | None,
    has_revealed: bool,
    settings: AppSettings,
) -> EmailMessage:
    """Build an individualistic Secret Santa reminder EmailMessage."""
    return prepare_reminder_email(
        giver_name=giver_name,
        giver_email=giver_email,
        pin=pin,
        has_revealed=has_revealed,
        settings=settings,
    ).to_email_message()


def prepare_reveal_day_email(
    *,
    giver_email: str,
    settings: AppSettings,
) -> PreparedEmail:
    """Prepare a Reveal Day announcement without exposing any pairing information."""
    lines = [
        "Hello Secret Santa,",
        "",
        f"Secret Santas will be revealed on {settings.reveal_date_label}.",
        "Open the portal on Reveal Day and celebrate with the team.",
    ]
    return _render_prepared_email(
        giver_email=giver_email,
        subject_suffix="Reveal Day is coming",
        plain_body="\n".join(lines),
        template_name="emails/reveal_day.html",
        context={"reveal_date_label": settings.reveal_date_label},
        settings=settings,
    )


def prepare_event_thank_you_email(
    *,
    participant_emails: Sequence[str],
    settings: AppSettings,
) -> PreparedEmail:
    """Prepare one shared closing email for all participants in a bounded chunk."""
    lines = [
        "Hello Secret Santas,",
        "",
        "Thank you for making this Secret Santa event a joyful one for everyone.",
        "Your thoughtful gifting and participation made the celebration possible.",
    ]
    return _render_prepared_email(
        recipient_emails=participant_emails,
        subject_suffix="Thank you for joining the celebration",
        plain_body="\n".join(lines),
        template_name="emails/event_thank_you.html",
        context={},
        settings=settings,
    )


def prepare_thank_you_email(
    *,
    santa: EncryptedEntry,
    recipient_name: str,
    message: str | None,
    image_payloads: Sequence[bytes],
    settings: AppSettings,
) -> PreparedEmail:
    """Prepare one private thank-you email with optional note and JPEG attachments."""
    anonymity_notice = (
        f"Your identity remains private. {recipient_name} has not been told who their "
        "Secret Santa is."
    )
    if message or image_payloads:
        intro_copy = f"{recipient_name} sent a thank-you for your Secret Santa gift."
    else:
        intro_copy = f"{recipient_name} wanted to let you know that they loved the gift."
    lines = [f"Hi {santa.giver_name},", "", intro_copy, ""]
    if message:
        lines.extend([message, ""])
    if image_payloads:
        lines.append(
            f"{len(image_payloads)} photo{'s' if len(image_payloads) != 1 else ''} "
            f"{'are' if len(image_payloads) != 1 else 'is'} attached to this email."
        )
        lines.append("")
    lines.append(anonymity_notice)
    attachments = tuple(
        EmailAttachment(
            filename=f"thank-you-{index + 1}.jpg",
            content_type="image/jpeg",
            data=payload,
        )
        for index, payload in enumerate(image_payloads)
    )
    return _render_prepared_email(
        giver_email=santa.giver_email,
        subject_suffix=f"A thank-you from {recipient_name}",
        plain_body="\n".join(lines),
        template_name="emails/thank_you.html",
        context={
            "giver_name": santa.giver_name,
            "intro_copy": intro_copy,
            "thank_you_message": message,
            "attachment_count": len(attachments),
            "anonymity_notice": anonymity_notice,
        },
        settings=settings,
        attachments=attachments,
    )


def prepare_pin_recovery_email(
    *, entry: EncryptedEntry, token: str, settings: AppSettings
) -> PreparedEmail:
    """Prepare a one-use recovery URL, never the participant's PIN or match."""
    link = f"{settings.email_portal_url(ROUTE_RECOVER_PIN)}#{token}"
    minutes = settings.pin_recovery_minutes
    notice = (
        f"This link works once and expires in {minutes} minute{'s' if minutes != 1 else ''}. "
        "Do not forward it. If you did not request it, ignore this message."
    )
    return _render_prepared_email(
        giver_email=entry.giver_email,
        subject_suffix=ParticipantText.RECOVER_PIN,
        plain_body=f"{ParticipantText.RECOVER_PIN}:\n{link}\n\n{notice}",
        template_name="emails/recover_pin.html",
        context={"giver_name": entry.giver_name, "link": link, "notice": notice},
        settings=settings,
    )


def prepare_check_in_email(
    *,
    entry: EncryptedEntry,
    draw_id: str,
    settings: AppSettings,
    initial: bool,
    arrival_date_label: str | None = None,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
) -> PreparedEmail:
    """Render stage-specific copy with one no-answer-in-link unified confirmation."""
    arrival = settings.target_arrival(arrival_date_label)
    if purpose == CheckInPurpose.DISPATCH:
        title = ParticipantText.CHECK_IN if initial else ParticipantText.DISPATCH_REMINDER
        if initial:
            reminder = "Please let us know how your Secret Santa gift is coming along."
        elif entry.dispatched is False:
            reminder = (
                "You chose Not Dispatched Yet (No). Please send your gift as soon as possible."
            )
        elif entry.status == ParticipantStatus.REVEALED:
            reminder = "We have not received your gift dispatch confirmation yet."
        else:
            reminder = "You have not unwrapped your match or confirmed dispatch yet."
        question = "Have you dispatched your gift?"
        date_label = "Dispatch by"
        date_value = settings.dispatch_date_label
        arrival_label = "Target arrival"
        arrival_value = arrival
    else:
        title = ParticipantText.RECEIPT_CHECK_IN if initial else ParticipantText.RECEIPT_REMINDER
        if initial:
            reminder = "Please let us know whether your Secret Santa gift has arrived."
        elif entry.received is False:
            reminder = (
                "You marked your gift as Not Received Yet (No). Let us know as soon as it arrives."
            )
        else:
            reminder = "We have not heard whether your Secret Santa gift has arrived yet."
        question = "Have you received your gift?"
        date_label = "Expected by"
        date_value = arrival
        arrival_label = "Reveal"
        arrival_value = settings.reveal_date_label

    link = create_check_in_update_link(
        settings=settings,
        draw_id=draw_id,
        giver_id=entry.giver_id,
        purposes=(purpose,),
    )
    actions = [("Review and confirm", link, BRAND_FOREST, BRAND_FOREST)]
    spec = CHECK_IN_SPECS[purpose]
    portal = settings.email_portal_url(ROUTE_INDEX)
    forgot_pin = settings.email_portal_url(ROUTE_FORGOT_PIN)
    seconds = int(getattr(settings, spec.email_max_age_setting))
    days, remainder = divmod(seconds, SECONDS_PER_DAY)
    lifetime = f"{seconds} seconds" if remainder else f"{days} day{'s' if days != 1 else ''}"
    notice = f"Links expire after {lifetime}. Please do not forward this email."
    fallback = "For corrections or expired links, use your original invitation PIN in the portal."
    lines = [
        f"Hi {entry.giver_name},",
        "",
        reminder,
        "",
        question,
        "",
        f"Review and confirm: {link}",
    ]
    lines.extend(
        [
            "",
            f"{date_label}: {date_value}.",
            f"{arrival_label}: {arrival_value}.",
            *(
                [f"Reveal day: {settings.reveal_date_label}."]
                if purpose == CheckInPurpose.DISPATCH
                else []
            ),
            notice,
            "",
            fallback,
            f"{ParticipantText.PORTAL}: {portal}",
            f"{ParticipantText.FORGOT_PIN} {forgot_pin}",
        ]
    )
    return _render_prepared_email(
        giver_email=entry.giver_email,
        subject_suffix=question if initial else title,
        plain_body="\n".join(lines),
        template_name="emails/dispatch_reminder.html",
        context={
            "title": title,
            "giver_name": entry.giver_name,
            "reminder": reminder,
            "actions": actions,
            "dispatch_button_text": DISPATCH_BUTTON_TEXT,
            "question": question,
            "notice": notice,
            "fallback": fallback,
            "forgot_pin": forgot_pin,
            "portal_url": portal,
            "date_label": date_label,
            "date_value": date_value,
            "arrival_label": arrival_label,
            "arrival_date_label": arrival_value,
            "reveal_date_label": (
                settings.reveal_date_label if purpose == CheckInPurpose.DISPATCH else ""
            ),
        },
        settings=settings,
    )


def prepare_check_in_update_email(
    *,
    entry: EncryptedEntry,
    draw_id: str,
    settings: AppSettings,
    purposes: tuple[CheckInPurpose, ...],
    arrival_date_label: str | None = None,
) -> PreparedEmail:
    """Build one signed update email for the unresolved dispatch/receipt stages."""
    if not purposes:
        raise ValueError("At least one unresolved check-in is required.")
    arrival = settings.target_arrival(arrival_date_label)
    link = create_check_in_update_link(
        settings=settings,
        draw_id=draw_id,
        giver_id=entry.giver_id,
        purposes=purposes,
    )
    labels = [
        "Gift receipt" if purpose == CheckInPurpose.RECEIPT else "Gift dispatch"
        for purpose in purposes
    ]
    seconds = min(
        int(getattr(settings, CHECK_IN_SPECS[purpose].email_max_age_setting))
        for purpose in purposes
    )
    days, remainder = divmod(seconds, SECONDS_PER_DAY)
    lifetime = f"{seconds} seconds" if remainder else f"{days} day{'s' if days != 1 else ''}"
    notice = f"Links expire after {lifetime}. Please do not forward this email."
    fallback = "For corrections or expired links, use your original invitation PIN in the portal."
    portal = settings.email_portal_url(ROUTE_INDEX)
    forgot_pin = settings.email_portal_url(ROUTE_FORGOT_PIN)
    plain_lines = [
        f"Hi {entry.giver_name},",
        "",
        "Please update the remaining Secret Santa gift status items.",
        f"Open updates: {', '.join(labels)}.",
        "",
        f"Review and confirm updates: {link}",
        f"Expected by: {arrival}.",
        notice,
        "",
        fallback,
        f"{ParticipantText.PORTAL}: {portal}",
        f"{ParticipantText.FORGOT_PIN} {forgot_pin}",
    ]
    return _render_prepared_email(
        giver_email=entry.giver_email,
        subject_suffix=ParticipantText.CHECK_IN_UPDATE,
        plain_body="\n".join(plain_lines),
        template_name="emails/check_in_update.html",
        context={
            "giver_name": entry.giver_name,
            "open_labels": labels,
            "link": link,
            "arrival_date_label": arrival,
            "notice": notice,
            "fallback": fallback,
            "forgot_pin": forgot_pin,
            "portal_url": portal,
        },
        settings=settings,
    )


def prepare_dispatch_email(
    *,
    entry: EncryptedEntry,
    draw_id: str,
    settings: AppSettings,
    initial: bool,
    arrival_date_label: str | None = None,
) -> PreparedEmail:
    """Build a dispatch request or reminder without exposing the recipient's details."""
    return prepare_check_in_email(
        entry=entry,
        draw_id=draw_id,
        settings=settings,
        initial=initial,
        arrival_date_label=arrival_date_label,
        purpose=CheckInPurpose.DISPATCH,
    )


def load_pins_from_invite_dir(invites_dir: Path | None) -> dict[str, str]:
    """Load previously generated PINs by giver_id from local invite .eml files."""
    if invites_dir is None or not invites_dir.exists():
        return {}
    pins_by_giver_id: dict[str, str] = {}
    ending = f"_{DRAFT_STEMS[EmailCampaignKind.INVITES]}.eml"
    for eml_path in sorted(invites_dir.glob(f"*{ending}")):
        match = re.search(r"_(p_\d{3})$", eml_path.name.removesuffix(ending))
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


def _write_eml_batch_sync(
    named_emails: Sequence[tuple[str, PreparedEmail]],
    output_dir: Path,
) -> list[tuple[Path, EmailMessage]]:
    if not named_emails:
        return []
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[tuple[Path, EmailMessage]] = []
    for filename, prepared in track("Writing drafts", named_emails):
        safe_name = Path(filename).name
        eml_path = output_dir / safe_name
        msg = prepared.to_email_message()
        eml_path.write_bytes(msg.as_bytes())
        written.append((eml_path, msg))
    return written


async def write_prepared_eml_files(
    named_emails: Sequence[tuple[str, PreparedEmail]],
    output_dir: Path,
) -> list[tuple[Path, EmailMessage]]:
    """Write a batch of PreparedEmail items to output_dir off the async event loop."""
    return await asyncio.to_thread(_write_eml_batch_sync, named_emails, output_dir)


async def draft_invite_eml_files(
    *,
    entries: Sequence[EncryptedEntry],
    pins_by_giver_id: Mapping[str, str],
    output_dir: Path,
    settings: AppSettings,
) -> list[tuple[Path, EmailMessage]]:
    """Write initial PIN invite .eml files locally without sending network mail."""
    named = [
        (
            draft_filename(idx, entry.giver_id, EmailCampaignKind.INVITES),
            prepare_invite_pin_email(
                giver_name=entry.giver_name,
                giver_email=entry.giver_email,
                pin=pins_by_giver_id[entry.giver_id],
                settings=settings,
            ),
        )
        for idx, entry in enumerate(entries, start=1)
    ]
    return await write_prepared_eml_files(named, output_dir)


async def draft_direct_reveal_eml_files(
    *,
    items: Sequence[tuple[EncryptedEntry, RecipientPayload]],
    output_dir: Path,
    settings: AppSettings,
) -> list[tuple[Path, EmailMessage]]:
    """Write direct reveal .eml draft files ONLY for targeted unrevealed participants."""
    named = [
        (
            draft_filename(idx, entry.giver_id, EmailCampaignKind.UNREVEALED_FALLBACK),
            prepare_direct_reveal_email(
                giver_name=entry.giver_name,
                giver_email=entry.giver_email,
                recipient=recipient,
                settings=settings,
            ),
        )
        for idx, (entry, recipient) in enumerate(items, start=1)
    ]
    return await write_prepared_eml_files(named, output_dir)


async def draft_reminder_eml_files(
    *,
    entries: Sequence[EncryptedEntry],
    pins_by_giver_id: Mapping[str, str],
    output_dir: Path,
    settings: AppSettings,
) -> list[tuple[Path, EmailMessage]]:
    """Write individualistic reminder .eml draft files without altering reveal status."""
    named = [
        (
            draft_filename(idx, entry.giver_id, EmailCampaignKind.REMINDERS),
            prepare_reminder_email(
                giver_name=entry.giver_name,
                giver_email=entry.giver_email,
                pin=pins_by_giver_id.get(entry.giver_id),
                has_revealed=entry.status == ParticipantStatus.REVEALED,
                settings=settings,
            ),
        )
        for idx, entry in enumerate(entries, start=1)
    ]
    return await write_prepared_eml_files(named, output_dir)


def _coerce_prepared_email(message: MailMessageInput) -> PreparedEmail:
    """Return PreparedEmail directly, or extract fields once if given a legacy EmailMessage."""
    if isinstance(message, PreparedEmail):
        return message
    parsed = BytesParser(policy=policy.default).parsebytes(message.as_bytes())
    plain_part = parsed.get_body(preferencelist=("plain",))
    html_part = parsed.get_body(preferencelist=("html",))
    attachments_list: list[EmailAttachment] = []
    for index, part in enumerate(parsed.iter_attachments(), start=1):
        payload = part.get_payload(decode=True)
        attachments_list.append(
            EmailAttachment(
                filename=str(part.get_filename() or f"attachment-{index}.bin"),
                content_type=str(part.get_content_type()),
                data=payload if isinstance(payload, bytes) else b"",
            )
        )
    attachments = tuple(attachments_list)
    return PreparedEmail(
        to=str(message["To"] or ""),
        subject=str(message["Subject"] or ""),
        plain_body=str(plain_part.get_content()) if plain_part is not None else "",
        html_body=str(html_part.get_content()) if html_part is not None else "",
        attachments=attachments,
    )


async def dispatch_messages_via_outlook(
    messages: Sequence[MailMessageInput],
    *,
    settings: AppSettings,
    mode: OutlookMode,
    app_factory: OutlookAppFactory | None = None,
) -> int:
    """Delegate legacy CLI Outlook sends through the isolated email plugin."""
    from backend.email.registry import dispatch_messages_via_outlook as plugin_dispatch

    return await plugin_dispatch(
        [_coerce_prepared_email(message) for message in messages],
        settings=settings,
        mode=mode,
        app_factory=app_factory,
    )


def build_eml_zip_bytes(
    named_messages: Sequence[tuple[str, MailMessageInput]],
) -> bytes:
    """Bundle named PreparedEmail or EmailMessage objects into an in-memory .zip archive."""
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for filename, email_msg in named_messages:
            safe_name = Path(filename).name
            zf.writestr(safe_name, email_msg.as_bytes())
    return buffer.getvalue()


def ensure_mail_allowed(settings: AppSettings) -> None:
    """Refuse any real send (Apps Script or Outlook) while a predictable seed is configured."""
    if settings.deterministic_seed is not None:
        raise SeedBlocksMailError(
            "DETERMINISTIC_SEED is set, so no email was sent. Remove it to email a small "
            "group of testers or TEST_SAFE_RECIPIENT_OVERRIDE. Drafts and .zip downloads "
            "still work."
        )


async def _validate_webhook_request_hop(request: httpx.Request) -> None:
    """Enforce HTTPS + anti-SSRF host/IP rules on the initial POST and every redirect hop."""
    try:
        validate_https_webhook_url(str(request.url))
    except ValueError as exc:
        msg = f"Google Apps Script webhook target rejected by SSRF policy: {exc}"
        raise EmailConfigurationError(msg) from exc


def _serialize_apps_script_payload(
    messages: Sequence[MailMessageInput], *, secret: str
) -> dict[str, object]:
    """Serialize one Apps Script request batch without changing message contents."""
    serialized_messages: list[dict[str, object]] = []
    for raw_message in messages:
        prepared = _coerce_prepared_email(raw_message)
        serialized_messages.append(
            {
                "to": prepared.to,
                "subject": prepared.subject,
                "plain_body": prepared.plain_body,
                "html_body": prepared.html_body,
                "attachments": [
                    {
                        "filename": attachment.filename,
                        "content_type": attachment.content_type,
                        "data_base64": base64.b64encode(attachment.data).decode("ascii"),
                    }
                    for attachment in prepared.attachments
                ],
            }
        )
    return {"secret": secret, "messages": serialized_messages}


def _parse_apps_script_acknowledgement(data: object, *, expected_count: int) -> int:
    """Validate an Apps Script acknowledgement and return its sent count."""
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise RuntimeError("Google Apps Script webhook rejected the request.")

    sent_count = data.get("sent_count")
    failed = data.get("failed_indexes", [])
    if (
        not isinstance(failed, list)
        or any(type(index) is not int or not 0 <= index < expected_count for index in failed)
        or len(set(failed)) != len(failed)
        or type(sent_count) is not int
        or sent_count + len(failed) != expected_count
    ):
        raise RuntimeError("Google Apps Script returned an invalid or incomplete delivery count.")
    if failed:
        raise PartialDeliveryError(expected_count, failed)
    return sent_count


async def dispatch_messages_via_google_script(
    messages: Sequence[MailMessageInput],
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
        raise EmailConfigurationError(msg)
    try:
        validated_url = validate_https_webhook_url(cleaned_url)
    except ValueError as exc:
        msg = f"Invalid Google Apps Script webhook URL: {exc}"
        raise EmailConfigurationError(msg) from exc
    if not messages:
        return 0

    payload = _serialize_apps_script_payload(messages, secret=cleaned_secret)
    timeout = outbound_timeout(read=HTTP_READ_TIMEOUT * 2)
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            follow_redirects=True,
            event_hooks={"request": [_validate_webhook_request_hop]},
        ) as client:
            response = await client.post(validated_url, json=payload)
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

    return _parse_apps_script_acknowledgement(data, expected_count=len(messages))
