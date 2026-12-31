"""Role-based permissions shared by organizer authentication and routes."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from backend.constants import (
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    EmailCampaignKind,
    OrganizerRole,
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
