"""Role-based permissions shared by organizer authentication and routes."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from backend.constants import (
    ADMIN_SUBROUTE_ACTIONS_PAGE,
    ADMIN_SUBROUTE_ACTIVITY_PAGE,
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
    ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
    ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
    ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_EMAIL_PAGE,
    ADMIN_SUBROUTE_EMAIL_REVIEW,
    ADMIN_SUBROUTE_EVENTS,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_LOGOUT,
    ADMIN_SUBROUTE_PAIRING_EDITOR,
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_SETTINGS,
    ADMIN_SUBROUTE_SETUP_PAGE,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    ADMIN_SUBROUTE_USERS,
    API_PREFIX,
    EmailCampaignKind,
    OrganizerRole,
    OrganizerTabKey,
)


class Permission(StrEnum):
    """Organizer capabilities enforced independently of presentation routes."""

    VIEW_OVERVIEW = "view_overview"
    VIEW_ACTIVITY = "view_activity"
    VIEW_SETUP = "view_setup"
    MANAGE_REGISTRATIONS = "manage_registrations"
    INITIALIZE_DRAW = "initialize_draw"
    VIEW_EMAIL = "view_email"
    SEND_FOLLOWUP_CAMPAIGNS = "send_followup_campaigns"
    SEND_ALL_CAMPAIGNS = "send_all_campaigns"
    VIEW_ACTIONS = "view_actions"
    UPDATE_CHECK_IN_STATUS = "update_check_in_status"
    RESET_PARTICIPANT_STATUS = "reset_participant_status"
    EXPORT_STATUS_WORKBOOKS = "export_status_workbooks"
    FORCE_REINITIALIZE_DRAW = "force_reinitialize_draw"
    DOWNLOAD_CAMPAIGN_DRAFTS = "download_campaign_drafts"
    CONFIRM_DIRECT_REVEAL = "confirm_direct_reveal"
    MANAGE_SETTINGS = "manage_settings"
    EDIT_PAIRINGS = "edit_pairings"
    VIEW_REVEAL_BOARD = "view_reveal_board"
    EXPORT_PAIRINGS_WORKBOOK = "export_pairings_workbook"
    MANAGE_USERS = "manage_users"


_COORDINATOR_PERMISSIONS = frozenset(
    {
        Permission.VIEW_OVERVIEW,
        Permission.VIEW_ACTIVITY,
        Permission.VIEW_EMAIL,
        Permission.SEND_FOLLOWUP_CAMPAIGNS,
        Permission.VIEW_ACTIONS,
        Permission.UPDATE_CHECK_IN_STATUS,
        Permission.EXPORT_STATUS_WORKBOOKS,
    }
)
_ADMIN_PERMISSIONS = frozenset(
    {
        *_COORDINATOR_PERMISSIONS,
        Permission.VIEW_SETUP,
        Permission.MANAGE_REGISTRATIONS,
        Permission.INITIALIZE_DRAW,
        Permission.SEND_ALL_CAMPAIGNS,
        Permission.RESET_PARTICIPANT_STATUS,
    }
)

ROLE_PERMISSIONS: Mapping[OrganizerRole, frozenset[Permission]] = MappingProxyType(
    {
        OrganizerRole.SUPERADMIN: frozenset(Permission),
        OrganizerRole.ADMIN: _ADMIN_PERMISSIONS,
        OrganizerRole.COORDINATOR: _COORDINATOR_PERMISSIONS,
        OrganizerRole.REVEALER: frozenset({Permission.VIEW_REVEAL_BOARD}),
    }
)

FOLLOWUP_CAMPAIGN_KINDS: frozenset[EmailCampaignKind] = frozenset(
    {
        EmailCampaignKind.REMINDERS,
        EmailCampaignKind.DISPATCH_REQUEST,
        EmailCampaignKind.DISPATCH_REMINDERS,
        EmailCampaignKind.RECEIPT_REQUEST,
        EmailCampaignKind.RECEIPT_REMINDERS,
        EmailCampaignKind.REVEAL_DAY,
        EmailCampaignKind.EVENT_THANK_YOU,
    }
)

SUBMISSION_SUBROUTE_PERMISSIONS: Mapping[str, Permission] = MappingProxyType(
    {
        ADMIN_SUBROUTE_INIT_DRAW: Permission.INITIALIZE_DRAW,
        ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS: Permission.INITIALIZE_DRAW,
        ADMIN_SUBROUTE_TOGGLE_REGISTRATION: Permission.MANAGE_REGISTRATIONS,
        ADMIN_SUBROUTE_EMAIL_ACTION: Permission.SEND_FOLLOWUP_CAMPAIGNS,
        ADMIN_SUBROUTE_EMAIL_REVIEW: Permission.SEND_ALL_CAMPAIGNS,
        ADMIN_SUBROUTE_RESET_STATUS: Permission.RESET_PARTICIPANT_STATUS,
        ADMIN_SUBROUTE_CONFIRM_FALLBACK: Permission.CONFIRM_DIRECT_REVEAL,
        ADMIN_SUBROUTE_CHECK_IN_STATUS: Permission.UPDATE_CHECK_IN_STATUS,
        ADMIN_SUBROUTE_SETTINGS: Permission.MANAGE_SETTINGS,
        ADMIN_SUBROUTE_USERS: Permission.MANAGE_USERS,
    }
)

TAB_PERMISSIONS: Mapping[OrganizerTabKey, Permission] = MappingProxyType(
    {
        OrganizerTabKey.OVERVIEW: Permission.VIEW_OVERVIEW,
        OrganizerTabKey.ACTIVITY: Permission.VIEW_ACTIVITY,
        OrganizerTabKey.SETUP: Permission.VIEW_SETUP,
        OrganizerTabKey.EMAIL: Permission.VIEW_EMAIL,
        OrganizerTabKey.ACTIONS: Permission.VIEW_ACTIONS,
        OrganizerTabKey.SETTINGS: Permission.MANAGE_SETTINGS,
        OrganizerTabKey.PAIRINGS: Permission.VIEW_REVEAL_BOARD,
        OrganizerTabKey.PAIRING_EDITOR: Permission.EDIT_PAIRINGS,
        OrganizerTabKey.USERS: Permission.MANAGE_USERS,
    }
)


def permissions_for_role(role: OrganizerRole) -> frozenset[Permission]:
    """Return the immutable permission set assigned to one organizer role."""
    return ROLE_PERMISSIONS[role]


def role_has_permission(role: OrganizerRole, permission: Permission) -> bool:
    """Return whether one role grants the requested organizer capability."""
    return permission in ROLE_PERMISSIONS[role]


def role_requires_mfa(role: OrganizerRole) -> bool:
    """Return whether an organizer role authenticates with a TOTP factor."""
    return role is not OrganizerRole.REVEALER


def role_home_subroute(role: OrganizerRole) -> str:
    """Return the role-specific organizer landing subroute, if one exists."""
    return ADMIN_SUBROUTE_PAIRINGS_PAGE if role is OrganizerRole.REVEALER else ""


def allowed_organizer_tabs(role: OrganizerRole) -> frozenset[OrganizerTabKey]:
    """Return the organizer tabs readable by one role."""
    return frozenset(
        tab for tab, permission in TAB_PERMISSIONS.items() if role_has_permission(role, permission)
    )


def filter_tab_revisions_for_role(
    revisions: Mapping[str, str], role: OrganizerRole
) -> dict[str, str]:
    """Return revisions for tabs allowed to the role, preserving input order."""
    allowed_keys = {tab.value for tab in allowed_organizer_tabs(role)}
    return {key: value for key, value in revisions.items() if key in allowed_keys}


def build_admin_route_permission_matrix(
    admin_secret_path: str,
) -> dict[tuple[str, str], Permission | None]:
    """Return the permission required by every mounted organizer endpoint."""
    root = admin_secret_path
    api_root = f"{root}{API_PREFIX}"
    return {
        ("POST", api_root): None,
        ("POST", f"{api_root}{ADMIN_SUBROUTE_LOGOUT}"): None,
        ("GET", f"{api_root}{ADMIN_SUBROUTE_EVENTS}"): None,
        ("GET", api_root): Permission.VIEW_OVERVIEW,
        ("GET", f"{api_root}{ADMIN_SUBROUTE_ACTIVITY_PAGE}"): Permission.VIEW_ACTIVITY,
        ("GET", f"{api_root}{ADMIN_SUBROUTE_SETUP_PAGE}"): Permission.VIEW_SETUP,
        ("GET", f"{api_root}{ADMIN_SUBROUTE_EMAIL_PAGE}"): Permission.VIEW_EMAIL,
        ("GET", f"{api_root}{ADMIN_SUBROUTE_ACTIONS_PAGE}"): Permission.VIEW_ACTIONS,
        ("GET", f"{api_root}{ADMIN_SUBROUTE_SETTINGS}"): Permission.MANAGE_SETTINGS,
        ("POST", f"{api_root}{ADMIN_SUBROUTE_SETTINGS}"): Permission.MANAGE_SETTINGS,
        ("GET", f"{api_root}{ADMIN_SUBROUTE_USERS}"): Permission.MANAGE_USERS,
        ("POST", f"{api_root}{ADMIN_SUBROUTE_USERS}"): Permission.MANAGE_USERS,
        ("GET", f"{api_root}{ADMIN_SUBROUTE_PAIRINGS_PAGE}"): Permission.VIEW_REVEAL_BOARD,
        ("GET", f"{api_root}{ADMIN_SUBROUTE_PAIRING_EDITOR}"): Permission.EDIT_PAIRINGS,
        ("POST", f"{api_root}{ADMIN_SUBROUTE_PAIRING_EDITOR}"): Permission.EDIT_PAIRINGS,
        ("POST", f"{api_root}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}"): (
            Permission.MANAGE_REGISTRATIONS
        ),
        ("POST", f"{api_root}{ADMIN_SUBROUTE_INIT_DRAW}"): Permission.INITIALIZE_DRAW,
        (
            "POST",
            f"{api_root}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}",
        ): Permission.INITIALIZE_DRAW,
        ("POST", f"{api_root}{ADMIN_SUBROUTE_EMAIL_ACTION}"): (Permission.SEND_FOLLOWUP_CAMPAIGNS),
        ("POST", f"{api_root}{ADMIN_SUBROUTE_EMAIL_REVIEW}"): Permission.SEND_ALL_CAMPAIGNS,
        ("POST", f"{api_root}{ADMIN_SUBROUTE_CHECK_IN_STATUS}"): (
            Permission.UPDATE_CHECK_IN_STATUS
        ),
        ("POST", f"{api_root}{ADMIN_SUBROUTE_CONFIRM_FALLBACK}"): (
            Permission.CONFIRM_DIRECT_REVEAL
        ),
        ("POST", f"{api_root}{ADMIN_SUBROUTE_RESET_STATUS}"): (Permission.RESET_PARTICIPANT_STATUS),
        ("GET", f"{root}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}"): (
            Permission.EXPORT_STATUS_WORKBOOKS
        ),
        ("GET", f"{root}{ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED}"): (
            Permission.EXPORT_STATUS_WORKBOOKS
        ),
        ("GET", f"{root}{ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED}"): (
            Permission.EXPORT_STATUS_WORKBOOKS
        ),
        ("GET", f"{root}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}"): (Permission.EXPORT_PAIRINGS_WORKBOOK),
        ("GET", f"{root}{ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE}"): Permission.VIEW_SETUP,
        ("GET", f"{root}{ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS}"): (
            Permission.MANAGE_REGISTRATIONS
        ),
    }
