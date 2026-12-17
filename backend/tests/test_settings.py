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
    DEFAULT_EVENT_BUDGET,
    DEFAULT_EVENT_CURRENCY,
    DEFAULT_MONGODB_DATABASE,
    EXPECTED_INPUT_HEADERS,
    HTTP_CONNECT_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    KDF_SALT_BYTES,
    PBKDF2_ITERATIONS,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    UNIFORM_PAYLOAD_BYTES,
    AppEnv,
    DatabasePluginName,
    OutlookMode,
    ParticipantStatus,
    StorageBackend,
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
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISPATCH_DATE", dispatch)
    monkeypatch.setenv("REVEAL_DATE", "2027-03-01")
    with pytest.raises(ValidationError):
        AppSettings()


def test_public_portal_uses_host_only_when_not_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PORTAL_BASE_URL", raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://season.example.com")
    assert AppSettings().portal_base_url == "https://season.example.com"
    custom = AppSettings(portal_base_url="https://custom.example.com/team")
    assert custom.portal_base_url == "https://custom.example.com/team"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("EVENT_BUDGET", "0"),
        ("EVENT_CURRENCY", "BADCODE"),
        ("EVENT_NAME", "   "),
        ("PIN_RECOVERY_MINUTES", "0"),
        ("RECOVERY_EMAIL_COOLDOWN_SECONDS", "0"),
        ("RECOVERY_IP_MAX_REQUESTS", "-1"),
        ("DISPATCH_DATE", "20271215"),
    ],
)
def test_invalid_event_or_recovery_settings_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError):
        AppSettings()


def test_old_event_labels_still_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    assert STORAGE_BATCH_FLUSH_INTERVAL_SECONDS == 180.0
    assert [m.value for m in OutlookMode] == ["none", "drafts", "send"]
    assert [b.value for b in StorageBackend] == ["gist", "sql", "mongodb"]
    assert [p.value for p in DatabasePluginName] == ["postgres", "mongodb"]
    assert DEFAULT_MONGODB_DATABASE == "secret_santa"


def test_default_settings_use_safe_test_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify default environment is TEST with Outlook automation set to none by default."""
    monkeypatch.chdir(tmp_path)
    settings = AppSettings(
        github_gist_id_test="gist_test_123",
    )
    assert settings.app_env == AppEnv.TEST
    assert settings.is_test is True
    assert settings.is_live is False
    assert settings.active_gist_id == "gist_test_123"
    assert settings.storage_backend == StorageBackend.GIST
    assert settings.database_plugin is None
    assert settings.database_url.get_secret_value() == ""
    assert settings.mongodb_uri.get_secret_value() == ""
    assert settings.mongodb_database == DEFAULT_MONGODB_DATABASE
    assert settings.redis_url.get_secret_value() == ""
    assert settings.google_script_webhook_url == ""
    assert settings.google_script_secret.get_secret_value() == ""
    assert settings.outlook_mode == OutlookMode.NONE
    assert settings.reveal_day_pairings_enabled is False
    assert settings.storage_flush_interval_seconds == 180.0
    assert settings.admin_secret_path == "/reveal_yourself/admin/superuser"


def test_blank_env_strings_for_optional_seed_parse_as_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blank DETERMINISTIC_SEED= in .env parses cleanly as None."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DETERMINISTIC_SEED", "")
    monkeypatch.setenv("GITHUB_GIST_ID_TEST", "test_gist_abc")
    settings = AppSettings()
    assert settings.deterministic_seed is None
    assert settings.active_gist_id == "test_gist_abc"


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
        github_token=SecretStr("ghp_valid_token_placeholder_value_123456"),
        github_gist_id_live="live_gist_id_987654321",
        admin_pin=SecretStr("StrongAdminPin#99"),
        admin_mfa_secret=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        admin_session_secret=SecretStr("s" * 40),
        master_encryption_key=SecretStr("m" * 40),
    )
    assert live_settings.is_live is True
    assert live_settings.active_gist_id == "live_gist_id_987654321"
    assert live_settings.admin_secret_path == "/reveal_yourself/admin/superuser"
    assert live_settings.app_url == ""

    # Deterministic seed forbidden in LIVE
    with pytest.raises(ValidationError):
        AppSettings(
            app_env=AppEnv.LIVE,
            github_token=SecretStr("ghp_valid_token_placeholder_value_123456"),
            github_gist_id_live="live_gist_id_987654321",
            admin_secret_path="/vault_portal/admin/superuser",
            admin_pin=SecretStr("StrongAdminPin#99"),
            admin_mfa_secret=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
            admin_session_secret=SecretStr("s" * 40),
            master_encryption_key=SecretStr("m" * 40),
            deterministic_seed=42,
        )


def test_secrets_never_leak_in_repr_or_str(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure repr() and str() mask all sensitive secrets and tokens."""
    monkeypatch.chdir(tmp_path)
    raw_token = "ghp_super_secret_token_xyz"
    raw_master = "master_key_super_secret_value_0123456789"
    raw_pin = "AdminPinSecret888"
    raw_mfa = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    raw_session = "session_signing_secret_value_0123456789"

    settings = AppSettings(
        github_token=SecretStr(raw_token),
        master_encryption_key=SecretStr(raw_master),
        admin_pin=SecretStr(raw_pin),
        admin_mfa_secret=SecretStr(raw_mfa),
        admin_session_secret=SecretStr(raw_session),
    )

    rendered = f"{settings!r} {settings!s}"
    for secret in (raw_token, raw_master, raw_pin, raw_mfa, raw_session):
        assert secret not in rendered


