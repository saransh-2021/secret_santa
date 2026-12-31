"""Single source of truth for all domain constants across the Secret Santa platform."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from pathlib import Path


class AppEnv(StrEnum):
    """Runtime environment mode."""

    TEST = "test"
    LIVE = "live"


class OrganizerRole(StrEnum):
    """Authenticated organizer roles with distinct platform capabilities."""

    SUPERADMIN = "superadmin"
    ADMIN = "admin"
    COORDINATOR = "coordinator"
    REVEALER = "revealer"


class UserRole(StrEnum):
    """All authenticated identities supported by the platform."""

    SUPERADMIN = OrganizerRole.SUPERADMIN.value
    ADMIN = OrganizerRole.ADMIN.value
    COORDINATOR = OrganizerRole.COORDINATOR.value
    REVEALER = OrganizerRole.REVEALER.value
    PARTICIPANT = "participant"


ORGANIZER_ROLE_VALUES = tuple(role.value for role in OrganizerRole)
ORGANIZER_ROLE_LABELS: dict[OrganizerRole, str] = {
    OrganizerRole.SUPERADMIN: "Super Admin",
    OrganizerRole.ADMIN: "Event Admin",
    OrganizerRole.COORDINATOR: "Coordinator",
    OrganizerRole.REVEALER: "Reveal Host",
}
USER_ROLE_LABELS: dict[UserRole, str] = {
    UserRole(role.value): label for role, label in ORGANIZER_ROLE_LABELS.items()
} | {UserRole.PARTICIPANT: "Participant"}
ORGANIZER_ROLE_SUMMARIES: dict[OrganizerRole, str] = {
    OrganizerRole.SUPERADMIN: "Full platform administration and organizer management.",
    OrganizerRole.ADMIN: "Event setup, delivery, follow-up, and status administration.",
    OrganizerRole.COORDINATOR: "Monitoring, follow-up delivery, and participant status updates.",
    OrganizerRole.REVEALER: "Read-only access to the organizer reveal board.",
}


class OrganizerUserAction(StrEnum):
    """Lifecycle actions supported by organizer user administration."""

    CREATE = "create"
    SET_ROLE = "set_role"
    RESET_PIN = "reset_pin"
    ROTATE_MFA = "rotate_mfa"
    ENABLE = "enable"
    DISABLE = "disable"
    DELETE = "delete"


class ParticipantStatus(StrEnum):
    """Reveal lifecycle status for each participant entry."""

    PENDING = "PENDING"
    REVEALED = "REVEALED"
    FALLBACK_SENT = "FALLBACK_SENT"


class OutlookMode(StrEnum):
    """Desktop Outlook COM automation mode for the local organizer CLI."""

    NONE = "none"
    DRAFTS = "drafts"
    SEND = "send"


class RecipientPreference(StrEnum):
    """Recipient pool for a private pairing preview."""

    ANY = "any"
    SHORTLIST = "shortlist"


class CheckInPurpose(StrEnum):
    """Participant check-in workflow identity."""

    DISPATCH = "dispatch"
    RECEIPT = "receipt"


class AutomationMilestone(StrEnum):
    """Ordered lifecycle milestones scheduled by the organizer."""

    DRAW = "draw_at"
    REVEAL_REMINDER = "reveal_reminder_at"
    DIRECT_REVEAL = "direct_reveal_at"
    DISPATCH_REQUEST = "dispatch_request_at"
    DISPATCH_REMINDER = "dispatch_reminder_at"
    RECEIPT_REQUEST = "receipt_request_at"
    RECEIPT_REMINDER = "receipt_reminder_at"
    REVEAL_DAY = "reveal_day_at"
    THANK_YOU = "thank_you_at"


class AutomationStepStatus(StrEnum):
    """Durable scheduler progress for one lifecycle milestone."""

    ENQUEUING = "enqueuing"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    BLOCKED = "blocked"
    FAILED = "failed"


class TimelineStepState(StrEnum):
    """Public progress state for one lifecycle milestone."""

    UPCOMING = "upcoming"
    ACTIVE = "active"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    BLOCKED = "blocked"
    FAILED = "failed"


class AdminCheckInState(StrEnum):
    """Organizer-visible tri-state value for one participant check-in."""

    YES = "yes"
    NO = "no"
    UNANSWERED = "unanswered"

    @property
    def answer(self) -> bool | None:
        """Return the persisted representation for this organizer choice."""
        if self == AdminCheckInState.YES:
            return True
        if self == AdminCheckInState.NO:
            return False
        return None


class OrganizerCheckInReturnPage(StrEnum):
    """Organizer pages that may receive a manual check-in form submission."""

    ACTIVITY = "activity"
    ACTIONS = "actions"


class RecoveryKind(StrEnum):
    """Participant requests supported by both delivery methods."""

    PIN = "pin"
    DISPATCH = "dispatch"
    RECEIPT = "receipt"
    THANK_YOU = "thank_you"
    CHECK_IN = "check_in"
    CHECK_IN_DISPATCH = "check_in_dispatch"
    CHECK_IN_RECEIPT = "check_in_receipt"


class ThankYouImageFormat(StrEnum):
    """Static image input formats accepted for participant thank-you processing."""

    JPEG = "jpeg"
    PNG = "png"
    WEBP = "webp"
    HEIC = "heic"
    HEIF = "heif"
    AVIF = "avif"


class ThankYouImageMediaType(StrEnum):
    """Normalized encrypted thank-you image media type persisted for later email delivery."""

    JPEG = "image/jpeg"


MAX_THANK_YOU_IMAGES = 2
MAX_THANK_YOU_MULTIPART_BYTES = 24 * 1024 * 1024
MAX_THANK_YOU_IMAGE_PIXELS = 40_000_000
MAX_THANK_YOU_IMAGE_DIMENSION = 12_000
MAX_THANK_YOU_NORMALIZED_BYTES = 10 * 1024 * 1024
MAX_THANK_YOU_MESSAGE_BYTES = 16 * 1024
THANK_YOU_JPEG_QUALITY = 90
THANK_YOU_TABLE = "participant_thank_you_records"


CHECK_IN_RECOVERY_KIND_BY_PURPOSE: dict[CheckInPurpose, RecoveryKind] = {
    CheckInPurpose.DISPATCH: RecoveryKind.CHECK_IN_DISPATCH,
    CheckInPurpose.RECEIPT: RecoveryKind.CHECK_IN_RECEIPT,
}
CHECK_IN_RECOVERY_KINDS = frozenset(
    (RecoveryKind.CHECK_IN, *CHECK_IN_RECOVERY_KIND_BY_PURPOSE.values())
)


class RecoveryState(StrEnum):
    """Durable email queue lifecycle."""

    PENDING = "pending"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"
    SKIPPED = "skipped"


class EmailReviewAction(StrEnum):
    """Organizer decisions for an uncertain email outcome."""

    MARK_SENT = "mark_sent"
    RETRY = "retry"


class EmailWorkerPlugin(StrEnum):
    """Email transports that may run as an active local worker."""

    SMTP = "smtp"
    OUTLOOK = "outlook"


class DatabasePluginName(StrEnum):
    """The single primary database plugin a deployment runs on."""

    POSTGRES = "postgres"
    MONGODB = "mongodb"


class EmailPluginName(StrEnum):
    """Supported isolated email transport plugin names."""

    APPS_SCRIPT = "apps_script"
    OUTLOOK = "outlook"
    SMTP = "smtp"


class EmailPluginLabel(StrEnum):
    """Human-readable names for supported email transports."""

    APPS_SCRIPT = "Google Apps Script"
    OUTLOOK = "Outlook"
    SMTP = "SMTP"


class EmailPluginActionLabel(StrEnum):
    """Organizer action labels for supported email transports."""

    APPS_SCRIPT = "Send via Apps Script"
    OUTLOOK = "Send via Outlook"
    SMTP = "Send via SMTP"


class EnvironmentSettingName(StrEnum):
    """The fixed settings that may be stored in the environments table."""

    EMAIL_WORKER_POLL_SECONDS = "email_worker_poll_seconds"
    EVENT_NAME = "event_name"
    EVENT_BUDGET = "event_budget"
    EVENT_CURRENCY = "event_currency"
    DISPATCH_DATE = "dispatch_date"
    ARRIVAL_DATE = "arrival_date"
    REVEAL_DATE = "reveal_date"
    AUTOMATION_ENABLED = "automation_enabled"
    EVENT_TIMEZONE = "event_timezone"
    DRAW_AT = AutomationMilestone.DRAW.value
    REVEAL_REMINDER_AT = AutomationMilestone.REVEAL_REMINDER.value
    DIRECT_REVEAL_AT = AutomationMilestone.DIRECT_REVEAL.value
    DISPATCH_REQUEST_AT = AutomationMilestone.DISPATCH_REQUEST.value
    DISPATCH_REMINDER_AT = AutomationMilestone.DISPATCH_REMINDER.value
    RECEIPT_REQUEST_AT = AutomationMilestone.RECEIPT_REQUEST.value
    RECEIPT_REMINDER_AT = AutomationMilestone.RECEIPT_REMINDER.value
    REVEAL_DAY_AT = AutomationMilestone.REVEAL_DAY.value
    THANK_YOU_AT = AutomationMilestone.THANK_YOU.value
    DISPATCH_EMAIL_MAX_AGE_SECONDS = "dispatch_email_max_age_seconds"
    RECEIPT_EMAIL_MAX_AGE_SECONDS = "receipt_email_max_age_seconds"
    RECEIPT_MIN_DISPATCHED_PERCENT = "receipt_min_dispatched_percent"
    PIN_RECOVERY_MINUTES = "pin_recovery_minutes"
    RECOVERY_EMAIL_COOLDOWN_SECONDS = "recovery_email_cooldown_seconds"
    RECOVERY_IP_MAX_REQUESTS = "recovery_ip_max_requests"


DATABASE_PLUGIN_CHOICES = ", ".join(plugin.value for plugin in DatabasePluginName)


class DatabaseChangeDomain(StrEnum):
    """Coarse storage domains emitted when committed rows change."""

    MANIFEST = "manifest"
    REGISTRATIONS = "registrations"
    SETTINGS = "settings"
    QUEUE = "queue"
    USERS = "users"


class OrganizerTabKey(StrEnum):
    """Nine organizer workspace views with independent live-update revisions."""

    OVERVIEW = "overview"
    ACTIVITY = "activity"
    SETUP = "setup"
    EMAIL = "email"
    ACTIONS = "actions"
    SETTINGS = "settings"
    PAIRINGS = "pairings"
    PAIRING_EDITOR = "pairing-editor"
    USERS = "users"


class EmailCampaignKind(StrEnum):
    """Supported organizer email campaign types."""

    INVITES = "invites"
    REMINDERS = "reminders"
    DISPATCH_REQUEST = "dispatch_request"
    DISPATCH_REMINDERS = "dispatch_reminders"
    RECEIPT_REQUEST = "receipt_request"
    RECEIPT_REMINDERS = "receipt_reminders"
    UNREVEALED_FALLBACK = "unrevealed_fallback"
    REVEAL_DAY = "reveal_day"
    EVENT_THANK_YOU = "event_thank_you"


AUTOMATION_CAMPAIGN_KIND_BY_MILESTONE: dict[AutomationMilestone, EmailCampaignKind] = {
    AutomationMilestone.DRAW: EmailCampaignKind.INVITES,
    AutomationMilestone.REVEAL_REMINDER: EmailCampaignKind.REMINDERS,
    AutomationMilestone.DIRECT_REVEAL: EmailCampaignKind.UNREVEALED_FALLBACK,
    AutomationMilestone.DISPATCH_REQUEST: EmailCampaignKind.DISPATCH_REQUEST,
    AutomationMilestone.DISPATCH_REMINDER: EmailCampaignKind.DISPATCH_REMINDERS,
    AutomationMilestone.RECEIPT_REQUEST: EmailCampaignKind.RECEIPT_REQUEST,
    AutomationMilestone.RECEIPT_REMINDER: EmailCampaignKind.RECEIPT_REMINDERS,
    AutomationMilestone.REVEAL_DAY: EmailCampaignKind.REVEAL_DAY,
    AutomationMilestone.THANK_YOU: EmailCampaignKind.EVENT_THANK_YOU,
}
AUTOMATION_SUPERSEDED_BY: dict[AutomationMilestone, AutomationMilestone] = {
    AutomationMilestone.REVEAL_REMINDER: AutomationMilestone.DIRECT_REVEAL,
    AutomationMilestone.DISPATCH_REMINDER: AutomationMilestone.DISPATCH_REQUEST,
    AutomationMilestone.RECEIPT_REMINDER: AutomationMilestone.RECEIPT_REQUEST,
}
AUTOMATION_MILESTONE_LABELS: dict[AutomationMilestone, str] = {
    AutomationMilestone.DRAW: "Draw and invitations",
    AutomationMilestone.REVEAL_REMINDER: "Reveal reminder",
    AutomationMilestone.DIRECT_REVEAL: "Direct reveal fallback",
    AutomationMilestone.DISPATCH_REQUEST: "Dispatch request",
    AutomationMilestone.DISPATCH_REMINDER: "Dispatch reminder",
    AutomationMilestone.RECEIPT_REQUEST: "Receipt request",
    AutomationMilestone.RECEIPT_REMINDER: "Receipt reminder",
    AutomationMilestone.REVEAL_DAY: "Reveal Day announcement",
    AutomationMilestone.THANK_YOU: "Closing thank-you",
}
EMAIL_CAMPAIGN_LABELS: dict[EmailCampaignKind, str] = {
    EmailCampaignKind.INVITES: "Invitations",
    EmailCampaignKind.REMINDERS: "Pending reminders",
    EmailCampaignKind.DISPATCH_REQUEST: "Dispatch requests",
    EmailCampaignKind.DISPATCH_REMINDERS: "Dispatch reminders",
    EmailCampaignKind.RECEIPT_REQUEST: "Receipt requests",
    EmailCampaignKind.RECEIPT_REMINDERS: "Receipt reminders",
    EmailCampaignKind.UNREVEALED_FALLBACK: "Direct reveals",
    EmailCampaignKind.REVEAL_DAY: "Reveal Day announcement",
    EmailCampaignKind.EVENT_THANK_YOU: "Closing thank-you",
}
ARRIVAL_CAMPAIGN_KINDS = frozenset(
    {
        EmailCampaignKind.REMINDERS,
        EmailCampaignKind.DISPATCH_REQUEST,
        EmailCampaignKind.DISPATCH_REMINDERS,
        EmailCampaignKind.RECEIPT_REQUEST,
        EmailCampaignKind.RECEIPT_REMINDERS,
    }
)


class OrganizerCommand(StrEnum):
    """Non-dispatch organizer commands used by the parser and entry point."""

    INIT_DRAW = "init-draw"
    SEND_REMINDERS = "send-reminders"
    SEND_UNREVEALED = "send-unrevealed"
    SEND_CAMPAIGN = "send-campaign"
    SETUP_MFA = "setup-mfa"
    GENERATE_TEMPLATE = "generate-template"
    PROCESS_EMAIL_REQUESTS = "process-email-requests"
    RETRY_CAMPAIGN = "retry-campaign"
    SET_CHECK_IN = "set-check-in"
    PAIRINGS = "pairings"
    WATCH_EMAIL_REQUESTS = "watch-email-requests"
    CHECK_ENV = "check-env"
    SETTINGS = "settings"
    USERS = "users"


DRAFTS_DIR = Path("drafts")
INVITE_DIR = DRAFTS_DIR / EmailCampaignKind.INVITES.value
REMINDER_DIR = DRAFTS_DIR / EmailCampaignKind.REMINDERS.value
UNREVEALED_DIR = DRAFTS_DIR / "unrevealed"
PARTICIPANT_TEMPLATE_PATH = DRAFTS_DIR / "sample_participants.xlsx"
MAX_GROUPED_EMAIL_RECIPIENTS = 50

DRAFT_STEMS = {
    EmailCampaignKind.INVITES: "invite",
    EmailCampaignKind.REMINDERS: "reminder",
    EmailCampaignKind.UNREVEALED_FALLBACK: "direct_reveal",
    EmailCampaignKind.DISPATCH_REQUEST: EmailCampaignKind.DISPATCH_REQUEST.value,
    EmailCampaignKind.DISPATCH_REMINDERS: "dispatch_reminder",
    EmailCampaignKind.RECEIPT_REQUEST: EmailCampaignKind.RECEIPT_REQUEST.value,
    EmailCampaignKind.RECEIPT_REMINDERS: "receipt_reminder",
    EmailCampaignKind.REVEAL_DAY: "reveal_day",
    EmailCampaignKind.EVENT_THANK_YOU: "event_thank_you",
}


class DispatchCampaign(StrEnum):
    """Organizer commands for initial requests and pending-only follow-ups."""

    REQUEST = "send-dispatch-request"
    REMINDERS = "send-dispatch-reminders"

    @property
    def kind(self) -> EmailCampaignKind:
        """Return the corresponding shared web and CLI campaign."""
        if self == DispatchCampaign.REQUEST:
            return EmailCampaignKind.DISPATCH_REQUEST
        return EmailCampaignKind.DISPATCH_REMINDERS


DISPATCH_KINDS = frozenset(command.kind for command in DispatchCampaign)


class ReceiptCampaign(StrEnum):
    """Organizer commands for gift-receipt requests and pending-only follow-ups."""

    REQUEST = "send-receipt-request"
    REMINDERS = "send-receipt-reminders"

    @property
    def kind(self) -> EmailCampaignKind:
        """Return the corresponding shared web and CLI receipt campaign."""
        if self == ReceiptCampaign.REQUEST:
            return EmailCampaignKind.RECEIPT_REQUEST
        return EmailCampaignKind.RECEIPT_REMINDERS


RECEIPT_KINDS = frozenset(command.kind for command in ReceiptCampaign)


class DispatchAnswer(StrEnum):
    """Participant gift-dispatch confirmation choice submitted via POST /dispatch-status."""

    YES = "yes"
    NO = "no"


class ParticipantText(StrEnum):
    """Shared participant actions and headings for web, plain text and HTML mail."""

    DISPATCHED = "Dispatched!"
    RECEIVED = "Received!"
    NOT_YET = "Not Yet"
    CHECK_IN = "Gift Dispatch Check-in"
    RECEIPT_CHECK_IN = "Gift Receipt Check-in"
    CHECK_IN_UPDATE = "Gift Status Update"
    DISPATCH_REMINDER = "Urgent Gift Dispatch Reminder"
    RECEIPT_REMINDER = "Gift Receipt Reminder"
    REMINDER = "Secret Santa Reminder"
    PORTAL = "Open Secret Santa Portal"
    FORGOT_PIN = "Forgot PIN?"
    RESEND_DISPATCH = "Resend Dispatch Email"
    RESEND_RECEIPT = "Resend Receipt Email"
    RECOVER_PIN = "Recover your private PIN"


class DispatchExportLabel(StrEnum):
    """Spreadsheet cell value representing a participant's gift-dispatch confirmation state."""

    YES = "YES"
    NO = "NO"
    UNANSWERED = "UNANSWERED"


