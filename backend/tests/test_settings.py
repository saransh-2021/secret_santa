"""Unit tests for central domain constants and typed environment settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from backend.constants import (
    ADMIN_SESSION_MAX_AGE_SECONDS,
    AES_KEY_BYTES,
    AES_NONCE_BYTES,
    COL_ADDRESS,
    COL_EMAIL,
    COL_INTERESTS,
    COL_NAME,
    COL_PHONE,
    COL_PLEASE_AVOID,
    DEFAULT_DATABASE_NAME,
    DEFAULT_EVENT_BUDGET,
    DEFAULT_EVENT_CURRENCY,
    DEFAULT_EVENT_NAME,
    EXPECTED_INPUT_HEADERS,
    HTTP_CONNECT_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    KDF_SALT_BYTES,
    PBKDF2_ITERATIONS,
    ROUTE_RECOVER_PIN,
    UNIFORM_PAYLOAD_BYTES,
    AppEnv,
    DatabasePluginName,
    OutlookMode,
    ParticipantStatus,
)
from backend.settings import AppSettings


@pytest.mark.parametrize(
    ("day", "suffix"),
    [
        (1, "st"),
        (2, "nd"),
        (3, "rd"),
        (4, "th"),
        (11, "th"),
        (12, "th"),
        (13, "th"),
        (21, "st"),
        (22, "nd"),
        (23, "rd"),
        (31, "st"),
    ],
)
def test_event_dates_and_budget_are_derived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day: int, suffix: str
) -> None:
    """Event title, budget and date labels are built from the event settings."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVENT_NAME", "Team Gift Exchange")
    monkeypatch.setenv("EVENT_BUDGET", "750")
    monkeypatch.setenv("EVENT_CURRENCY", "inr")
    monkeypatch.setenv("DISPATCH_DATE", f"2027-12-{day:02d}")
    monkeypatch.setenv("REVEAL_DATE", "2028-01-03")
    settings = AppSettings()
    assert settings.event_title == "Team Gift Exchange 2028"
    assert settings.budget_label == "\u20b9750"
    assert settings.dispatch_date_label == f"Dec {day}{suffix}"
    assert settings.reveal_date_label == "Jan 3rd"
    assert settings.target_arrival() == "Jan 3rd"
    assert settings.target_arrival("2028-01-02") == "Jan 2nd"
    assert settings.target_arrival("Jan 2") == "Jan 2nd"


@pytest.mark.parametrize("dispatch", ["2027-02-29", "2027-03-02", "not a date"])
def test_invalid_event_dates_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dispatch: str
) -> None:
    """Impossible dates, or a dispatch date after the reveal date, fail validation."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISPATCH_DATE", dispatch)
    monkeypatch.setenv("REVEAL_DATE", "2027-03-01")
    with pytest.raises(ValidationError):
        AppSettings()


def test_public_portal_uses_host_only_when_not_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host URL is the portal address unless a portal base URL is set."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PORTAL_BASE_URL", raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://season.example.com")
    assert AppSettings().portal_base_url == "https://season.example.com"
    custom = AppSettings(portal_base_url="https://custom.example.com/team")
    assert custom.portal_base_url == "https://custom.example.com/team"
    assert custom.email_portal_url(ROUTE_RECOVER_PIN) == (
        "https://custom.example.com/team" + ROUTE_RECOVER_PIN
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("EVENT_BUDGET", "0"),
        ("EVENT_CURRENCY", "BADCODE"),
        ("EVENT_NAME", "   "),
        ("PIN_RECOVERY_MINUTES", "0"),
        ("PIN_RECOVERY_MINUTES", "241"),
        ("EMAIL_QUEUE_RETENTION_HOURS", "0"),
        ("EMAIL_QUEUE_RETENTION_HOURS", "721"),
        ("RECOVERY_EMAIL_COOLDOWN_SECONDS", "0"),
        ("RECOVERY_IP_MAX_REQUESTS", "-1"),
        ("DISPATCH_DATE", "20271215"),
    ],
)
def test_invalid_event_or_recovery_settings_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    """Bad event or recovery values stop the settings from loading."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError):
        AppSettings()


