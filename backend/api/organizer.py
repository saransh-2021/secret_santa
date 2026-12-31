"""Authorized organizer views, separate from the encrypted storage representation."""

from collections.abc import Sequence
from datetime import datetime
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from backend.api.participant import Event, Page, TimelineStep
from backend.constants import (
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_EMAIL_REVIEW,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_SETTINGS,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    ADMIN_SUBROUTE_USERS,
    AUTOMATION_MILESTONE_LABELS,
    EMAIL_CAMPAIGN_LABELS,
    ORGANIZER_ROLE_LABELS,
    ORGANIZER_ROLE_SUMMARIES,
    AppEnv,
    AutomationMilestone,
    EmailCampaignKind,
    EmailDeliveryMode,
    EnvironmentSettingName,
    OrganizerRole,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
)
from backend.database import QueueSummary
from backend.models.domain import DrawManifest, ParticipantInput, ProofReport
from backend.security.mfa import AdminSession
from backend.security.rbac import (
    SUBMISSION_SUBROUTE_PERMISSIONS,
    Permission,
    role_has_permission,
    role_home_subroute,
    role_requires_mfa,
)
from backend.services.automation import automation_timeline
from backend.services.campaigns import required_receipt_dispatched_count
from backend.services.environment_settings import (
    EnvironmentSettingValue,
    RuntimeEnvironmentSettingsSnapshot,
)
from backend.services.organizer_users import OrganizerOnboardingBundle, OrganizerUserSummary
from backend.settings import AppSettings

_SETTINGS_SUBMISSION_SUBROUTES: Final[tuple[str, ...]] = (ADMIN_SUBROUTE_SETTINGS,)
_USERS_SUBMISSION_SUBROUTES: Final[tuple[str, ...]] = (ADMIN_SUBROUTE_USERS,)
_DASHBOARD_SUBMISSION_SUBROUTES: Final[tuple[str, ...]] = (
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_EMAIL_REVIEW,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
)


def _issue_submissions(
    session: AdminSession,
    admin_secret_path: str,
    subroutes: Sequence[str],
    *,
    enabled: bool,
) -> dict[str, str]:
    """Issue tokens, mutating pending-form state in session when enabled.

    Return {} without touching session when enabled is False.
    """
    if not enabled:
        return {}
    return {
        subroute: session.issue(admin_secret_path + subroute)
        for subroute in subroutes
        if role_has_permission(session.role, SUBMISSION_SUBROUTE_PERMISSIONS[subroute])
    }


class ViewerProfile(BaseModel):
    """Authenticated organizer identity and presentation-safe capabilities."""

    user_id: str
    username: str
    role: OrganizerRole
    role_label: str
    is_bootstrap: bool
    permissions: list[Permission]
    home_path: str


class OrganizerUserRow(BaseModel):
    """One organizer identity projected into the user administration page."""

    model_config = ConfigDict(from_attributes=True)
    user_id: str
    username: str
    role: OrganizerRole
    role_label: str
    enabled: bool
    mfa_required: bool
    is_bootstrap: bool
    credential_revision: int
    created_at: datetime | None
    updated_at: datetime | None


class OrganizerRoleOption(BaseModel):
    """One role choice shown with its summary and MFA requirement."""

    role: OrganizerRole
    label: str
    summary: str
    mfa_required: bool


class OnboardingPassPayload(BaseModel):
    """One-time organizer credentials safe to expose only to the current session."""

    user_id: str
    username: str
    role: OrganizerRole
    role_label: str
    portal_path: str
    pin: str | None
    mfa_secret: str | None
    provisioning_uri: str | None


def viewer_profile(session: AdminSession) -> ViewerProfile:
    """Build the identity and permissions projection for one session."""
    return ViewerProfile(
        user_id=session.user_id,
        username=session.username,
        role=session.role,
        role_label=ORGANIZER_ROLE_LABELS[session.role],
        is_bootstrap=session.is_bootstrap,
        permissions=[
            permission for permission in Permission if role_has_permission(session.role, permission)
        ],
        home_path=role_home_subroute(session.role),
    )


