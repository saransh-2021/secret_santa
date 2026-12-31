"""Private, verified pairing views."""

from datetime import datetime

from pydantic import BaseModel

from backend.api.organizer import ViewerProfile
from backend.api.participant import Page
from backend.services.pairing_swaps import PairingRow


class Pair(BaseModel):
    """One verified organizer-facing Santa and recipient display pair."""

    giver: str
    recipient: str
    recipient_email: str


class Board(Page):
    """Reveal Day board state, including its server-enforced unlock boundary."""

    pairs: list[Pair]
    locked: bool
    reveal_at_utc: datetime | None
    reveal_at_label: str
    server_now_utc: datetime
    draw_ready: bool
    participant_count: int
    viewer: ViewerProfile
    can_export_pairings: bool


class Editor(Page):
    """Pairing editor options, preview changes, and bounded confirmation state."""

    rows: tuple[PairingRow, ...]
    changes: list[tuple[PairingRow, str]]
    confirmation: str | None
    only_option: bool
    viewer: ViewerProfile