class RegistrationAction(StrEnum):
    """Organizer toggle action controlling public signup availability on /register."""

    OPEN = "open"
    CLOSE = "close"


class EmailDeliveryMode(StrEnum):
    """Admin portal campaign output delivery mode."""

    ZIP = "zip"
    WEBHOOK = "webhook"
    QUEUE = "queue"


class ResetScope(StrEnum):
    """Admin reveal-status reset target scope."""

    SINGLE = "single"
    ALL = "all"
    FALLBACK_ONLY = "fallback_only"


@dataclass(frozen=True, slots=True)
class CheckInSpec:
    """Purpose-specific names and constants for one participant check-in workflow."""

    purpose: CheckInPurpose
    status_attr: str
    status_at_attr: str
    request_attr: str
    answer_form_field: str
    token_form_field: str
    status_route: str
    email_route: str
    resend_route: str
    portal_signer_salt: str
    email_signer_salt: str
    claim_prefix: str
    claim_max_age_seconds: int
    email_max_age_setting: str
    request_campaign_kind: EmailCampaignKind
    reminder_campaign_kind: EmailCampaignKind
    recovery_kind: RecoveryKind
    export_headers: tuple[str, ...]
    export_sheet_name: str


OUTLOOK_OL_MAIL_ITEM = 0
TRUTHY_FORM_VALUES: frozenset[str] = frozenset({"1", "true", "on", "yes"})
TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})


