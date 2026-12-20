"""In-memory email transport and inbox for the local demo."""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from itertools import count

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from backend.constants import EmailDeliveryMode
from backend.email.interface import EmailPlugin
from backend.services.mailer import PreparedEmail

_MAX_DEMO_MESSAGES = 120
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


@dataclass(frozen=True, slots=True)
class DemoInboxEmail:
    """One safely renderable copy of a delivered demo message."""

    sequence: int
    sent_at: str
    to: str
    subject: str
    plain_body: str
    category: DemoEmailCategory


class DemoEmailPlugin(EmailPlugin):
    """Acknowledge production email and retain bounded copies in this demo session."""

    name = "demo"
    label = "Local demo inbox"
    action_label = "Send to demo inbox"
    delivery_mode = EmailDeliveryMode.WEBHOOK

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

    async def send_messages(self, messages: Sequence[PreparedEmail]) -> int:
        """Capture one acknowledged batch and evict the oldest bounded messages."""
        sent_at = datetime.now(UTC).isoformat()
        captured = [
            DemoInboxEmail(
                sequence=next(self._sequence),
                sent_at=sent_at,
                to=message.to,
                subject=message.subject,
                plain_body=message.plain_body,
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

    def build_router(self) -> APIRouter:
        """Build the loopback-only HTML inbox route for this disposable session."""
        router = APIRouter()

        @router.get("/inbox", response_class=HTMLResponse, include_in_schema=False)
        async def inbox() -> HTMLResponse:
            """Render captured local messages without exposing raw email HTML."""
            return HTMLResponse(self._render_inbox())

        return router

    def _render_inbox(self) -> str:
        """Render a scenario-scoped inbox grouped by production email category."""
        messages = self.snapshot()
        grouped: dict[DemoEmailCategory, list[DemoInboxEmail]] = {}
        for message in messages:
            grouped.setdefault(message.category, []).append(message)
        sections = "".join(
            self._render_category(category, grouped[category])
            for category in sorted(grouped, key=lambda item: item.value)
        )
        if not sections:
            sections = (
                '<section class="empty"><h2>No demo email yet</h2>'
                f"<p>{html.escape(self._scenario_note())}</p></section>"
            )
        expected = ", ".join(category.value for category in self._inbox_categories)
        scope = f"Expected: {html.escape(expected)}" if expected else "No mail is preloaded"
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
    .message summary {{ cursor:pointer; padding:18px 20px; font-weight:800; }}
    .message-meta {{ padding:0 20px 18px; color:var(--muted); font-size:.84rem; }}
    .message-meta span {{ display:block; }}
    .message-body {{
      margin:0; padding:18px 20px; border-top:1px solid var(--line);
      background:var(--muted-surface); white-space:pre-wrap;
      overflow-wrap:anywhere;
      font:.9rem/1.65 "Cascadia Code",Consolas,monospace;
    }}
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
    {sections}
  </main>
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
        if "you are secret santa for:" in body or "your secret santa match" in subject:
            return DemoEmailCategory.DIRECT_REVEAL
        if "haven't unwrapped" in body or "little secret santa reminder" in subject:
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
        """Render one captured message after escaping its untrusted text fields."""
        body = self._linkify(message.plain_body)
        return (
            '<details class="message" open>'
            f"<summary>{html.escape(message.subject)}</summary>"
            '<div class="message-meta">'
            f"<span>To: {html.escape(message.to)}</span>"
            f"<span>Sent: {html.escape(message.sent_at)}</span>"
            "</div>"
            f'<div class="message-body">{body}</div>'
            "</details>"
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
