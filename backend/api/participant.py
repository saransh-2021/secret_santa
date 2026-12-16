"""Explicit participant data projections. No template context or credentials are serialized."""

from http import HTTPStatus

from fastapi import Response
from pydantic import BaseModel, ConfigDict

from backend.api import failure
from backend.models.domain import DispatchRequest, RecipientPayload
from backend.settings import AppSettings


class Event(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    event_title: str
    budget_label: str
    dispatch_date_label: str
    reveal_date_label: str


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


class Match(Page):
    recipient: RecipientPayload
    reveal_count: int
    dispatched: bool | None
    dispatch_request: DispatchRequest | None
    dispatch_visible: bool
    commitment_prefix: str
    draw_id: str


class Link(Page):
    pin: str | None = None
    choice: bool | None = None


def portal(
    settings: AppSettings,
    status: int,
    error: str | None,
    success: str | None,
    registration_open: bool,
    registered_count: int | None,
    participants: list[dict[str, str]] | None = None,
    *,
    draw_ready: bool | None = None,
) -> Response:
    if status >= HTTPStatus.BAD_REQUEST:
        return failure(status, error)
    return Portal(
        event=Event.model_validate(settings),
        message=success,
        registration_open=registration_open,
        registered_count=registered_count,
        draw_ready=participants is not None if draw_ready is None else draw_ready,
        participants=[Choice.model_validate(row) for row in participants or []],
    ).response(status)
