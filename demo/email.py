"""In-memory email transport and inbox for the local demo."""

from __future__ import annotations

import asyncio
import hmac
import html
import logging
import re
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from http import HTTPStatus
from itertools import count
from pathlib import Path
from typing import TypedDict

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, JSONResponse

from backend.constants import EmailDeliveryMode
from backend.database import DatabasePlugin, ManifestStorageError, QueueUnavailableError
from backend.email import EmailTransportError
from backend.email.interface import EmailPlugin
from backend.services.email_worker import EmailQueueWorker, EmailWorkerCounts
from backend.services.mailer import PreparedEmail
from backend.settings import AppSettings

_MAX_DEMO_MESSAGES = 120
_AUTO_WORKER_POLL_SECONDS = 0.1
_URL_PATTERN = re.compile(r"https?://[^\s<]+")
_TRAILING_URL_PUNCTUATION = ".,;:)]}"
_INBOX_TEMPLATE = Path(__file__).with_name("web") / "inbox.html"
_INBOX_TEMPLATE_TEXT = _INBOX_TEMPLATE.read_text(encoding="utf-8")
logger = logging.getLogger(__name__)


class DemoInboxMode(StrEnum):
    """Explain how email enters one scenario's inbox."""

    EMPTY = "empty"
    PRELOADED = "preloaded"
    ORGANIZER = "organizer"
    PARTICIPANT = "participant"


class DemoEmailCategory(StrEnum):
    """Stable display categories for captured demo mail."""

    INVITE = "Invitation"
    PIN_RECOVERY = "PIN recovery"
    UNWRAP_REMINDER = "Unwrap reminder"
    DISPATCH = "Dispatch check-in"
    RECEIPT = "Receipt check-in"
    COMBINED = "Combined check-in"
    DIRECT_REVEAL = "Direct reveal"
    THANK_YOU = "Thank-you"
    OTHER = "Other"


@dataclass(frozen=True, slots=True)
class DemoInboxAttachment:
    """Safe attachment facts retained without the source bytes."""

    filename: str
    content_type: str
    byte_size: int


@dataclass(frozen=True, slots=True)
class DemoInboxEmail:
    """One safely renderable copy of a delivered demo message."""

    sequence: int
    sent_at: str
    to: str
    subject: str
    plain_body: str
    html_body: str
    category: DemoEmailCategory
    attachments: tuple[DemoInboxAttachment, ...] = ()