# Spreadsheet column headers (input workbook)
COL_NAME = "Name"
COL_INTERESTS = "Interests"
COL_ADDRESS = "Address"
COL_PHONE = "Phone Number"
COL_EMAIL = "Email-id"
COL_PLEASE_AVOID = "Please Avoid (Optional)"

EXPECTED_INPUT_HEADERS: tuple[str, ...] = (
    COL_NAME,
    COL_INTERESTS,
    COL_ADDRESS,
    COL_PHONE,
    COL_EMAIL,
    COL_PLEASE_AVOID,
)

REQUIRED_INPUT_HEADERS: tuple[str, ...] = (
    COL_NAME,
    COL_ADDRESS,
    COL_EMAIL,
)

DEFAULT_MISSING_PHONE_TEXT = "ask the admins for the contact number"

# Spreadsheet column headers (unrevealed & reveal-day pairings export workbooks)
EXPORT_COL_GIVER_ID = "Giver ID"
EXPORT_COL_NAME = COL_NAME
EXPORT_COL_SANTA_NAME = "Secret Santa (Giver)"
EXPORT_COL_RECIPIENT_NAME = "Gifted To (Recipient)"
EXPORT_COL_EMAIL = COL_EMAIL
EXPORT_COL_STATUS = "Status"
EXPORT_COL_DISPATCHED = "Gift Dispatched"
EXPORT_COL_RECEIVED = "Gift Received"
EXPORT_COL_DRAW_ID = "Draw ID"

