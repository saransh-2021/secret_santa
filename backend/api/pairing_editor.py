"""Private, verified pairing views."""

from pydantic import BaseModel

from backend.api.participant import Page
from backend.services.pairing_swaps import PairingRow


class Pair(BaseModel):
    giver: str
    recipient: str
    recipient_email: str


class Board(Page):
    pairs: list[Pair]


class Editor(Page):
    rows: tuple[PairingRow, ...]
    changes: list[tuple[PairingRow, str]]
    confirmation: str | None
    only_option: bool