class DemoEmailPlugin(EmailPlugin):
    """Acknowledge production email and retain bounded copies in this demo session."""

    name = "demo"
    label = "Local demo inbox"
    action_label = "Send to demo inbox"
    delivery_mode = EmailDeliveryMode.QUEUE

    def __init__(
        self,
        portal_base_url: str,
        *,
        scenario_title: str,
        inbox_mode: DemoInboxMode = DemoInboxMode.EMPTY,
        inbox_categories: tuple[DemoEmailCategory, ...] = (),
    ) -> None:
        """Start an inbox with explicit scenario delivery guidance."""
        self._portal_base_url = portal_base_url.rstrip("/")
        self._scenario_title = scenario_title
        self._inbox_mode = inbox_mode
        self._inbox_categories = inbox_categories
        self._messages: list[DemoInboxEmail] = []
        self._sequence = count(1)
        self._failed_recipients: set[str] = set()

    async def send_messages(self, messages: Sequence[PreparedEmail]) -> int:
        """Capture one batch, or raise when any recipient is configured to fail."""
        if any(message.to in self._failed_recipients for message in messages):
            raise EmailTransportError("The demo recipient is configured to fail.")
        sent_at = datetime.now(UTC).isoformat()
        captured = [
            DemoInboxEmail(
                sequence=next(self._sequence),
                sent_at=sent_at,
                to=message.to,
                subject=message.subject,
                plain_body=message.plain_body,
                html_body=message.html_body,
                category=self._category_for(message),
                attachments=tuple(
                    DemoInboxAttachment(
                        filename=attachment.filename,
                        content_type=attachment.content_type,
                        byte_size=len(attachment.data),
                    )
                    for attachment in message.attachments
                ),
            )
            for message in messages
        ]
        self._messages.extend(captured)
        if len(self._messages) > _MAX_DEMO_MESSAGES:
            self._messages = self._messages[-_MAX_DEMO_MESSAGES:]
        return len(captured)

    def snapshot(self) -> tuple[DemoInboxEmail, ...]:
        """Return newest-first message copies for the demo inbox page."""
        return tuple(reversed(self._messages))

    @property
    def message_count(self) -> int:
        """Return the number of bounded messages currently in the inbox."""
        return len(self._messages)

    @property
    def scenario_inbox_mode(self) -> DemoInboxMode:
        """Return the selected scenario's email-entry mode."""
        return self._inbox_mode

    @property
    def scenario_inbox_categories(self) -> tuple[DemoEmailCategory, ...]:
        """Return the email categories relevant to the selected scenario."""
        return self._inbox_categories

    @property
    def failed_recipients(self) -> tuple[str, ...]:
        """Return sorted recipients currently configured to fail."""
        return tuple(sorted(self._failed_recipients))

    def set_failure(self, recipient: str, *, enabled: bool) -> None:
        """Toggle a simulated transport failure for one recipient."""
        if enabled:
            self._failed_recipients.add(recipient)
        else:
            self._failed_recipients.discard(recipient)

    def render_inbox(
        self,
        *,
        recipient: str = "",
        csrf_token: str = "",
        auto_process: bool = True,
        worker_state: DemoWorkerPayload | None = None,
    ) -> str:
        """Render a filtered, scenario-scoped inbox grouped in workflow order."""
        all_messages = self.snapshot()
        messages = tuple(
            message for message in all_messages if not recipient or message.to == recipient
        )
        grouped: dict[DemoEmailCategory, list[DemoInboxEmail]] = {}
        for message in messages:
            grouped.setdefault(message.category, []).append(message)
        category_order = sorted(
            grouped,
            key=lambda category: max(message.sequence for message in grouped[category]),
            reverse=True,
        )
        sections = "".join(
            self._render_category(category, grouped[category]) for category in category_order
        )
        if not sections:
            sections = (
                '<section class="empty"><h2>No demo email yet</h2>'
                f"<p>{html.escape(self._scenario_note())}</p></section>"
            )
        expected = ", ".join(category.value for category in self._inbox_categories)
        scope = f"Expected: {html.escape(expected)}" if expected else "No mail is preloaded"
        recipients = sorted({message.to for message in all_messages})
        recipient_options = "".join(
            f'<option value="{html.escape(item, quote=True)}"'
            f"{' selected' if item == recipient else ''}>{html.escape(item)}</option>"
            for item in recipients
        )
        worker_controls = self._render_worker_controls(
            recipients,
            csrf_token=csrf_token,
            auto_process=auto_process,
            worker_state=worker_state,
        )
        page = _INBOX_TEMPLATE_TEXT
        for marker, value in {
            "__MESSAGE_COUNT__": str(len(messages)),
            "__TOTAL_MESSAGE_COUNT__": str(len(all_messages)),
            "__SCENARIO_TITLE__": html.escape(self._scenario_title),
            "__SCOPE__": scope,
            "__SCENARIO_NOTE__": html.escape(self._scenario_note()),
            "__RECIPIENT_OPTIONS__": recipient_options,
            "__WORKER_CONTROLS__": worker_controls,
            "__SECTIONS__": sections,
        }.items():
            page = page.replace(marker, value)
        return page

    def _scenario_note(self) -> str:
        """Explain where this scenario's mail is expected to come from."""
        expected = ", ".join(category.value for category in self._inbox_categories)
        if self._inbox_mode == DemoInboxMode.PRELOADED:
            return f"This scenario starts with delivered {expected or 'email'} messages."
        if self._inbox_mode == DemoInboxMode.ORGANIZER:
            return f"Open Organizer Actions to send the expected {expected or 'email'} messages."
        if self._inbox_mode == DemoInboxMode.PARTICIPANT:
            category = expected or "email"
            return f"Open the participant portal and request the expected {category} message."
        return "This scenario does not preload email; only mail triggered for it appears here."

    @staticmethod
    def _category_for(message: PreparedEmail) -> DemoEmailCategory:
        """Classify a production-rendered message without changing its transport contract."""
        subject = message.subject.lower()
        body = message.plain_body.lower()
        if "open updates:" in body or "review and confirm updates:" in body:
            return DemoEmailCategory.COMBINED
        if "/recover-pin#" in body:
            return DemoEmailCategory.PIN_RECOVERY
        if "have you received your gift?" in body:
            return DemoEmailCategory.RECEIPT
        if "have you dispatched your gift?" in body:
            return DemoEmailCategory.DISPATCH
        if "thank you for unwrapping" in body or "haven't unwrapped" in body:
            return DemoEmailCategory.UNWRAP_REMINDER
        if "you are secret santa for:" in body or "your secret santa match" in subject:
            return DemoEmailCategory.DIRECT_REVEAL
        if "little secret santa reminder" in subject:
            return DemoEmailCategory.UNWRAP_REMINDER
        if "a thank-you from" in subject:
            return DemoEmailCategory.THANK_YOU
        if "your private reveal pin" in subject or "your private pin:" in body:
            return DemoEmailCategory.INVITE
        return DemoEmailCategory.OTHER

    def _render_category(self, category: DemoEmailCategory, messages: list[DemoInboxEmail]) -> str:
        """Render one category section so unrelated mail types never share a stream."""
        rendered = "".join(self._render_message(message) for message in messages)
        expected = " expected for this scenario" if category in self._inbox_categories else ""
        return (
            f'<section class="category"><h2>{html.escape(category.value)} '
            f"<span>({len(messages)}{expected})</span></h2>{rendered}</section>"
        )

    def _render_message(self, message: DemoInboxEmail) -> str:
        """Render one message with sandboxed HTML and escaped, linkified plain text."""
        spoiler = message.category is DemoEmailCategory.DIRECT_REVEAL
        details_class = "message spoiler" if spoiler else "message"
        opened = "" if spoiler else " open"
        badge = (
            '<span class="spoiler-badge">'
            "Spoiler: contains secret match &amp; delivery address</span>"
            if spoiler
            else ""
        )
        sandboxed = self._sandbox_html(message.html_body)
        srcdoc = html.escape(sandboxed, quote=True)
        plain = self._linkify(message.plain_body)
        attachments = ""
        if message.attachments:
            items = "".join(
                f"<li><strong>{html.escape(attachment.filename)}</strong> "
                f"<span>{html.escape(attachment.content_type)}, "
                f"{attachment.byte_size} bytes</span></li>"
                for attachment in message.attachments
            )
            attachments = (
                f'<div class="attachments"><strong>Attachments</strong>'
                f"<ul>{items}</ul></div>"
            )
        return (
            f'<details class="{details_class}"{opened}>'
            f"<summary>{html.escape(message.subject)} {badge}</summary>"
            '<div class="message-meta">'
            f"<span>To: {html.escape(message.to)}</span>"
            f"<span>Sent: {html.escape(message.sent_at)}</span>"
            "</div>"
            '<div class="view-controls">'
            '<button type="button" data-view-button="html">HTML preview</button>'
            '<button type="button" data-view-button="plain">Plain text</button>'
            "</div>"
            '<iframe sandbox="allow-popups allow-popups-to-escape-sandbox" '
            f'referrerpolicy="no-referrer" title="Email HTML preview" '
            f'srcdoc="{srcdoc}" data-email-view="html"></iframe>'
            f"{attachments}"
            f'<div class="message-body" data-email-view="plain" hidden>{plain}</div>'
            "</details>"
        )

    @staticmethod
    def _sandbox_html(value: str) -> str:
        """Isolate captured HTML and remove duplicate greeting markup before preview."""
        greeting_pattern = re.compile(
            r"<p\b[^>]*>\s*Hi\s+<strong>(.*?)</strong>,\s*</p>",
            flags=re.IGNORECASE | re.DOTALL,
        )
        greetings = list(greeting_pattern.finditer(value))
        if len(greetings) > 1 and len({match.group(1).strip() for match in greetings}) == 1:
            second = greetings[1]
            value = f"{value[: second.start()]}{value[second.end() :]}"

        def open_in_new_tab(match: re.Match[str]) -> str:
            """Replace unsafe target and rel attributes on one anchor."""
            tag = match.group(0)
            tag = re.sub(
                r"\s+(?:target|rel)\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)",
                "",
                tag,
                flags=re.IGNORECASE,
            )
            return f'{tag[:-1]} target="_blank" rel="noopener noreferrer">'

        value = re.sub(r"<a\b[^>]*>", open_in_new_tab, value, flags=re.IGNORECASE)
        policy = (
            '<meta http-equiv="Content-Security-Policy" '
            "content=\"default-src 'none'; style-src 'unsafe-inline'; "
            "img-src data:; base-uri 'none'; form-action 'none'\">"
        )
        head = re.search(r"<head\b[^>]*>", value, flags=re.IGNORECASE)
        if head is not None:
            return f"{value[: head.end()]}{policy}{value[head.end() :]}"
        return f"{policy}{value}"

    def _render_worker_controls(
        self,
        recipients: Sequence[str],
        *,
        csrf_token: str,
        auto_process: bool,
        worker_state: DemoWorkerPayload | None,
    ) -> str:
        """Render CSRF-bound manual worker and failure controls."""
        token = html.escape(csrf_token, quote=True)
        recipient_options = "".join(
            f'<option value="{html.escape(item, quote=True)}">{html.escape(item)}</option>'
            for item in recipients
        )
        mode = "Pause automatic processing" if auto_process else "Resume automatic processing"
        state = ""
        if worker_state is not None:
            worker_label = "Worker active" if auto_process else "Worker paused"
            last_checked = worker_state["checked_at"]
            detail = (
                "Automatic processing is on."
                if auto_process
                else "Manual controls available for this developer scenario."
            )
            checked = (
                f" · Last checked {html.escape(last_checked)}"
                if last_checked
                else " · Not checked yet"
            )
            state = (
                '<div class="worker-status">'
                f"<strong>{worker_label}</strong><span>{detail}{checked}</span>"
                "</div>"
            )
        if auto_process:
            return f'<section class="controls" aria-label="Email worker">{state}</section>'
        return (
            '<section class="controls" aria-label="Email worker">'
            f"{state}"
            '<form action="/__demo/inbox/process" method="post" data-worker-form>'
            f'<input type="hidden" name="csrf_token" value="{token}">'
            '<button type="submit" name="operation" value="run">Run worker pass</button>'
            '<button type="submit" name="operation" value="retry">Retry failed pass</button>'
            f'<button type="submit" name="operation" value="toggle">{mode}</button>'
            "</form>"
            '<form action="/__demo/inbox/process" method="post" data-worker-form>'
            f'<input type="hidden" name="csrf_token" value="{token}">'
            '<input type="hidden" name="operation" value="failure">'
            f'<select name="recipient" aria-label="Failure recipient">{recipient_options}</select>'
            '<button type="submit">Toggle simulated failure</button>'
            "</form></section>"
        )

    def _linkify(self, value: str) -> str:
        """Escape email text and link only URLs rooted at this session's loopback origin."""
        parts: list[str] = []
        cursor = 0
        for match in _URL_PATTERN.finditer(value):
            raw_url = match.group(0)
            url = raw_url.rstrip(_TRAILING_URL_PUNCTUATION)
            trailing = raw_url[len(url) :]
            parts.append(html.escape(value[cursor : match.start()]))
            if url == self._portal_base_url or url.startswith(self._portal_base_url + "/"):
                escaped_url = html.escape(url, quote=True)
                parts.append(
                    f'<a href="{escaped_url}" target="_blank" rel="noopener noreferrer">'
                    f"{html.escape(url)}</a>"
                )
            else:
                parts.append(html.escape(url))
            parts.append(html.escape(trailing))
            cursor = match.end()
        parts.append(html.escape(value[cursor:]))
        return "".join(parts)