def test_live_mode_storage_backends_and_webhook_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify LIVE mode validates SQL, MongoDB, and optional Google Apps Script webhook settings."""
    monkeypatch.chdir(tmp_path)
    common_live = {
        "app_env": AppEnv.LIVE,
        "admin_pin": SecretStr("StrongAdminPin#99"),
        "admin_mfa_secret": SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        "admin_session_secret": SecretStr("s" * 40),
        "master_encryption_key": SecretStr("m" * 40),
    }

    # SQL backend in LIVE requires DATABASE_URL (and does NOT require GITHUB_TOKEN)
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        AppSettings(storage_backend=StorageBackend.SQL, **common_live)  # type: ignore[arg-type]

    sql_live = AppSettings(
        storage_backend=StorageBackend.SQL,
        database_url=SecretStr("postgresql+asyncpg://user:pass@ep-xyz.neon.tech/neondb"),
        **common_live,  # type: ignore[arg-type]
    )
    assert sql_live.storage_backend == StorageBackend.SQL

    # MongoDB backend in LIVE requires MONGODB_URI
    with pytest.raises(ValidationError, match="MONGODB_URI"):
        AppSettings(storage_backend=StorageBackend.MONGODB, **common_live)  # type: ignore[arg-type]

    mongo_live = AppSettings(
        storage_backend=StorageBackend.MONGODB,
        mongodb_uri=SecretStr("mongodb+srv://user:pass@cluster0.mongodb.net/"),
        mongodb_database="secret_santa_prod",
        **common_live,  # type: ignore[arg-type]
    )
    assert mongo_live.storage_backend == StorageBackend.MONGODB
    assert mongo_live.mongodb_database == "secret_santa_prod"

    # Webhook URL in LIVE must use https:// and have a non-empty GOOGLE_SCRIPT_SECRET
    with pytest.raises(ValidationError, match="https://"):
        AppSettings(
            storage_backend=StorageBackend.SQL,
            database_url=SecretStr("postgresql+asyncpg://user:pass@ep-xyz.neon.tech/neondb"),
            google_script_webhook_url="http://insecure.example.com/webhook",
            google_script_secret=SecretStr("w" * 32),
            **common_live,  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError, match="GOOGLE_SCRIPT_SECRET"):
        AppSettings(
            storage_backend=StorageBackend.SQL,
            database_url=SecretStr("postgresql+asyncpg://user:pass@ep-xyz.neon.tech/neondb"),
            google_script_webhook_url="https://script.google.com/macros/s/abc/exec",
            google_script_secret=SecretStr("short"),
            **common_live,  # type: ignore[arg-type]
        )