def onboarding_pass_payload(
    bundle: OrganizerOnboardingBundle,
    *,
    portal_path: str,
) -> OnboardingPassPayload | None:
    """Build one-time onboarding credentials when the bundle contains any secret."""
    if bundle.plaintext_pin is None and bundle.mfa_secret is None:
        return None
    return OnboardingPassPayload(
        user_id=bundle.user.user_id,
        username=bundle.user.username,
        role=bundle.user.role,
        role_label=ORGANIZER_ROLE_LABELS[bundle.user.role],
        portal_path=portal_path,
        pin=bundle.plaintext_pin,
        mfa_secret=bundle.mfa_secret,
        provisioning_uri=bundle.provisioning_uri,
    )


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


class EmailReview(BaseModel):
    """UI-safe identity of one uncertain queued email job."""

    giver_id: str
    kind: str
    draw_id: str | None = None


class Backlog(BaseModel):
    """Summary of waiting and review-required email requests."""

    counts: dict[RecoveryKind, dict[RecoveryState, int]]
    oldest_seconds: float | None
    checked_at: str | None
    reviews: list[EmailReview] = Field(default_factory=list)


class DeliveryStatus(BaseModel):
    """UI-safe campaign delivery progress combining queue and historical results."""

    recorded_at: str | None = None
    queued_count: int = 0
    sending_count: int = 0
    sent: list[str] = Field(default_factory=list)
    failed: list[str] = Field(default_factory=list)
    needs_review: list[str] = Field(default_factory=list)
    skipped_count: int = 0
    arrival_date_label: str = ""
    include_revealed: bool = False


class RuntimeSetting(BaseModel):
    """One UI-safe runtime value, its built-in default, and default state."""

    value: EnvironmentSettingValue
    default: EnvironmentSettingValue
    is_default: bool


class OrganizerSettings(Page):
    """Editable runtime values and versions without deployment or secret configuration."""

    viewer: ViewerProfile
    environment: AppEnv
    settings: dict[EnvironmentSettingName, RuntimeSetting]
    expected_updated_at: datetime | None
    automation_milestone_labels: dict[AutomationMilestone, str]
    submissions: dict[str, str]


class OrganizerUsersPage(Page):
    """Organizer identities, role choices, and one-time onboarding credentials."""

    viewer: ViewerProfile
    environment: AppEnv
    users: list[OrganizerUserRow]
    role_options: list[OrganizerRoleOption]
    onboarding: OnboardingPassPayload | None = None
    submissions: dict[str, str]


class Dashboard(Page):
    """Authenticated organizer response for event, participant, and delivery state."""

    viewer: ViewerProfile
    proof: ProofReport | None
    arrival_label: str
    entries: list[StatusRow]
    registrations: list[str]
    registration_ids: list[str]
    registration_open: bool
    integrity_ok: bool | None
    draw_id: str | None
    manifest_hash: str | None
    counts: dict[str, int]
    submissions: dict[str, str]
    deliveries: dict[EmailCampaignKind, DeliveryStatus]
    email_provider: str
    delivery_mode: str
    provider_label: str
    provider_ready: bool
    provider_note: str | None
    worker_checked_at: str | None
    worker_stale: bool
    automation_enabled: bool
    event_timezone: str
    automation_timeline: list[TimelineStep]
    campaign_labels: dict[EmailCampaignKind, str]
    queue_enabled: bool
    queue: Backlog | None
    receipt_min_dispatched_percent: int
    receipt_required_dispatched: int
    relay: bool


def organizer_settings(
    settings: AppSettings,
    session: AdminSession,
    snapshot: RuntimeEnvironmentSettingsSnapshot,
    manifest: DrawManifest | None,
    notice: str | None,
    *,
    issue_submissions: bool = True,
) -> OrganizerSettings:
    """Build a secret-free current/default projection with one scoped write token."""
    return OrganizerSettings(
        event=Event.model_validate(settings.for_draw(manifest)),
        message=notice,
        viewer=viewer_profile(session),
        environment=settings.app_env,
        settings={
            name: RuntimeSetting(
                value=snapshot.value(name),
                default=snapshot.default(name),
                is_default=snapshot.is_default(name),
            )
            for name in EnvironmentSettingName
        },
        expected_updated_at=snapshot.version,
        automation_milestone_labels=AUTOMATION_MILESTONE_LABELS,
        submissions=_issue_submissions(
            session,
            settings.admin_secret_path,
            _SETTINGS_SUBMISSION_SUBROUTES,
            enabled=issue_submissions,
        ),
    )