class DemoWorkerPayload(TypedDict):
    """JSON-safe state exposed by the demo worker controls."""

    auto_process: bool
    failed_recipients: list[str]
    counts: dict[str, dict[str, int]]
    checked_at: str | None
    progress: dict[str, dict[str, object]]
    last_worker_error: str | None


class DemoMailController:
    """Run the production email worker into one bounded local inbox."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        database: DatabasePlugin,
        email: DemoEmailPlugin,
        csrf_token: str,
        auto_process: bool,
        pbkdf2_iterations: int,
    ) -> None:
        """Bind queue, worker and sink for one disposable session."""
        self._database = database
        self._email = email
        self._csrf_token = csrf_token
        self._auto_process = auto_process
        self._worker = EmailQueueWorker(
            settings,
            database=database,
            email=email,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        self._process_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._last_worker_error: str | None = None

    @property
    def email(self) -> DemoEmailPlugin:
        """Return the session-owned sink used by scenarios and the worker."""
        return self._email

    @property
    def message_count(self) -> int:
        """Return the current bounded inbox message count."""
        return self._email.message_count

    @property
    def auto_process(self) -> bool:
        """Return whether the worker is draining ready jobs automatically."""
        return self._auto_process

    def set_auto_process(self, enabled: bool) -> None:
        """Set automatic draining without replacing the session worker."""
        self._auto_process = enabled

    async def start(self) -> None:
        """Start one automatic worker loop without blocking requests."""
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="demo-email-worker")

    async def stop(self) -> None:
        """Cancel and await the automatic worker loop."""
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def process_once(self, *, retry_failed: bool = False) -> EmailWorkerCounts:
        """Run one bounded worker pass while preventing overlapping consumers."""
        async with self._process_lock:
            return await self._worker.process(retry_failed=retry_failed)

    async def process_automatic_once(self) -> EmailWorkerCounts | None:
        """Return one automatic pass result, recording recoverable queue errors as None."""
        try:
            result = await self.process_once()
        except (ManifestStorageError, QueueUnavailableError):
            logger.warning("Automatic demo email worker pass failed", exc_info=True)
            self._last_worker_error = "Worker queue unavailable"
            return None
        self._last_worker_error = None
        return result

    def render_inbox(
        self,
        *,
        recipient: str = "",
        worker_state: DemoWorkerPayload | None = None,
    ) -> str:
        """Render one filtered inbox with controls bound to this controller."""
        return self._email.render_inbox(
            recipient=recipient,
            csrf_token=self._csrf_token,
            auto_process=self._auto_process,
            worker_state=worker_state,
        )

    def build_router(self) -> APIRouter:
        """Build queue-inspecting, CSRF-bound inbox routes for this session."""
        router = APIRouter()

        @router.get("/inbox", response_class=HTMLResponse, include_in_schema=False)
        async def inbox(recipient: str = "") -> HTMLResponse:
            """Render fresh inbox state, draining ready jobs in automatic mode."""
            if self._auto_process:
                await self.process_automatic_once()
            return HTMLResponse(
                self.render_inbox(
                    recipient=recipient,
                    worker_state=await self._worker_payload(),
                )
            )

        @router.get("/inbox/worker", include_in_schema=False)
        async def worker_state() -> JSONResponse:
            """Return queue states and worker control metadata."""
            return JSONResponse(await self._worker_payload())

        @router.post("/inbox/process", include_in_schema=False)
        async def process_worker(
            csrf_token: str = Form(default=""),
            operation: str = Form(default=""),
            recipient: str = Form(default=""),
        ) -> JSONResponse:
            """Run, retry, toggle automatic mode or toggle failure after CSRF validation."""
            if not csrf_token or not hmac.compare_digest(
                csrf_token.encode(), self._csrf_token.encode()
            ):
                return JSONResponse(
                    {"detail": "The demo session changed. Reload the inbox."},
                    status_code=HTTPStatus.FORBIDDEN,
                )
            if operation in {"run", "retry"}:
                try:
                    counts = await self.process_once(retry_failed=operation == "retry")
                except (ManifestStorageError, QueueUnavailableError):
                    logger.warning("Manual demo email worker pass failed", exc_info=True)
                    self._last_worker_error = "Worker queue unavailable"
                    return JSONResponse(
                        {"detail": self._last_worker_error},
                        status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                    )
                self._last_worker_error = None
                return JSONResponse(self._counts_payload(counts))
            if operation == "toggle":
                self.set_auto_process(not self._auto_process)
                return JSONResponse({"auto_process": self._auto_process})
            if operation == "failure" and recipient:
                failed = recipient in self._email.failed_recipients
                self._email.set_failure(recipient, enabled=not failed)
                return JSONResponse(
                    {
                        "recipient": recipient,
                        "failure_enabled": not failed,
                    }
                )
            return JSONResponse(
                {"detail": "Unsupported demo worker operation."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        return router

    async def _run(self) -> None:
        """Poll every interval, processing only while automatic mode is enabled."""
        while True:
            if self._auto_process:
                await self.process_automatic_once()
            await asyncio.sleep(_AUTO_WORKER_POLL_SECONDS)

    async def _worker_payload(self) -> DemoWorkerPayload:
        """Build a JSON-safe queue and worker state snapshot."""
        manifest = await self._database.manifests.fetch_manifest()
        if manifest is None:
            return {
                "auto_process": self._auto_process,
                "failed_recipients": list(self._email.failed_recipients),
                "counts": {},
                "checked_at": None,
                "progress": {},
                "last_worker_error": self._last_worker_error,
            }
        summary = await self._database.recovery_queue.summary(manifest)
        progress = await self._database.recovery_queue.campaign_progress(manifest)
        counts = {
            kind.value: {state.value: count for state, count in states.items()}
            for kind, states in summary.counts.items()
        }
        return {
            "auto_process": self._auto_process,
            "failed_recipients": list(self._email.failed_recipients),
            "counts": counts,
            "checked_at": summary.checked_at,
            "progress": {kind.value: value for kind, value in progress.items()},
            "last_worker_error": self._last_worker_error,
        }

    @staticmethod
    def _counts_payload(counts: EmailWorkerCounts) -> dict[str, int]:
        """Serialize one bounded worker pass summary."""
        return {
            "sent": counts.sent,
            "failed": counts.failed,
            "skipped": counts.skipped,
            "pending": counts.pending,
            "awaiting_retry": counts.awaiting_retry,
        }
