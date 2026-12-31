"""Explicit participant data projections. No template context or credentials are serialized."""

from http import HTTPStatus

from fastapi import Response
from pydantic import BaseModel, ConfigDict, Field

from backend.constants import (
    DEFAULT_EVENT_TIMEZONE,
    AutomationMilestone,
    ExchangeStage,
    ExchangeStageState,
    TimelineStepState,
)
from backend.event import ExchangeSchedule, StageManifest, resolve_exchange_stages
from backend.models.domain import DispatchRequest, RecipientPayload


class Event(BaseModel):
    """Public event labels safe to show on participant pages and messages."""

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


class ExchangeStageStep(BaseModel):
    """One public-safe top-level stage for the connected exchange rail."""

    model_config = ConfigDict(from_attributes=True)
    stage: ExchangeStage
    label: str
    state: ExchangeStageState


def exchange_stage_steps(
    settings: ExchangeSchedule,
    *,
    manifest: StageManifest | None = None,
    draw_ready: bool | None = None,
    registration_open: bool = True,
) -> list[ExchangeStageStep]:
    """Project the five top-level exchange stages for participant and organizer pages."""
    return [
        ExchangeStageStep.model_validate(step)
        for step in resolve_exchange_stages(
            settings,
            manifest=manifest,
            draw_ready=draw_ready,
            registration_open=registration_open,
        )
    ]


class Page(BaseModel):
    """Common participant response envelope with event metadata."""

    event: Event
    message: str | None = None
    exchange_stages: list[ExchangeStageStep] = Field(default_factory=list)

    def response(self, status: int = HTTPStatus.OK) -> Response:
        """Serialize one no-store participant projection with the requested HTTP status."""
        return Response(self.model_dump_json(), status_code=status, media_type="application/json")


class Choice(BaseModel):
    """One privacy-safe participant option for the PIN reveal form."""

    giver_id: str
    name: str


class Portal(Page):
    """Public home and registration state, including the configured event timeline."""

    participants: list[Choice]
    draw_ready: bool
    registration_open: bool
    registered_count: int | None
    event_timezone: str = DEFAULT_EVENT_TIMEZONE
    registration_closes_at_utc: str | None = None
    registration_closes_label: str | None = None
    timeline: list[TimelineStep] = Field(default_factory=list)


class Match(Page):
    """PIN-authorized match and independent dispatch/receipt visibility state."""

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
    thank_you_available: bool = False


class Link(Page):
    """Recovery or signed-link page projection without stored queue credentials."""

    pin: str | None = None
    choice: bool | None = None


class CheckInLink(Page):
    """Current unresolved dispatch and receipt purposes for one signed link."""

    purposes: tuple[str, ...]


class SantaThankYou(Page):
    """Authenticated Santa projection; image bytes are fetched by opaque id."""

    recipient_name: str
    image_ids: tuple[str, ...]
