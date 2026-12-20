"""Private, verified pairing views."""

from datetime import datetime

from pydantic import BaseModel

from backend.api.participant import Page
from backend.services.pairing_swaps import PairingRow


class Pair(BaseModel):
    giver: str
    recipient: str


class Board(Page):
    pairs: list[Pair]
    locked: bool
    reveal_at_utc: datetime | None
    reveal_at_label: str
    server_now_utc: datetime
    draw_ready: bool
    participant_count: int


class Editor(Page):
    rows: tuple[PairingRow, ...]
    changes: list[tuple[PairingRow, str]]
    confirmation: str | None
    only_option: bool
