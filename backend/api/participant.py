"""Explicit participant data projections. No template context or credentials are serialized."""

from http import HTTPStatus

from fastapi import Response
from pydantic import BaseModel, ConfigDict, Field

from backend.constants import DEFAULT_EVENT_TIMEZONE, AutomationMilestone, TimelineStepState
from backend.models.domain import DispatchRequest, RecipientPayload


class Event(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    event_title: str
    budget_label: str
    dispatch_date_label: str
    arrival_date_label: str
    reveal_date_label: str


class TimelineStep(BaseModel):
    """One non-sensitive automation milestone exposed to participants."""

    milestone: AutomationMilestone
    label: str
    scheduled_at_utc: str
    state: TimelineStepState


class Page(BaseModel):
    event: Event
    message: str | None = None

    def response(self, status: int = HTTPStatus.OK) -> Response:
        return Response(self.model_dump_json(), status_code=status, media_type="application/json")


class Choice(BaseModel):
    giver_id: str
    name: str


class Portal(Page):
    participants: list[Choice]
    draw_ready: bool
    registration_open: bool
    registered_count: int | None
    event_timezone: str = DEFAULT_EVENT_TIMEZONE
    registration_closes_at_utc: str | None = None
    registration_closes_label: str | None = None
    timeline: list[TimelineStep] = Field(default_factory=list)


class Match(Page):
    recipient: RecipientPayload
    reveal_count: int
    dispatched: bool | None
    dispatch_request: DispatchRequest | None
    dispatch_visible: bool
    received: bool | None
    receipt_request: DispatchRequest | None
    receipt_visible: bool
    commitment_prefix: str
    draw_id: str


class Link(Page):
    pin: str | None = None
    choice: bool | None = None


class CheckInLink(Page):
    purposes: tuple[str, ...]


class SantaThankYou(Page):
    """Authenticated Santa projection; image bytes are fetched by opaque id."""

    recipient_name: str
    image_ids: tuple[str, ...]