def organizer_users_page(
    settings: AppSettings,
    session: AdminSession,
    summaries: Sequence[OrganizerUserSummary],
    manifest: DrawManifest | None,
    notice: str | None,
    *,
    onboarding: OnboardingPassPayload | None = None,
    issue_submissions: bool = True,
) -> OrganizerUsersPage:
    """Build the organizer identity administration projection."""
    return OrganizerUsersPage(
        event=Event.model_validate(settings.for_draw(manifest)),
        message=notice,
        viewer=viewer_profile(session),
        environment=settings.app_env,
        users=[OrganizerUserRow.model_validate(summary) for summary in summaries],
        role_options=[
            OrganizerRoleOption(
                role=role,
                label=ORGANIZER_ROLE_LABELS[role],
                summary=ORGANIZER_ROLE_SUMMARIES[role],
                mfa_required=role_requires_mfa(role),
            )
            for role in OrganizerRole
        ],
        onboarding=onboarding,
        submissions=_issue_submissions(
            session,
            settings.admin_secret_path,
            _USERS_SUBMISSION_SUBROUTES,
            enabled=issue_submissions,
        ),
    )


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
    email_provider: str,
    delivery_mode: str,
    provider_label: str,
    provider_ready: bool,
    provider_note: str | None,
    worker_checked_at: str | None,
    worker_stale: bool,
    delivery_progress: dict[EmailCampaignKind, dict[str, object]] | None = None,
    redact_email: bool,
    issue_submissions: bool = True,
) -> Dashboard:
    """Build organizer data, redacting participant emails on Setup, Email, and Actions views."""
    submissions = _issue_submissions(
        session,
        settings.admin_secret_path,
        _DASHBOARD_SUBMISSION_SUBROUTES,
        enabled=issue_submissions,
    )
    event_settings = settings.for_draw(manifest)
    entries = [StatusRow.model_validate(entry) for entry in manifest.entries] if manifest else []
    if redact_email:
        for row in entries:
            row.giver_email = None
    historical = manifest.deliveries if manifest is not None else {}
    deliveries = {
        kind: DeliveryStatus.model_validate(
            {
                **(delivery.model_dump() if (delivery := historical.get(kind)) else {}),
                **((delivery_progress or {}).get(kind, {})),
            }
        )
        for kind in EmailCampaignKind
        if (manifest and kind in manifest.deliveries)
        or (delivery_progress and kind in delivery_progress)
    }
    return Dashboard(
        event=Event.model_validate(event_settings),
        viewer=viewer_profile(session),
        proof=manifest.proof_report if manifest else None,
        arrival_label=event_settings.target_arrival(),
        message=notice,
        entries=entries,
        registrations=[row.name for row in registrations],
        registration_ids=[row.giver_id for row in registrations],
        registration_open=registration_open,
        integrity_ok=manifest.verify_integrity() if manifest else None,
        draw_id=manifest.draw_id if manifest else None,
        manifest_hash=manifest.manifest_hash if manifest else None,
        counts=counts,
        submissions=submissions,
        deliveries=deliveries,
        queue_enabled=True,
        receipt_min_dispatched_percent=settings.receipt_min_dispatched_percent,
        receipt_required_dispatched=(
            required_receipt_dispatched_count(manifest, settings.receipt_min_dispatched_percent)
            if manifest
            else 0
        ),
        email_provider=email_provider,
        delivery_mode=delivery_mode,
        provider_label=provider_label,
        provider_ready=provider_ready,
        provider_note=provider_note,
        worker_checked_at=worker_checked_at,
        worker_stale=worker_stale,
        automation_enabled=settings.automation_enabled,
        event_timezone=settings.event_timezone,
        automation_timeline=automation_timeline(settings),
        campaign_labels=EMAIL_CAMPAIGN_LABELS,
        queue=Backlog(
            counts=summary.counts,
            checked_at=summary.checked_at,
            oldest_seconds=summary.oldest_pending.total_seconds()
            if summary.oldest_pending is not None
            else None,
            reviews=[
                EmailReview(
                    giver_id=job.giver_id,
                    kind=job.kind.value,
                    draw_id=job.draw_id,
                )
                for job in summary.review_jobs
            ],
        )
        if summary
        else None,
        relay=delivery_mode == EmailDeliveryMode.WEBHOOK and provider_ready,
    )