UNREVEALED_EXPORT_HEADERS: tuple[str, ...] = (
    EXPORT_COL_GIVER_ID,
    EXPORT_COL_NAME,
    EXPORT_COL_EMAIL,
    EXPORT_COL_STATUS,
    EXPORT_COL_DRAW_ID,
)

UNDISPATCHED_EXPORT_HEADERS: tuple[str, ...] = (
    EXPORT_COL_GIVER_ID,
    EXPORT_COL_NAME,
    EXPORT_COL_EMAIL,
    EXPORT_COL_STATUS,
    EXPORT_COL_DISPATCHED,
    EXPORT_COL_DRAW_ID,
)

UNRECEIVED_EXPORT_HEADERS: tuple[str, ...] = (
    EXPORT_COL_GIVER_ID,
    EXPORT_COL_NAME,
    EXPORT_COL_EMAIL,
    EXPORT_COL_STATUS,
    EXPORT_COL_RECEIVED,
    EXPORT_COL_DRAW_ID,
)

PAIRINGS_EXPORT_HEADERS: tuple[str, ...] = (
    EXPORT_COL_GIVER_ID,
    EXPORT_COL_SANTA_NAME,
    EXPORT_COL_EMAIL,
    EXPORT_COL_RECIPIENT_NAME,
    EXPORT_COL_STATUS,
    EXPORT_COL_DRAW_ID,
)

