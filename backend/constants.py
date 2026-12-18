"""Single source of truth for all domain constants across the Secret Santa platform."""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum
from pathlib import Path


class AppEnv(StrEnum):
    """Runtime environment mode."""

    TEST = "test"
    LIVE = "live"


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


class RecoveryKind(StrEnum):
    """Participant requests supported by both delivery methods."""

    PIN = "pin"
    DISPATCH = "dispatch"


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

    REVEAL_DAY_PAIRINGS_ENABLED = "reveal_day_pairings_enabled"
    PAIRING_SWAPS_ENABLED = "pairing_swaps_enabled"
    EMAIL_WORKER_POLL_SECONDS = "email_worker_poll_seconds"
    EVENT_NAME = "event_name"
    EVENT_BUDGET = "event_budget"
    EVENT_CURRENCY = "event_currency"
    DISPATCH_DATE = "dispatch_date"
    REVEAL_DATE = "reveal_date"
    DISPATCH_EMAIL_MAX_AGE_SECONDS = "dispatch_email_max_age_seconds"
    PIN_RECOVERY_MINUTES = "pin_recovery_minutes"
    RECOVERY_EMAIL_COOLDOWN_SECONDS = "recovery_email_cooldown_seconds"
    RECOVERY_IP_MAX_REQUESTS = "recovery_ip_max_requests"


DATABASE_PLUGIN_CHOICES = ", ".join(plugin.value for plugin in DatabasePluginName)


class EmailCampaignKind(StrEnum):
    """Supported organizer email campaign types."""

    INVITES = "invites"
    REMINDERS = "reminders"
    DISPATCH_REQUEST = "dispatch_request"
    DISPATCH_REMINDERS = "dispatch_reminders"
    UNREVEALED_FALLBACK = "unrevealed_fallback"


class OrganizerCommand(StrEnum):
    """Non-dispatch organizer commands used by the parser and entry point."""

    INIT_DRAW = "init-draw"
    SEND_REMINDERS = "send-reminders"
    SEND_UNREVEALED = "send-unrevealed"
    SETUP_MFA = "setup-mfa"
    GENERATE_TEMPLATE = "generate-template"
    PROCESS_EMAIL_REQUESTS = "process-email-requests"
    RETRY_CAMPAIGN = "retry-campaign"
    PAIRINGS = "pairings"
    WATCH_EMAIL_REQUESTS = "watch-email-requests"
    CHECK_ENV = "check-env"
    SETTINGS = "settings"