def test_email_queue_retention_and_pin_defaults_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queue retention defaults to seven days and PIN links to one hour."""
    monkeypatch.chdir(tmp_path)
    defaults = AppSettings()
    assert defaults.email_queue_retention_hours == 168
    assert defaults.email_queue_retention_seconds == 7 * 24 * 60 * 60
    assert defaults.pin_recovery_minutes == 60

    configured = AppSettings(email_queue_retention_hours=720, pin_recovery_minutes=240)
    assert configured.email_queue_retention_seconds == 30 * 24 * 60 * 60
    assert configured.pin_recovery_minutes == 240


def test_old_event_labels_still_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The older title, budget and date label variables are still honoured."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVENT_TITLE", "Winter Exchange")
    monkeypatch.setenv("BUDGET_LABEL", "Under 100")
    monkeypatch.setenv("DISPATCH_DATE_LABEL", "1st Dec")
    monkeypatch.setenv("REVEAL_DATE_LABEL", "6th Dec")
    settings = AppSettings()
    assert settings.event_title == "Winter Exchange"
    assert settings.budget_label == "Under 100"
    assert settings.dispatch_date_label == "1st Dec"
    assert settings.target_arrival() == "6th Dec"


@pytest.mark.parametrize("explicit", [None, "", "  "])
def test_invalid_explicit_runtime_values_do_not_fall_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: str | None
) -> None:
    """Invalid explicit runtime values win over valid process and dotenv sources."""
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("EVENT_NAME=file-event\n", encoding="utf-8")
    monkeypatch.setenv("EVENT_NAME", "process-event")

    with pytest.raises(ValidationError):
        AppSettings(event_name=explicit, _env_file=env_file)


def test_non_empty_explicit_runtime_value_wins_every_other_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid explicit runtime value wins over process and dotenv configuration."""
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("EVENT_NAME=file-event\n", encoding="utf-8")
    monkeypatch.setenv("EVENT_NAME", "process-event")

    settings = AppSettings(event_name="explicit-event", _env_file=env_file)

    assert settings.event_name == "explicit-event"


@pytest.mark.parametrize("process_value", ["process-event", "  "])
def test_non_blank_process_runtime_value_wins_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_value: str
) -> None:
    """A non-empty process value, including whitespace, wins before dotenv validation."""
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("EVENT_NAME=file-event\n", encoding="utf-8")
    monkeypatch.setenv("EVENT_NAME", process_value)

    if process_value.strip():
        assert AppSettings(_env_file=env_file).event_name == process_value
    else:
        with pytest.raises(ValidationError):
            AppSettings(_env_file=env_file)


