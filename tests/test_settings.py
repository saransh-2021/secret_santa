"""Unit tests for central domain constants and typed environment settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from app.constants import (
    ADMIN_SESSION_MAX_AGE_SECONDS,
    AES_KEY_BYTES,
    AES_NONCE_BYTES,
    COL_ADDRESS,
    COL_EMAIL,
    COL_INTERESTS,
    COL_NAME,
    COL_PHONE,
    COL_PLEASE_AVOID,
    DEFAULT_BUDGET_LABEL,
    DEFAULT_DISPATCH_DATE,
    DEFAULT_REVEAL_DATE,
    EXPECTED_INPUT_HEADERS,
    GIST_BATCH_FLUSH_INTERVAL_SECONDS,
    HTTP_CONNECT_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    KDF_SALT_BYTES,
    PBKDF2_ITERATIONS,
    UNIFORM_PAYLOAD_BYTES,
    AppEnv,
    OutlookMode,
    ParticipantStatus,
)
from app.settings import AppSettings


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
    assert DEFAULT_BUDGET_LABEL == "Rs 500/-"
    assert DEFAULT_DISPATCH_DATE == "Dec 15th"
    assert DEFAULT_REVEAL_DATE == "Dec 22nd"
    assert PBKDF2_ITERATIONS == 210_000
    assert AES_KEY_BYTES == 32
    assert AES_NONCE_BYTES == 12
    assert KDF_SALT_BYTES == 16
    assert UNIFORM_PAYLOAD_BYTES == 512
    assert HTTP_CONNECT_TIMEOUT == 5.0
    assert HTTP_READ_TIMEOUT == 10.0
    assert HTTP_WRITE_TIMEOUT == 10.0
    assert ADMIN_SESSION_MAX_AGE_SECONDS == 3600
    assert GIST_BATCH_FLUSH_INTERVAL_SECONDS == 180.0
    assert [m.value for m in OutlookMode] == ["none", "drafts", "send"]


def test_default_settings_use_safe_test_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify default environment is TEST with SMTP sending disabled by default."""
    monkeypatch.chdir(tmp_path)
    settings = AppSettings(
        github_gist_id_test="gist_test_123",
    )
    assert settings.app_env == AppEnv.TEST
    assert settings.is_test is True
    assert settings.is_live is False
    assert settings.active_gist_id == "gist_test_123"
    assert settings.smtp_send_enabled is False
    assert settings.outlook_mode == OutlookMode.NONE
    assert settings.gist_flush_interval_seconds == 180.0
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
        admin_secret_path="/vault_portal/admin/superuser",
        admin_pin=SecretStr("StrongAdminPin#99"),
        admin_mfa_secret=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        admin_session_secret=SecretStr("s" * 40),
        master_encryption_key=SecretStr("m" * 40),
    )
    assert live_settings.is_live is True
    assert live_settings.active_gist_id == "live_gist_id_987654321"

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
    raw_smtp_pw = "smtp_secret_password_999"

    settings = AppSettings(
        github_token=SecretStr(raw_token),
        master_encryption_key=SecretStr(raw_master),
        admin_pin=SecretStr(raw_pin),
        admin_mfa_secret=SecretStr(raw_mfa),
        admin_session_secret=SecretStr(raw_session),
        smtp_password=SecretStr(raw_smtp_pw),
    )

    rendered = f"{settings!r} {settings!s}"
    for secret in (raw_token, raw_master, raw_pin, raw_mfa, raw_session, raw_smtp_pw):
        assert secret not in rendered