PARTICIPANTS_DEFAULT_SHEET_NAME = "Participants"
UNREVEALED_SHEET_NAME = "Unrevealed"
UNDISPATCHED_SHEET_NAME = "Undispatched"
UNRECEIVED_SHEET_NAME = "Unreceived"
PAIRINGS_SHEET_NAME = "Pairings"

# Spreadsheet formula injection dangerous leading characters
FORMULA_DANGEROUS_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")

# Event & festive branding defaults
DEFAULT_EVENT_NAME = "Secret Santa"
DEFAULT_EVENT_BUDGET = 500
DEFAULT_EVENT_CURRENCY = "INR"
DEFAULT_EVENT_TIMEZONE = "UTC"
DEFAULT_DISPATCH_MONTH_DAY = (12, 15)
DEFAULT_REVEAL_MONTH_DAY = (12, 22)
TEST_PORTAL_BASE_URL = "http://127.0.0.1:8000"

BRAND_CRIMSON = "#a31d24"
BRAND_CREAM = "#faf3e3"
BRAND_FOREST = "#185c37"
DISPATCH_BUTTON_TEXT = "#ffffff"
DISPATCH_YES_BACKGROUND = "#e2efe7"
DISPATCH_NO_BACKGROUND = "#f5e6e8"

# Cryptographic parameters (PBKDF2-HMAC-SHA256 + AES-256-GCM)
ASCII_PRINTABLE_MIN_CODEPOINT = 32
ASCII_DELETE_CODEPOINT = 127
BASE62_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
BASE62_PIN_LENGTH = 8
MIN_BASE62_PIN_LENGTH = 6
PBKDF2_ITERATIONS = 210_000
AES_KEY_BYTES = 32
AES_NONCE_BYTES = 12
KDF_SALT_BYTES = 16
ORGANIZER_PIN_VERIFIER_BYTES = KDF_SALT_BYTES + AES_KEY_BYTES
COMMITMENT_SALT_BYTES = 16
PAYLOAD_LENGTH_HEADER_BYTES = 2
UNIFORM_PAYLOAD_BYTES = 512
MIN_SECRET_LENGTH = 32
MIN_ADMIN_PIN_LENGTH = 6
MIN_MFA_SECRET_BASE32_LENGTH = 26
SHA256_HEX_LENGTH = 64
COMMITMENT_DISPLAY_PREFIX_LENGTH = 12

# Bounded input limits
MIN_PARTICIPANTS = 2
PAIRING_SWAP_SIZE = 3
MAX_PARTICIPANTS = 500
MAX_EXCEL_FILE_BYTES = 5 * 1024 * 1024
MAX_XLSX_ARCHIVE_ENTRIES = 128
MAX_XLSX_UNCOMPRESSED_BYTES = 25 * 1024 * 1024
MAX_WORKSHEET_SCAN_ROWS = 5_000
MAX_WORKSHEET_SCAN_COLS = 16
XLSX_ZIP_MAGIC_PREFIX = b"PK\x03\x04"
MIN_PHONE_DIGITS = 7
MAX_PHONE_DIGITS = 15
MAX_CREDENTIAL_INPUT_LENGTH = 32
MAX_DISPATCH_ANSWER_LENGTH = 8
MAX_SIGNED_TOKEN_LENGTH = 256
MAX_CLIENT_IP_LENGTH = 64
DEFAULT_RATE_LIMIT_MAX_KEYS = 4096
MAX_PAIRINGS_CACHE_ENTRIES = 4
MAX_DOWNLOAD_SLUG_LENGTH = 48

# Registration-contact settings
REGISTRATION_CONTACT_AAD = b"secret-santa-registration-contact-v1"
PIN_VAULT_AAD_SUFFIX = ":pin"