def test_blank_process_runtime_value_falls_through_to_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty process runtime value is skipped in favor of a non-empty dotenv value."""
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("EVENT_NAME=file-event\n", encoding="utf-8")
    monkeypatch.setenv("EVENT_NAME", "")

    assert AppSettings(_env_file=env_file).event_name == "file-event"


def test_truthy_dotenv_runtime_value_wins_and_blank_dotenv_uses_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Truthy dotenv values replace defaults while empty dotenv values are ignored."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EVENT_NAME", raising=False)
    truthy = tmp_path / "truthy.env"
    truthy.write_text("EVENT_NAME=file-event\n", encoding="utf-8")
    blank = tmp_path / "blank.env"
    blank.write_text("EVENT_NAME=\n", encoding="utf-8")

    assert AppSettings(_env_file=truthy).event_name == "file-event"
    assert AppSettings(_env_file=blank).event_name == DEFAULT_EVENT_NAME


def test_multiple_dotenv_files_apply_in_order_and_later_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The later dotenv file replaces an earlier runtime value in the file sequence."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EVENT_NAME", raising=False)
    first = tmp_path / "first.env"
    first.write_text("EVENT_NAME=first-event\n", encoding="utf-8")
    second = tmp_path / "second.env"
    second.write_text("EVENT_NAME=second-event\n", encoding="utf-8")

    settings = AppSettings(_env_file=(first, second))

    assert settings.event_name == "second-event"


@pytest.mark.parametrize(
    "name",
    [
        "event_title",
        "budget_label",
        "dispatch_date_label",
        "arrival_date_label",
        "reveal_date_label",
    ],
)
@pytest.mark.parametrize("explicit", [None, "", "  ", "explicit-label"])
def test_explicit_legacy_labels_are_stringified_before_falling_through(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    explicit: object,
) -> None:
    """Every explicit legacy label is string-coerced and beats lower-precedence values."""
    monkeypatch.chdir(tmp_path)
    key = name.upper()
    env_file = tmp_path / ".env"
    env_file.write_text(f"{key}=file-label\n", encoding="utf-8")
    monkeypatch.setenv(key, "process-label")

    settings = AppSettings(_env_file=env_file, **{name: explicit})

    assert getattr(settings, f"_{name}_override") == str(explicit)


@pytest.mark.parametrize(
    "name",
    [
        "event_title",
        "budget_label",
        "dispatch_date_label",
        "arrival_date_label",
        "reveal_date_label",
    ],
)
def test_omitted_legacy_labels_keep_empty_string_contract(name: str) -> None:
    """All omitted legacy labels default to the empty-string internal override."""
    settings = AppSettings(_env_file=None)

    assert getattr(settings, f"_{name}_override") == ""


def test_omitted_arrival_label_falls_back_to_reveal_label_override() -> None:
    """An omitted arrival label inherits the explicit legacy reveal-label override."""
    settings = AppSettings(reveal_date_label=20261222, _env_file=None)

    assert settings._arrival_date_label_override == "20261222"
    assert settings._reveal_date_label_override == "20261222"


def test_constants_single_source_of_truth() -> None:
    """Verify exact spreadsheet headers, statuses, event defaults, and crypto invariants."""
    assert EXPECTED_INPUT_HEADERS == (
        COL_NAME,
        COL_INTERESTS,
        COL_ADDRESS,
        COL_PHONE,
        COL_EMAIL,
        COL_PLEASE_AVOID,
    )
    assert EXPECTED_INPUT_HEADERS == (
        "Name",
        "Interests",
        "Address",
        "Phone Number",
        "Email-id",
        "Please Avoid (Optional)",
    )
    assert [s.value for s in ParticipantStatus] == ["PENDING", "REVEALED", "FALLBACK_SENT"]
    assert [e.value for e in AppEnv] == ["test", "live"]
    assert DEFAULT_EVENT_BUDGET == 500
    assert DEFAULT_EVENT_CURRENCY == "INR"
    assert PBKDF2_ITERATIONS == 210_000
    assert AES_KEY_BYTES == 32
    assert AES_NONCE_BYTES == 12
    assert KDF_SALT_BYTES == 16
    assert UNIFORM_PAYLOAD_BYTES == 512
    assert HTTP_CONNECT_TIMEOUT == 5.0
    assert HTTP_READ_TIMEOUT == 10.0
    assert HTTP_WRITE_TIMEOUT == 10.0
    assert ADMIN_SESSION_MAX_AGE_SECONDS == 3600
    assert [m.value for m in OutlookMode] == ["none", "drafts", "send"]
    assert [p.value for p in DatabasePluginName] == ["postgres", "mongodb"]
    assert DEFAULT_DATABASE_NAME == "secret_santa"


def test_default_settings_use_safe_test_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify default environment is TEST with Outlook automation set to none by default."""
    monkeypatch.chdir(tmp_path)
    settings = AppSettings()
    assert settings.app_env == AppEnv.TEST
    assert settings.is_test is True
    assert settings.is_live is False
    assert settings.database_plugin is None
    assert settings.database_url.get_secret_value() == ""
    for removed in ("storage_backend", "github_token", "mongodb_uri", "mongodb_database"):
        assert removed not in AppSettings.model_fields
    assert settings.google_script_webhook_url == ""
    assert settings.google_script_secret.get_secret_value() == ""
    assert settings.outlook_mode == OutlookMode.NONE
    assert settings.smtp_host == ""
    assert settings.smtp_port == 587
    assert settings.smtp_sender_email == ""
    assert settings.smtp_app_password.get_secret_value() == ""
    assert settings.admin_secret_path == "/reveal_yourself/admin/superuser"


