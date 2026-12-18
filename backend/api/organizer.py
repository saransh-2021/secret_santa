"""Authorized organizer views, separate from the encrypted storage representation."""

from pydantic import BaseModel, ConfigDict

from backend.api.participant import Event, Page
from backend.constants import (
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
)
from backend.database import QueueSummary
from backend.models.domain import CampaignDelivery, DrawManifest, ParticipantInput, ProofReport
from backend.security.mfa import AdminSession
from backend.services.campaigns import required_receipt_dispatched_count
from backend.settings import AppSettings


class StatusRow(BaseModel):
    """One participant's reveal and dispatch status for the organizer."""

    model_config = ConfigDict(from_attributes=True)
    giver_id: str
    giver_name: str
    giver_email: str | None = None
    status: ParticipantStatus
    dispatched: bool | None
    received: bool | None
    reveal_count: int
    first_revealed_at: str | None
    last_revealed_at: str | None
    dispatched_at: str | None
    received_at: str | None


class Backlog(BaseModel):
    """Summary of waiting email requests in the recovery queue."""

    counts: dict[RecoveryKind, dict[RecoveryState, int]]
    oldest_seconds: float | None
    checked_at: str | None


class Dashboard(Page):
    """Everything the organizer dashboard shows."""

    proof: ProofReport | None
    arrival_label: str
    entries: list[StatusRow]
    registrations: list[str]
    registration_open: bool
    integrity_ok: bool | None
    draw_id: str | None
    manifest_hash: str | None
    counts: dict[str, int]
    submissions: dict[str, str]
    deliveries: dict[EmailCampaignKind, CampaignDelivery]
    queue_enabled: bool
    queue: Backlog | None
    receipt_min_dispatched_percent: int
    receipt_required_dispatched: int
    board: bool
    editor: bool
    relay: bool


def dashboard(
    settings: AppSettings,
    session: AdminSession,
    manifest: DrawManifest | None,
    registrations: list[ParticipantInput],
    registration_open: bool,
    counts: dict[str, int],
    summary: QueueSummary | None,
    notice: str | None,
    *,
    setup: bool,
    actions: bool,
) -> Dashboard:
    """Build the organizer dashboard, hiding emails on the setup and actions pages."""
    submissions = {
        suffix: session.issue(settings.admin_secret_path + suffix)
        for suffix in (
            ADMIN_SUBROUTE_INIT_DRAW,
            ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
            ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
            ADMIN_SUBROUTE_EMAIL_ACTION,
            ADMIN_SUBROUTE_RESET_STATUS,
            ADMIN_SUBROUTE_CONFIRM_FALLBACK,
        )
    }
    event_settings = settings.for_draw(manifest)
    entries = [StatusRow.model_validate(entry) for entry in manifest.entries] if manifest else []
    if setup or actions:
        for row in entries:
            row.giver_email = None
    return Dashboard(
        event=Event.model_validate(event_settings),
        proof=manifest.proof_report if manifest else None,
        arrival_label=event_settings.target_arrival(),
        message=notice,
        entries=entries,
        registrations=[row.name for row in registrations],
        registration_open=registration_open,
        integrity_ok=manifest.verify_integrity() if manifest else None,
        draw_id=manifest.draw_id if manifest else None,
        manifest_hash=manifest.manifest_hash if manifest else None,
        counts=counts,
        submissions=submissions,
        deliveries=manifest.deliveries if manifest else {},
        queue_enabled=settings.outlook_recovery_enabled,
        receipt_min_dispatched_percent=settings.receipt_min_dispatched_percent,
        receipt_required_dispatched=(
            required_receipt_dispatched_count(manifest, settings.receipt_min_dispatched_percent)
            if manifest
            else 0
        ),
        queue=Backlog(
            counts=summary.counts,
            checked_at=summary.checked_at,
            oldest_seconds=summary.oldest_pending.total_seconds()
            if summary.oldest_pending is not None
            else None,
        )
        if summary
        else None,
        board=settings.reveal_day_pairings_enabled,
        editor=settings.pairing_swaps_enabled,
        relay=bool(
            settings.google_script_webhook_url and settings.google_script_secret.get_secret_value()
        ),
    )