# Database plugin storage names
DEFAULT_DATABASE_NAME = "secret_santa"
SETTINGS_TABLE = "settings"
SETTINGS_REVISION_KEY = "settings_revision"
DRAWS_TABLE = "draws"
PARTICIPANTS_TABLE = "participants"
RELATIONAL_REGISTRATIONS_TABLE = "registrations"
EMAILS_TABLE = "emails"
DRAW_ID_MAX_LENGTH = 64
ORGANIZER_USERS_TABLE = "organizer_users"
MONGO_ID_FIELD = "_id"
DEFAULT_ADMIN_USERNAME = "superadmin"
BOOTSTRAP_ORGANIZER_USER_ID = "org_bootstrap"
ORGANIZER_USER_ID_PREFIX = "org_"
ORGANIZER_USER_ID_HEX_BYTES = 10
ORGANIZER_USER_ID_MAX_LENGTH = 64
ORGANIZER_USERNAME_MIN_LENGTH = 3
ORGANIZER_USERNAME_MAX_LENGTH = 32
ORGANIZER_ROLE_MAX_LENGTH = max(len(role.value) for role in OrganizerRole)
ORGANIZER_USERNAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{1,30}[a-z0-9]$"
ORGANIZER_PIN_MIN_LENGTH = 8
ORGANIZER_PIN_MAX_LENGTH = 128
ORGANIZER_MFA_AAD = b"secret-santa-organizer-mfa-v1"
MIN_WEBHOOK_SECRET_LENGTH = 16
DEFAULT_SMTP_PORT = 587
ALLOWED_LIVE_SMTP_PORTS: frozenset[int] = frozenset({465, 587})
SMTP_TIMEOUT_SECONDS = 30.0
FORBIDDEN_WEBHOOK_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
    }
)
FORBIDDEN_WEBHOOK_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
)
# Email domains reserved for testing (RFC 2606 / RFC 6761); mail to them never reaches a person.
RESERVED_TEST_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {"example.com", "example.net", "example.org"}
)
RESERVED_TEST_EMAIL_SUFFIXES: tuple[str, ...] = (".example", ".test", ".invalid", ".localhost")

HTTP_CONNECT_TIMEOUT = 5.0
HTTP_READ_TIMEOUT = 10.0
HTTP_WRITE_TIMEOUT = 10.0
HTTP_POOL_TIMEOUT = 5.0
DATABASE_CONNECT_TIMEOUT_SECONDS = HTTP_CONNECT_TIMEOUT
DATABASE_COMMAND_TIMEOUT_SECONDS = HTTP_READ_TIMEOUT

SELF_PING_INTERVAL_SECONDS = 600.0
RENDER_PLATFORM_ENV = "RENDER"
RENDER_EXTERNAL_URL_ENV = "RENDER_EXTERNAL_URL"

# HTTP routes & admin sub-routes
API_PREFIX = "/api"
ROUTE_INDEX = "/"
ROUTE_REGISTER = "/register"
ROUTE_POSTAL_CODE = "/postal-code"
ROUTE_REVEAL = "/reveal"
ROUTE_DISPATCH_STATUS = "/dispatch-status"
ROUTE_DISPATCH_EMAIL = "/dispatch-confirm"
ROUTE_RECEIPT_STATUS = "/receipt-status"
ROUTE_RECEIPT_EMAIL = "/receipt-confirm"
ROUTE_CHECK_IN_EMAIL = "/check-in-confirm"
ROUTE_THANK_YOU_VIEW = "/thank-you-view"
ROUTE_THANK_YOU_IMAGE = "/thank-you-image/{image_id}"
ROUTE_FORGOT_PIN = "/forgot-pin"
ROUTE_RESEND_CHECK_IN = "/resend-check-in"
ROUTE_RESEND_DISPATCH = "/resend-dispatch"
ROUTE_RESEND_RECEIPT = "/resend-receipt"
ROUTE_RECOVER_PIN = "/recover-pin"
ROUTE_EMAIL_CONSUMER_CLAIM = "/email-consumer/claim"
ROUTE_EMAIL_CONSUMER_FINISH = "/email-consumer/finish"
ROUTE_HEALTH = "/health"
ROUTE_PING = "/ping"
PING_RESPONSE_TEXT = "pong"
DEFAULT_ADMIN_SECRET_PATH = "/reveal_yourself/admin/superuser"  # noqa: S105
ADMIN_SUBROUTE_LOGOUT = "/logout"
ADMIN_SUBROUTE_SETUP_PAGE = "/setup"
ADMIN_SUBROUTE_EMAIL_PAGE = "/email"
ADMIN_SUBROUTE_ACTIONS_PAGE = "/actions"
ADMIN_SUBROUTE_ACTIVITY_PAGE = "/activity"
ADMIN_SUBROUTE_SETTINGS = "/settings"
ADMIN_SUBROUTE_USERS = "/users"
ADMIN_SUBROUTE_PAIRINGS_PAGE = "/pairings"
ADMIN_SUBROUTE_PAIRING_EDITOR = "/pairing-editor"
ADMIN_SUBROUTE_EVENTS = "/events"
ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED = "/download-unrevealed.xlsx"
ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED = "/download-undispatched.xlsx"
ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED = "/download-unreceived.xlsx"
ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS = "/download-pairings.xlsx"
ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS = "/download-registrations.xlsx"
ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE = "/download-template.xlsx"
ADMIN_SUBROUTE_INIT_DRAW = "/init-draw"
ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS = "/init-draw-from-registrations"
ADMIN_SUBROUTE_TOGGLE_REGISTRATION = "/toggle-registration"
ADMIN_SUBROUTE_EMAIL_ACTION = "/email-action"
ADMIN_SUBROUTE_EMAIL_REVIEW = "/email-review"
ADMIN_SUBROUTE_CONFIRM_FALLBACK = "/confirm-fallback"
ADMIN_SUBROUTE_RESET_STATUS = "/reset-status"
ADMIN_SUBROUTE_CHECK_IN_STATUS = "/check-in-status"