def test_blank_env_strings_for_optional_seed_parse_as_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blank DETERMINISTIC_SEED= in .env parses cleanly as None."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DETERMINISTIC_SEED", "")
    settings = AppSettings()
    assert settings.deterministic_seed is None


def test_admin_secret_path_rejects_reserved_or_weak_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject obvious or colliding admin paths such as /admin, /login, /, or /reveal."""
    monkeypatch.chdir(tmp_path)
    for bad_path in ("/", "/admin", "/login", "/reveal", "/health", "no_leading_slash"):
        with pytest.raises(ValidationError):
            AppSettings(admin_secret_path=bad_path)


def test_admin_secret_path_normalizes_trailing_slash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trailing slashes on valid secret paths are stripped cleanly."""
    monkeypatch.chdir(tmp_path)
    settings = AppSettings(admin_secret_path="/custom_hidden/portal/entry/")
    assert settings.admin_secret_path == "/custom_hidden/portal/entry"


def test_live_mode_fails_closed_when_required_secrets_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LIVE mode rejects missing tokens, keys, MFA secrets, seeds, or local file DB."""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        AppSettings(app_env=AppEnv.LIVE)

    live_settings = AppSettings(
        app_env=AppEnv.LIVE,
        database_plugin=DatabasePluginName.POSTGRES,
        database_url=SecretStr("postgresql://user:pass@db.example.com/santa"),
        admin_pin=SecretStr("StrongAdminPin#99"),
        admin_mfa_secret=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        admin_session_secret=SecretStr("s" * 40),
        master_encryption_key=SecretStr("m" * 40),
    )
    assert live_settings.is_live is True
    assert live_settings.admin_secret_path == "/reveal_yourself/admin/superuser"
    assert live_settings.app_url == ""

    # Deterministic seed forbidden in LIVE
    with pytest.raises(ValidationError):
        AppSettings(
            app_env=AppEnv.LIVE,
            database_plugin=DatabasePluginName.POSTGRES,
            database_url=SecretStr("postgresql://user:pass@db.example.com/santa"),
            admin_secret_path="/vault_portal/admin/superuser",
            admin_pin=SecretStr("StrongAdminPin#99"),
            admin_mfa_secret=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
            admin_session_secret=SecretStr("s" * 40),
            master_encryption_key=SecretStr("m" * 40),
            deterministic_seed=42,
        )


def test_smtp_settings_support_test_loopback_and_reject_unsafe_live_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TEST permits a local TLS relay, while LIVE restricts host and port policy."""
    monkeypatch.chdir(tmp_path)
    local = AppSettings(
        smtp_host="127.0.0.1",
        smtp_port=25_246,
        smtp_sender_email="sender@example.com",
        smtp_app_password=SecretStr(" app-password "),
    )
    assert local.smtp_host == "127.0.0.1"
    assert local.smtp_port == 25_246
    assert local.smtp_app_password.get_secret_value() == "app-password"

    common_live = {
        "app_env": AppEnv.LIVE,
        "database_plugin": DatabasePluginName.POSTGRES,
        "database_url": SecretStr("postgresql://user:pass@db.example.com/santa"),
        "admin_pin": SecretStr("StrongAdminPin#99"),
        "admin_mfa_secret": SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        "admin_session_secret": SecretStr("s" * 40),
        "master_encryption_key": SecretStr("m" * 40),
    }
    with pytest.raises(ValidationError, match="SMTP_PORT"):
        AppSettings(smtp_port=25, **common_live)
    with pytest.raises(ValidationError, match="SMTP_HOST"):
        AppSettings(smtp_host="127.0.0.1", **common_live)
    with pytest.raises(ValidationError, match="SMTP_HOST"):
        AppSettings(smtp_host="smtp://smtp.example.com", **common_live)
    with pytest.raises(ValidationError, match="Email-id"):
        AppSettings(
            smtp_sender_email="sender@example.com\r\nBcc: attack@example.com", **common_live
        )


