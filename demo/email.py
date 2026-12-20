"""In-memory email transport and inbox for the local demo."""

from __future__ import annotations

import asyncio
import hmac
import html
import json
import re
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from http import HTTPStatus
from itertools import count
from typing import TypedDict

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, JSONResponse

from backend.constants import EmailDeliveryMode
from backend.database import DatabasePlugin
from backend.email import EmailTransportError
from backend.email.interface import EmailPlugin
from backend.services.email_worker import EmailQueueWorker, EmailWorkerCounts
from backend.services.mailer import PreparedEmail
from backend.settings import AppSettings

_MAX_DEMO_MESSAGES = 120
_AUTO_WORKER_POLL_SECONDS = 0.1
_URL_PATTERN = re.compile(r"https?://[^\s<]+")
_TRAILING_URL_PUNCTUATION = ".,;:)]}"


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
    OTHER = "Other"


_CATEGORY_ORDER = (
    DemoEmailCategory.INVITE,
    DemoEmailCategory.PIN_RECOVERY,
    DemoEmailCategory.UNWRAP_REMINDER,
    DemoEmailCategory.DIRECT_REVEAL,
    DemoEmailCategory.DISPATCH,
    DemoEmailCategory.RECEIPT,
    DemoEmailCategory.COMBINED,
    DemoEmailCategory.OTHER,
)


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
        """Capture one acknowledged batch or fail a configured recipient."""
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
        """Return deterministic recipient failures configured for the next passes."""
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
        sections = "".join(
            self._render_category(category, grouped[category])
            for category in _CATEGORY_ORDER
            if category in grouped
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
            f'{" selected" if item == recipient else ""}>{html.escape(item)}</option>'
            for item in recipients
        )
        worker_controls = self._render_worker_controls(
            recipients,
            csrf_token=csrf_token,
            auto_process=auto_process,
            worker_state=worker_state,
        )
        return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Secret Santa Demo Inbox</title>
  <script>
    try {{
      document.documentElement.dataset.theme =
        localStorage.getItem('secret-santa-demo-theme') || 'light';
    }} catch {{ document.documentElement.dataset.theme = 'light'; }}
  </script>
  <style>
    :root {{
      color-scheme: light; --bg:#f3f6f4; --surface:#fff;
      --muted-surface:#eaf0ed; --ink:#17231d; --muted:#5d6c64;
      --line:#ced8d2; --accent:#176b4d; --soft:#ddf1e8;
    }}
    :root[data-theme="dark"] {{
      color-scheme: dark; --bg:#111915; --surface:#19241e;
      --muted-surface:#223029; --ink:#f2f7f4; --muted:#b4c2ba;
      --line:#3a4b42; --accent:#6bd3ac; --soft:#183e30;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin:0; background:var(--bg); color:var(--ink);
      font:16px/1.55 "Avenir Next",Avenir,"Trebuchet MS",sans-serif;
    }}
    main {{ width:min(920px,calc(100% - 32px)); margin:0 auto; padding:32px 0 56px; }}
    header {{
      display:flex; align-items:center; justify-content:space-between;
      gap:18px; margin-bottom:18px;
    }}
    h1,h2,p {{ margin-top:0; }}
    h1 {{ margin-bottom:2px; font-size:1.75rem; }}
    header p {{ margin-bottom:0; color:var(--muted); }}
    a {{ color:var(--accent); }}
    .back {{
      min-height:42px; padding:9px 13px; border:1px solid var(--line);
      border-radius:8px; background:var(--surface); color:var(--ink);
      font-weight:750; text-decoration:none;
    }}
    .empty,.message {{
      margin-bottom:14px; border:1px solid var(--line);
      border-radius:8px; background:var(--surface);
    }}
    .empty {{ padding:28px; }}
    .category {{ margin-bottom:24px; }}
    .category > h2 {{ margin-bottom:10px; font-size:1rem; }}
    .category > h2 span {{ color:var(--muted); font-size:.82rem; font-weight:600; }}
    .controls,.filters {{
      display:flex; flex-wrap:wrap; align-items:center; gap:10px;
      margin-bottom:18px; padding:12px; border:1px solid var(--line);
      border-radius:8px; background:var(--surface);
    }}
    .controls button,.filters button,.filters select {{
      min-height:38px; border:1px solid var(--line); border-radius:6px;
      padding:7px 10px; background:var(--surface); color:var(--ink);
    }}
    .controls form,.filters form {{ display:flex; flex-wrap:wrap; gap:8px; margin:0; }}
    .message summary {{ cursor:pointer; padding:18px 20px; font-weight:800; }}
    .message-meta {{ padding:0 20px 18px; color:var(--muted); font-size:.84rem; }}
    .message-meta span {{ display:block; }}
    .message-body {{
      margin:0; padding:18px 20px; border-top:1px solid var(--line);
      background:var(--muted-surface); white-space:pre-wrap;
      overflow-wrap:anywhere;
      font:.9rem/1.65 "Cascadia Code",Consolas,monospace;
    }}
    .message iframe {{
      display:block; width:100%; min-height:340px; border:0;
      border-top:1px solid var(--line); background:#fff;
    }}
    .view-controls {{ display:flex; gap:8px; padding:12px 20px; }}
    .view-controls button {{
      border:1px solid var(--line); padding:6px 9px; background:var(--surface);
    }}
    .spoiler-badge {{ color:#8a2e16; font-size:.8rem; font-weight:800; }}
    @media(max-width:560px) {{ header {{ align-items:flex-start; flex-direction:column; }} }}
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <h1>Demo inbox</h1>
        <p>{len(messages)} message(s) for {html.escape(self._scenario_title)}.</p>
        <p>{scope}. {html.escape(self._scenario_note())}</p>
      </div>
      <a class="back" href="/__demo/">Back to demo controls</a>
    </header>
    <section class="filters" aria-label="Inbox filters">
      <form method="get">
        <label for="recipient">Recipient</label>
        <select id="recipient" name="recipient">
          <option value="">All participants</option>
          {recipient_options}
        </select>
        <button type="submit">Filter</button>
      </form>
    </section>
    {worker_controls}
    {sections}
  </main>
  <script>
    document.querySelectorAll('[data-view-button]').forEach((button) => {{
      button.addEventListener('click', () => {{
        const message = button.closest('.message');
        const view = button.dataset.viewButton;
        message.querySelectorAll('[data-email-view]').forEach((panel) => {{
          panel.hidden = panel.dataset.emailView !== view;
        }});
      }});
    }});
    document.querySelectorAll('[data-worker-form]').forEach((form) => {{
      form.addEventListener('submit', async (event) => {{
        event.preventDefault();
        const response = await fetch(form.action, {{
          method: 'POST',
          headers: {{'X-Requested-With': 'XMLHttpRequest'}},
          body: new URLSearchParams(new FormData(form)),
        }});
        if (response.ok) location.reload();
      }});
    }});
  </script>
</body>
</html>"""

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
        """Render one message with a sandboxed HTML view and escaped plain text."""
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
            f'<iframe sandbox="" referrerpolicy="no-referrer" title="Email HTML preview" '
            f'srcdoc="{srcdoc}" data-email-view="html"></iframe>'
            f'<div class="message-body" data-email-view="plain" hidden>{plain}</div>'
            "</details>"
        )

    @staticmethod
    def _sandbox_html(value: str) -> str:
        """Add a strict content policy so captured HTML cannot run or load network assets."""
        policy = (
            '<meta http-equiv="Content-Security-Policy" '
            'content="default-src \'none\'; style-src \'unsafe-inline\'; '
            'img-src data:; base-uri \'none\'; form-action \'none\'">'
        )
        if "<head>" in value:
            return value.replace("<head>", f"<head>{policy}", 1)
        if "<head " in value:
            end = value.find(">", value.index("<head "))
            return f"{value[: end + 1]}{policy}{value[end + 1 :]}"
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
        state = (
            '<pre class="message-body">'
            f"{html.escape(json.dumps(worker_state, sort_keys=True))}</pre>"
            if worker_state is not None
            else ""
        )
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
            "<button type=\"submit\">Toggle simulated failure</button>"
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
                await self.process_once()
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
            """Run, retry, pause or configure the local worker after CSRF validation."""
            if not csrf_token or not hmac.compare_digest(
                csrf_token.encode(), self._csrf_token.encode()
            ):
                return JSONResponse(
                    {"detail": "The demo session changed. Reload the inbox."},
                    status_code=HTTPStatus.FORBIDDEN,
                )
            if operation == "run":
                counts = await self.process_once()
                return JSONResponse(self._counts_payload(counts))
            if operation == "retry":
                counts = await self.process_once(retry_failed=True)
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
        """Continuously check the queue while automatic processing is enabled."""
        while True:
            if self._auto_process:
                await self.process_once()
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
