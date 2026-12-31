"""Authenticated organizer identity administration routes."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus

from fastapi import APIRouter, Depends, Form, Request, Response

from backend.api import failure
from backend.api.organizer import (
    OnboardingPassPayload,
    onboarding_pass_payload,
    organizer_users_page,
)
from backend.constants import (
    ADMIN_SUBROUTE_USERS,
    AppEnv,
    OrganizerRole,
    OrganizerUserAction,
)
from backend.database import (
    DatabasePlugin,
    ManifestStorageError,
    OrganizerUserConflictError,
    OrganizerUserExistsError,
    OrganizerUserNotFoundError,
)
from backend.models.domain import DrawManifest
from backend.security.mfa import AdminAuthenticator, AdminSession
from backend.security.rbac import Permission
from backend.services.organizer_live import OrganizerLiveHub
from backend.services.organizer_users import (
    OrganizerOnboardingBundle,
    OrganizerSelfLockoutError,
    OrganizerUserValidationError,
    change_organizer_user_role,
    create_organizer_user,
    delete_organizer_user,
    list_organizer_users,
    reset_organizer_user_pin,
    rotate_organizer_user_mfa,
    set_organizer_user_enabled,
)
from backend.settings import AppSettings

logger = logging.getLogger(__name__)


type AuthorizeRequest = Callable[[Request, Permission | None], Awaitable[AdminSession | Response]]
type SerializeAssignments = Callable[[Request], AsyncIterator[None]]
type CheckSubmission = Callable[[Request, str], Awaitable[Response | None]]
type SuccessResponse = Callable[[Request, str, str], Response]
type LoadLiveManifest = Callable[[], Awaitable[DrawManifest | None]]


@dataclass(frozen=True, slots=True)
class _OrganizerUserForm:
    """Validated organizer identity action fields."""

    action: OrganizerUserAction
    username: str
    user_id: str
    role: OrganizerRole | None
    pin: str | None
    expected_updated_at: datetime | None
    confirmed_environment: AppEnv | None


def _parse_organizer_user_form(
    *,
    user_action: str,
    username: str,
    user_id: str,
    role: str,
    pin: str,
    expected_updated_at: str,
    confirm_environment: str,
) -> _OrganizerUserForm:
    """Return parsed action fields, or raise ValueError for unsupported or malformed input."""
    action = OrganizerUserAction(user_action.strip())
    confirmed_environment = (
        AppEnv(confirm_environment.strip().lower()) if confirm_environment.strip() else None
    )
    expected_version: datetime | None = None
    if action is not OrganizerUserAction.CREATE:
        expected_raw = expected_updated_at.strip()
        if not expected_raw:
            raise ValueError("Missing expected update time.")
        expected_version = datetime.fromisoformat(expected_raw.replace("Z", "+00:00"))
        if expected_version.tzinfo is None or expected_version.utcoffset() is None:
            raise ValueError("Expected update time must include a timezone.")
    selected_role = (
        OrganizerRole(role.strip())
        if action in {OrganizerUserAction.CREATE, OrganizerUserAction.SET_ROLE}
        else None
    )
    return _OrganizerUserForm(
        action=action,
        username=username,
        user_id=user_id.strip(),
        role=selected_role,
        pin=pin or None,
        expected_updated_at=expected_version,
        confirmed_environment=confirmed_environment,
    )


def _required_version(form: _OrganizerUserForm) -> datetime:
    """Return the validated compare-and-set version for a mutation."""
    if form.expected_updated_at is None:
        raise OrganizerUserValidationError("Check the organizer update fields.")
    return form.expected_updated_at


def _required_role(form: _OrganizerUserForm) -> OrganizerRole:
    """Return the validated role for a create or role-change action."""
    if form.role is None:
        raise OrganizerUserValidationError("Choose an organizer role.")
    return form.role


async def _apply_organizer_user_action(
    form: _OrganizerUserForm,
    *,
    settings: AppSettings,
    database: DatabasePlugin,
    session: AdminSession,
    pbkdf2_iterations: int,
) -> OrganizerOnboardingBundle | None:
    """Apply an action, returning one-time credentials for credential-producing changes.

    Validation, self-lockout, conflict, and storage errors propagate to the route handler.
    """
    if form.action is OrganizerUserAction.CREATE:
        return await create_organizer_user(
            settings,
            database,
            username=form.username,
            role=_required_role(form),
            pin=form.pin,
            actor_user_id=session.user_id,
            confirmed_environment=form.confirmed_environment,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    if form.action is OrganizerUserAction.SET_ROLE:
        return await change_organizer_user_role(
            settings,
            database,
            user_id=form.user_id,
            new_role=_required_role(form),
            expected_updated_at=_required_version(form),
            actor_user_id=session.user_id,
            confirmed_environment=form.confirmed_environment,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    if form.action is OrganizerUserAction.RESET_PIN:
        return await reset_organizer_user_pin(
            settings,
            database,
            user_id=form.user_id,
            new_pin=form.pin,
            expected_updated_at=_required_version(form),
            actor_user_id=session.user_id,
            confirmed_environment=form.confirmed_environment,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    if form.action is OrganizerUserAction.ROTATE_MFA:
        return await rotate_organizer_user_mfa(
            settings,
            database,
            user_id=form.user_id,
            expected_updated_at=_required_version(form),
            actor_user_id=session.user_id,
            confirmed_environment=form.confirmed_environment,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    if form.action in {OrganizerUserAction.ENABLE, OrganizerUserAction.DISABLE}:
        await set_organizer_user_enabled(
            settings,
            database,
            user_id=form.user_id,
            enabled=form.action is OrganizerUserAction.ENABLE,
            expected_updated_at=_required_version(form),
            actor_user_id=session.user_id,
            confirmed_environment=form.confirmed_environment,
        )
        return None
    if form.action is OrganizerUserAction.DELETE:
        await delete_organizer_user(
            settings,
            database,
            user_id=form.user_id,
            expected_updated_at=_required_version(form),
            actor_user_id=session.user_id,
            confirmed_environment=form.confirmed_environment,
        )
        return None
    raise OrganizerUserValidationError("Unsupported organizer user action.")


def register_organizer_users_routes(
    *,
    settings: AppSettings,
    database: DatabasePlugin,
    authenticator: AdminAuthenticator,
    live_hub: OrganizerLiveHub,
    authorize: AuthorizeRequest,
    check_submission: CheckSubmission,
    success: SuccessResponse,
    storage_unavailable: Callable[[], Response],
    sync_and_get_live_manifest: LoadLiveManifest,
    is_background_sync: Callable[[Request], bool],
    serialize_assignments: SerializeAssignments,
    pbkdf2_iterations: int,
) -> APIRouter:
    """Register focused organizer identity page and mutation endpoints."""
    router = APIRouter()
    users_url = settings.admin_secret_path + ADMIN_SUBROUTE_USERS

    @router.get(ADMIN_SUBROUTE_USERS)
    async def admin_users_page(request: Request) -> Response:
        """List organizer identities and any one-time onboarding credentials."""
        authorized = await authorize(request, Permission.MANAGE_USERS)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        try:
            summaries = await list_organizer_users(settings, database)
            manifest = await sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed on organizer users page.")
            return storage_unavailable()
        background_sync = is_background_sync(request)
        notice = None if background_sync else session.notices.pop(users_url, None)
        raw_onboarding = None if background_sync else session.consume_onboarding()
        onboarding = (
            OnboardingPassPayload.model_validate(raw_onboarding)
            if raw_onboarding is not None
            else None
        )
        return organizer_users_page(
            settings,
            session,
            summaries,
            manifest,
            notice,
            onboarding=onboarding,
            issue_submissions=not background_sync,
        ).response()

    @router.post(ADMIN_SUBROUTE_USERS, dependencies=[Depends(serialize_assignments)])
    async def admin_users_save(
        request: Request,
        user_action: str = Form(default=""),
        username: str = Form(default=""),
        user_id: str = Form(default=""),
        role: str = Form(default=""),
        pin: str = Form(default=""),
        expected_updated_at: str = Form(default=""),
        confirm_environment: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Apply a guarded action, returning user-safe 4xx or 503 responses for failures."""
        authorized = await authorize(request, Permission.MANAGE_USERS)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        if rejected := await check_submission(request, submission_id):
            return rejected
        try:
            form = _parse_organizer_user_form(
                user_action=user_action,
                username=username,
                user_id=user_id,
                role=role,
                pin=pin,
                expected_updated_at=expected_updated_at,
                confirm_environment=confirm_environment,
            )
        except ValueError:
            return failure(HTTPStatus.BAD_REQUEST, "Check your organizer user fields.")

        try:
            onboarding_bundle = await _apply_organizer_user_action(
                form,
                settings=settings,
                database=database,
                session=session,
                pbkdf2_iterations=pbkdf2_iterations,
            )
        except OrganizerUserValidationError as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        except OrganizerUserNotFoundError:
            return failure(HTTPStatus.NOT_FOUND, "Organizer user was not found.")
        except OrganizerUserExistsError:
            return failure(
                HTTPStatus.CONFLICT,
                "An organizer user with that identity or username already exists.",
            )
        except OrganizerUserConflictError:
            return failure(HTTPStatus.CONFLICT, "Organizer user changed before the write.")
        except OrganizerSelfLockoutError:
            return failure(HTTPStatus.CONFLICT, "This organizer change would lock you out.")
        except ManifestStorageError:
            logger.exception("Organizer user mutation storage write failed.")
            return storage_unavailable()

        if form.action is not OrganizerUserAction.CREATE:
            revoked = authenticator.sessions.revoke_user_sessions(form.user_id)
            live_hub.end_session_digests(revoked)
        if onboarding_bundle is not None:
            pass_payload = onboarding_pass_payload(
                onboarding_bundle,
                portal_path=settings.admin_secret_path,
            )
            session.pending_onboarding = (
                pass_payload.model_dump(mode="json") if pass_payload is not None else None
            )
        else:
            session.pending_onboarding = None
        return success(
            request,
            users_url,
            f"Organizer user action '{form.action.value}' completed.",
        )

    return router