FORBIDDEN_ADMIN_PATHS: frozenset[str] = frozenset(
    {
        ROUTE_INDEX,
        ROUTE_REGISTER,
        "/admin",
        "/login",
        ADMIN_SUBROUTE_LOGOUT,
        ROUTE_REVEAL,
        ROUTE_DISPATCH_STATUS,
        ROUTE_DISPATCH_EMAIL,
        ROUTE_RECEIPT_STATUS,
        ROUTE_RECEIPT_EMAIL,
        ROUTE_CHECK_IN_EMAIL,
        ROUTE_THANK_YOU_VIEW,
        ROUTE_FORGOT_PIN,
        ROUTE_RESEND_CHECK_IN,
        ROUTE_RESEND_DISPATCH,
        ROUTE_RESEND_RECEIPT,
        ROUTE_RECOVER_PIN,
        ROUTE_HEALTH,
        ROUTE_PING,
        "/docs",
        "/openapi.json",
        "/redoc",
    }
)

# Session, MFA & Rate Limiting parameters
ADMIN_SESSION_COOKIE_NAME = "ss_admin_session"
ADMIN_SESSION_MAX_AGE_SECONDS = 3600
DEFAULT_ADMIN_SESSION_IDLE_SECONDS = 15 * 60
MAX_ACTIVE_ADMIN_SESSIONS = 128
MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION = 4
MAX_ORGANIZER_LIVE_QUEUE_SIZE = 32
ORGANIZER_SSE_HEARTBEAT_SECONDS = 25.0
ORGANIZER_DIGEST_HEX_LENGTH = 16
POSTGRES_CHANGE_CHANNEL_PREFIX = "secret_santa_changes_"
POSTGRES_LISTEN_RECONNECT_SECONDS = 1.0
MONGO_CHANGE_STREAM_MAX_AWAIT_MS = 5000
MONGO_CHANGE_STREAM_RECONNECT_SECONDS = 1.0
MONGO_CHANGE_STREAM_UNSUPPORTED_CODES: frozenset[int] = frozenset({40573, 136, 303})
MAX_PENDING_ADMIN_FORMS = 64
ADMIN_SESSION_SIGNER_SALT = "secret-santa-admin-session-v1"
ADMIN_CLAIM_PREFIX = "admin"
DISPATCH_SIGNER_SALT = "secret-santa-dispatch-signer-v1"
DISPATCH_CLAIM_MAX_AGE_SECONDS = 3600
DISPATCH_CLAIM_PREFIX = "dispatch"
DISPATCH_EMAIL_SIGNER_SALT = "secret-santa-dispatch-email-v1"
RECEIPT_SIGNER_SALT = "secret-santa-receipt-signer-v1"
RECEIPT_CLAIM_PREFIX = "receipt"
RECEIPT_CLAIM_MAX_AGE_SECONDS = 3600
RECEIPT_EMAIL_SIGNER_SALT = "secret-santa-receipt-email-v1"
CHECK_IN_EMAIL_SIGNER_SALT = "secret-santa-check-in-email-v1"
SECONDS_PER_DAY = int(timedelta(days=1).total_seconds())
DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS = 7 * SECONDS_PER_DAY
DEFAULT_RECEIPT_EMAIL_MAX_AGE_SECONDS = 7 * SECONDS_PER_DAY
DEFAULT_RECEIPT_MIN_DISPATCHED_PERCENT = 30
PERCENTAGE_SCALE = 100
MAX_RECEIPT_MIN_DISPATCHED_PERCENT = PERCENTAGE_SCALE
DEFAULT_RECOVERY_EMAIL_COOLDOWN_SECONDS = 300
RECOVERY_QUEUE_TABLE = "participant_email_requests"
RECOVERY_WORKER_TABLE = "participant_email_worker"
AES_GCM_TAG_BYTES = 16
DEFAULT_EMAIL_QUEUE_RETENTION_HOURS = 7 * 24
MIN_EMAIL_QUEUE_RETENTION_HOURS = 1
MAX_EMAIL_QUEUE_RETENTION_HOURS = 30 * 24
RECOVERY_QUEUE_TTL_SECONDS = int(
    timedelta(hours=DEFAULT_EMAIL_QUEUE_RETENTION_HOURS).total_seconds()
)
RECOVERY_CLAIM_SECONDS = 300
RECOVERY_POLL_SECONDS = 60
AUTOMATION_MAX_SLEEP_SECONDS = 60.0
MIN_EMAIL_WORKER_POLL_SECONDS = 5
WATCHED_MONGO_COLLECTIONS: tuple[str, ...] = (
    DRAWS_TABLE,
    PARTICIPANTS_TABLE,
    RELATIONAL_REGISTRATIONS_TABLE,
    EMAILS_TABLE,
    SETTINGS_TABLE,
    RECOVERY_QUEUE_TABLE,
    RECOVERY_WORKER_TABLE,
    ORGANIZER_USERS_TABLE,
)
MAX_EMAIL_WORKER_POLL_SECONDS = 3600
DEFAULT_EMAIL_WORKER_POLL_SECONDS = 60
WORKER_STALE_MULTIPLIER = 3
WORKER_MIN_ACTIVE_WINDOW_SECONDS = 180
EMAIL_WORKER_QUEUE_LABELS = {
    EmailWorkerPlugin.SMTP: "Queue for active worker (SMTP)",
    EmailWorkerPlugin.OUTLOOK: "Queue for active worker (Outlook)",
}
EMAIL_WORKER_OFFLINE_LABELS = {
    EmailWorkerPlugin.SMTP: "Queue for SMTP worker (offline)",
    EmailWorkerPlugin.OUTLOOK: "Queue for Outlook worker (offline)",
}
EMAIL_WORKER_INACTIVE_LABEL = "Email queue (waiting for consumer)"
EMAIL_WORKER_INACTIVE_NOTE = (
    "Email requests will remain queued until an Apps Script, SMTP or Outlook consumer starts."
)
EMAIL_WORKER_OFFLINE_NOTE = (
    "Email requests will remain queued until the registered local worker comes online."
)
EMAIL_WORKER_APPS_SCRIPT_LABEL = "Queue for Apps Script consumer"
EMAIL_WORKER_APPS_SCRIPT_NOTE = (
    "Email requests remain queued until the Apps Script polling trigger runs."
)
RECOVERY_BATCH_SIZE = 50
DEFAULT_RECOVERY_IP_MAX_REQUESTS = 10
DEFAULT_PIN_RECOVERY_MINUTES = 60
MAX_PIN_RECOVERY_MINUTES = 4 * 60
EMAIL_KIND_VALUES = tuple(kind.value for kind in (*RecoveryKind, *EmailCampaignKind))
EMAIL_STATE_VALUES = tuple(state.value for state in RecoveryState)
PARTICIPANT_STATUS_VALUES = tuple(status.value for status in ParticipantStatus)
MAX_RECOVERY_EMAIL_COOLDOWN_SECONDS = 3600
MAX_RECOVERY_REQUESTS_PER_CLIENT = 100
PIN_RECOVERY_TOKEN_BYTES = 32
MAX_RECOVERY_EMAIL_LENGTH = 254
SESSION_NONCE_BYTES = 16
EMAIL_CONSUMER_AUTH_HEADER = "X-Email-Consumer-Secret"
EMAIL_CONSUMER_RECEIPT_SALT = "secret-santa-email-consumer-receipt-v1"