DRAFTS_DIR = Path("drafts")
INVITE_DIR = DRAFTS_DIR / EmailCampaignKind.INVITES.value
REMINDER_DIR = DRAFTS_DIR / EmailCampaignKind.REMINDERS.value
UNREVEALED_DIR = DRAFTS_DIR / "unrevealed"
PARTICIPANT_TEMPLATE_PATH = DRAFTS_DIR / "sample_participants.xlsx"
DRAFT_STEMS = {
    EmailCampaignKind.INVITES: "invite",
    EmailCampaignKind.REMINDERS: "reminder",
    EmailCampaignKind.UNREVEALED_FALLBACK: "direct_reveal",
    EmailCampaignKind.DISPATCH_REQUEST: EmailCampaignKind.DISPATCH_REQUEST.value,
    EmailCampaignKind.DISPATCH_REMINDERS: "dispatch_reminder",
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


class DispatchAnswer(StrEnum):
    """Participant gift-dispatch confirmation choice submitted via POST /dispatch-status."""

    YES = "yes"
    NO = "no"


class ParticipantText(StrEnum):
    """Shared participant actions and headings for web, plain text and HTML mail."""

    DISPATCHED = "Dispatched!"
    NOT_YET = "Not Yet"
    CHECK_IN = "Gift Dispatch Check-in"
    DISPATCH_REMINDER = "Urgent Gift Dispatch Reminder"
    REMINDER = "Secret Santa Reminder"
    PORTAL = "Open Secret Santa Portal"
    FORGOT_PIN = "Forgot PIN?"
    RESEND_DISPATCH = "Resend Dispatch Email"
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


class BufferTxOp(StrEnum):
    """Kinds of change recorded in the Redis staged-change queue."""

    REVEAL = "reveal"
    DISPATCH_STATUS = "dispatch_status"
    FALLBACK_SENT = "fallback_sent"
    RESET_STATUS = "reset_status"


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
PAIRINGS_SHEET_NAME = "Pairings"

# Spreadsheet formula injection dangerous leading characters
FORMULA_DANGEROUS_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")

# Event & festive branding defaults
DEFAULT_EVENT_NAME = "Secret Santa"
DEFAULT_EVENT_BUDGET = 500
DEFAULT_EVENT_CURRENCY = "INR"
DEFAULT_DISPATCH_MONTH_DAY = (12, 15)
DEFAULT_REVEAL_MONTH_DAY = (12, 22)
TEST_PORTAL_BASE_URL = "http://127.0.0.1:8000"

BRAND_CRIMSON = "#a31d24"
BRAND_CREAM = "#faf3e3"
BRAND_FOREST = "#185c37"
DISPATCH_BUTTON_TEXT = "#292929"
DISPATCH_YES_BACKGROUND = "#e2efe7"
DISPATCH_NO_BACKGROUND = "#f5e6e8"

# Cryptographic parameters (PBKDF2-HMAC-SHA256 + AES-256-GCM)
BASE62_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
BASE62_PIN_LENGTH = 8
MIN_BASE62_PIN_LENGTH = 6
PBKDF2_ITERATIONS = 210_000
AES_KEY_BYTES = 32
AES_NONCE_BYTES = 12
KDF_SALT_BYTES = 16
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

# Encrypted envelope settings
MANIFEST_ENVELOPE_VERSION = 1
MANIFEST_ENVELOPE_AAD = b"secret-santa-manifest-envelope-v1"
REGISTRATIONS_ENVELOPE_AAD = b"secret-santa-registrations-envelope-v1"
PIN_VAULT_AAD_SUFFIX = ":pin"

# Database plugin storage names and Redis stage-buffer keys
DEFAULT_DATABASE_NAME = "secret_santa"
ENVIRONMENTS_TABLE = "environments"
DRAWS_TABLE = "draws"
PARTICIPANTS_TABLE = "participants"
RELATIONAL_REGISTRATIONS_TABLE = "registrations"
EMAILS_TABLE = "emails"
MANIFESTS_TABLE = "secret_santa_manifests"
REGISTRATIONS_TABLE = "participant_registrations"
ENVIRONMENT_KEY_LENGTH = 16
DRAW_ID_MAX_LENGTH = 64
TIMESTAMP_MAX_LENGTH = 64
REDIS_KEY_PREFIX = "secret_santa"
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

STORAGE_MAX_RETRIES = 3
STORAGE_RETRY_BASE_DELAY_SECONDS = 0.15
STORAGE_BATCH_FLUSH_INTERVAL_SECONDS = 30.0
SELF_PING_INTERVAL_SECONDS = 600.0
RENDER_PLATFORM_ENV = "RENDER"
RENDER_EXTERNAL_URL_ENV = "RENDER_EXTERNAL_URL"

# HTTP routes & admin sub-routes
API_PREFIX = "/api"
ROUTE_INDEX = "/"
ROUTE_REGISTER = "/register"
ROUTE_REVEAL = "/reveal"
ROUTE_DISPATCH_STATUS = "/dispatch-status"
ROUTE_DISPATCH_EMAIL = "/dispatch-confirm"
ROUTE_FORGOT_PIN = "/forgot-pin"
ROUTE_RESEND_DISPATCH = "/resend-dispatch"
ROUTE_RECOVER_PIN = "/recover-pin"
ROUTE_EMAIL_CONSUMER_CLAIM = "/email-consumer/claim"
ROUTE_EMAIL_CONSUMER_FINISH = "/email-consumer/finish"
ROUTE_HEALTH = "/health"
ROUTE_PING = "/ping"
PING_RESPONSE_TEXT = "pong"
DEFAULT_ADMIN_SECRET_PATH = "/reveal_yourself/admin/superuser"  # noqa: S105
ADMIN_SUBROUTE_LOGOUT = "/logout"
ADMIN_SUBROUTE_SETUP_PAGE = "/setup"
ADMIN_SUBROUTE_ACTIONS_PAGE = "/actions"
ADMIN_SUBROUTE_PAIRINGS_PAGE = "/pairings"
ADMIN_SUBROUTE_PAIRING_EDITOR = "/pairing-editor"
ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED = "/download-unrevealed.xlsx"
ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED = "/download-undispatched.xlsx"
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
        ROUTE_FORGOT_PIN,
        ROUTE_RESEND_DISPATCH,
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
MAX_PENDING_ADMIN_FORMS = 64
ADMIN_SESSION_SIGNER_SALT = "secret-santa-admin-session-v1"
ADMIN_CLAIM_PREFIX = "admin"
DISPATCH_SIGNER_SALT = "secret-santa-dispatch-signer-v1"
DISPATCH_CLAIM_MAX_AGE_SECONDS = 3600
DISPATCH_CLAIM_PREFIX = "dispatch"
DISPATCH_EMAIL_SIGNER_SALT = "secret-santa-dispatch-email-v1"
SECONDS_PER_DAY = int(timedelta(days=1).total_seconds())
DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS = 7 * SECONDS_PER_DAY
DEFAULT_RECOVERY_EMAIL_COOLDOWN_SECONDS = 300
RECOVERY_QUEUE_TABLE = "participant_email_requests"
RECOVERY_WORKER_TABLE = "participant_email_worker"
DEFAULT_EMAIL_QUEUE_RETENTION_HOURS = 7 * 24
MIN_EMAIL_QUEUE_RETENTION_HOURS = 1
MAX_EMAIL_QUEUE_RETENTION_HOURS = 30 * 24
RECOVERY_QUEUE_TTL_SECONDS = int(
    timedelta(hours=DEFAULT_EMAIL_QUEUE_RETENTION_HOURS).total_seconds()
)
RECOVERY_CLAIM_SECONDS = 300
RECOVERY_POLL_SECONDS = 60
MIN_EMAIL_WORKER_POLL_SECONDS = 5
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