def test_secrets_never_leak_in_repr_or_str(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure repr() and str() mask all sensitive secrets and tokens."""
    monkeypatch.chdir(tmp_path)
    raw_token = "postgresql://santa:db_password_super_secret@db.example.com/santa"
    raw_master = "master_key_super_secret_value_0123456789"
    raw_pin = "AdminPinSecret888"
    raw_mfa = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    raw_session = "session_signing_secret_value_0123456789"

    settings = AppSettings(
        database_url=SecretStr(raw_token),
        master_encryption_key=SecretStr(raw_master),
        admin_pin=SecretStr(raw_pin),
        admin_mfa_secret=SecretStr(raw_mfa),
        admin_session_secret=SecretStr(raw_session),
    )

    rendered = f"{settings!r} {settings!s}"
    for secret in (raw_token, raw_master, raw_pin, raw_mfa, raw_session):
        assert secret not in rendered


def test_live_mode_requires_database_plugin_and_validates_webhook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LIVE mode needs DATABASE_PLUGIN and DATABASE_URL, and validates the optional webhook."""
    monkeypatch.chdir(tmp_path)
    common_live = {
        "app_env": AppEnv.LIVE,
        "admin_pin": SecretStr("StrongAdminPin#99"),
        "admin_mfa_secret": SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        "admin_session_secret": SecretStr("s" * 40),
        "master_encryption_key": SecretStr("m" * 40),
    }
    postgres_url = SecretStr("postgresql://user:pass@ep-xyz.neon.tech/neondb")

    with pytest.raises(ValidationError, match="DATABASE_PLUGIN"):
        AppSettings(database_url=postgres_url, **common_live)
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        AppSettings(database_plugin=DatabasePluginName.POSTGRES, **common_live)

    for plugin, url in (
        (DatabasePluginName.POSTGRES, postgres_url),
        (DatabasePluginName.MONGODB, SecretStr("mongodb+srv://user:pass@cluster0.mongodb.net/")),
    ):
        live = AppSettings(database_plugin=plugin, database_url=url, **common_live)
        assert live.database_plugin == plugin

    # Webhook URL in LIVE must use https:// and have a non-empty GOOGLE_SCRIPT_SECRET
    with pytest.raises(ValidationError, match="https://"):
        AppSettings(
            database_plugin=DatabasePluginName.POSTGRES,
            database_url=postgres_url,
            google_script_webhook_url="http://insecure.example.com/webhook",
            google_script_secret=SecretStr("w" * 32),
            **common_live,
        )

    with pytest.raises(ValidationError, match="GOOGLE_SCRIPT_SECRET"):
        AppSettings(
            database_plugin=DatabasePluginName.POSTGRES,
            database_url=postgres_url,
            google_script_webhook_url="https://script.google.com/macros/s/abc/exec",
            google_script_secret=SecretStr("short"),
            **common_live,
        )


def test_admin_username_defaults_to_superadmin() -> None:
    """The bootstrap organizer username remains the documented default."""
    assert AppSettings(_env_file=None).admin_username == "superadmin"


def test_admin_username_normalizes_whitespace_and_case() -> None:
    """Explicit organizer usernames are normalized before validation and storage."""
    settings = AppSettings(admin_username="  Owner.Admin_1 ", _env_file=None)

    assert settings.admin_username == "owner.admin_1"


@pytest.mark.parametrize("admin_username", ["a", "bad space"])
def test_invalid_admin_usernames_raise_validation_error(admin_username: str) -> None:
    """Short, spaced, or structurally invalid usernames fail settings validation."""
    with pytest.raises(ValidationError):
        AppSettings(admin_username=admin_username, _env_file=None)