CHECK_IN_SPECS: dict[CheckInPurpose, CheckInSpec] = {
    CheckInPurpose.DISPATCH: CheckInSpec(
        purpose=CheckInPurpose.DISPATCH,
        status_attr="dispatched",
        status_at_attr="dispatched_at",
        request_attr="dispatch_request",
        answer_form_field="dispatched",
        token_form_field="dispatch_token",  # noqa: S106
        status_route=ROUTE_DISPATCH_STATUS,
        email_route=ROUTE_DISPATCH_EMAIL,
        resend_route=ROUTE_RESEND_DISPATCH,
        portal_signer_salt=DISPATCH_SIGNER_SALT,
        email_signer_salt=DISPATCH_EMAIL_SIGNER_SALT,
        claim_prefix=DISPATCH_CLAIM_PREFIX,
        claim_max_age_seconds=DISPATCH_CLAIM_MAX_AGE_SECONDS,
        email_max_age_setting="dispatch_email_max_age_seconds",
        request_campaign_kind=EmailCampaignKind.DISPATCH_REQUEST,
        reminder_campaign_kind=EmailCampaignKind.DISPATCH_REMINDERS,
        recovery_kind=RecoveryKind.DISPATCH,
        export_headers=UNDISPATCHED_EXPORT_HEADERS,
        export_sheet_name=UNDISPATCHED_SHEET_NAME,
    ),
    CheckInPurpose.RECEIPT: CheckInSpec(
        purpose=CheckInPurpose.RECEIPT,
        status_attr="received",
        status_at_attr="received_at",
        request_attr="receipt_request",
        answer_form_field="received",
        token_form_field="receipt_token",  # noqa: S106
        status_route=ROUTE_RECEIPT_STATUS,
        email_route=ROUTE_RECEIPT_EMAIL,
        resend_route=ROUTE_RESEND_RECEIPT,
        portal_signer_salt=RECEIPT_SIGNER_SALT,
        email_signer_salt=RECEIPT_EMAIL_SIGNER_SALT,
        claim_prefix=RECEIPT_CLAIM_PREFIX,
        claim_max_age_seconds=RECEIPT_CLAIM_MAX_AGE_SECONDS,
        email_max_age_setting="receipt_email_max_age_seconds",
        request_campaign_kind=EmailCampaignKind.RECEIPT_REQUEST,
        reminder_campaign_kind=EmailCampaignKind.RECEIPT_REMINDERS,
        recovery_kind=RecoveryKind.RECEIPT,
        export_headers=UNRECEIVED_EXPORT_HEADERS,
        export_sheet_name=UNRECEIVED_SHEET_NAME,
    ),
}

TOTP_VALID_WINDOW = 1
TOTP_INTERVAL_SECONDS = 30
TOTP_DIGITS = 6
TOTP_ISSUER_NAME = "SecretSantaAdmin"

ADMIN_RATE_LIMIT_MAX_ATTEMPTS = 5
ADMIN_RATE_LIMIT_WINDOW_SECONDS = 300

# Security response headers
HEADER_CSP = "Content-Security-Policy"
HEADER_X_CONTENT_TYPE_OPTIONS = "X-Content-Type-Options"
HEADER_X_FRAME_OPTIONS = "X-Frame-Options"
HEADER_REFERRER_POLICY = "Referrer-Policy"
HEADER_CACHE_CONTROL = "Cache-Control"
HEADER_X_ACCEL_BUFFERING = "X-Accel-Buffering"
HEADER_ORGANIZER_SYNC = "X-Organizer-Sync"
ORGANIZER_SYNC_BACKGROUND_VALUE = "background"
SSE_CACHE_CONTROL_VALUE = "no-store, no-transform"
SSE_ACCEL_BUFFERING_VALUE = "no"

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

SECURITY_RESPONSE_HEADERS: dict[str, str] = {
    HEADER_CSP: CONTENT_SECURITY_POLICY,
    HEADER_X_CONTENT_TYPE_OPTIONS: "nosniff",
    HEADER_X_FRAME_OPTIONS: "DENY",
    HEADER_REFERRER_POLICY: "no-referrer",
    HEADER_CACHE_CONTROL: "no-store, no-cache, must-revalidate, max-age=0",
}
