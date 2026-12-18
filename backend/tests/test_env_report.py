"""The settings report shows safe values and hides secrets, URLs and paths."""

import re
from pathlib import Path

import pytest

from backend.constants import ROUTE_RECEIPT_EMAIL, EnvironmentSettingName
from backend.env_report import LIVE_IGNORES_OVERRIDE, SETTING_SECTIONS, Need
from backend.models.domain import EnvironmentSettings
from backend.settings import AppSettings
from backend.tests import PROJECT_ROOT
from backend.tests.fakes import InMemoryDatabasePlugin
from cli import main

SECTION_RULE = "# " + "=" * 78

SECRET_DATABASE_URL = "postgresql://johndoe:hidden-password@db.example.com:5432/santa"
SECRET_VALUES = {
    "DATABASE_URL": SECRET_DATABASE_URL,
    "MASTER_ENCRYPTION_KEY": "k" * 48,
    "ADMIN_SECRET_PATH": "/hidden-organizer",
    "PORTAL_BASE_URL": "https://santa.example.com",
    "SMTP_HOST": "smtp.hidden.example",
    "SMTP_SENDER_EMAIL": "sender-hidden@example.com",
    "SMTP_APP_PASSWORD": "smtp-app-password-hidden",
}


@pytest.fixture
def env_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run from an empty folder with no setting taken from the machine environment."""
    for name in AppSettings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


SETTINGS_BY_KEY = {
    setting.name.upper(): setting for group in SETTING_SECTIONS.values() for setting in group
}
OPTIONAL_SECTION_KEYS = {
    setting.name.upper()
    for group in SETTING_SECTIONS.values()
    if all(setting.need == Need.OPTIONAL for setting in group)
    for setting in group
}


def _lines(output: str) -> dict[str, str]:
    """Map each setting name in the report table to its value, checking the other columns."""
    report = {}
    for line in output.splitlines():
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if setting := SETTINGS_BY_KEY.get(cells[0]):
            need = [] if cells[0] in OPTIONAL_SECTION_KEYS else [setting.need]
            assert cells[2:] == [*need, setting.used_by], line
            report[cells[0]] = cells[1]
    assert set(report) == set(SETTINGS_BY_KEY)
    return report


def test_receipt_settings_defaults_and_bounds_are_reported() -> None:
    """Receipt workflow limits are optional, safe, and fail closed at validation."""
    settings = AppSettings()
    section = SETTING_SECTIONS["Email links and recovery limits"]
    names = [setting.name for setting in section]

    assert settings.receipt_email_max_age_seconds == 604800
    assert settings.receipt_min_dispatched_percent == 30
    assert names == [
        "dispatch_email_max_age_seconds",
        "pin_recovery_minutes",
        "receipt_email_max_age_seconds",
        "receipt_min_dispatched_percent",
        "recovery_email_cooldown_seconds",
        "recovery_ip_max_requests",
    ]
    with pytest.raises(ValueError, match="greater than 0"):
        AppSettings(receipt_email_max_age_seconds=0)
    with pytest.raises(ValueError, match="greater than or equal to 0"):
        AppSettings(receipt_min_dispatched_percent=-1)
    with pytest.raises(ValueError, match="less than or equal to 100"):
        AppSettings(receipt_min_dispatched_percent=101)
    with pytest.raises(ValueError, match="reserved or predictable paths"):
        AppSettings(admin_secret_path=ROUTE_RECEIPT_EMAIL)


def test_every_setting_has_one_section() -> None:
    """A new setting must be placed in a section before it shows in the report."""
    placed = [setting.name for group in SETTING_SECTIONS.values() for setting in group]
    expected = [*AppSettings.model_fields, *(name.value for name in EnvironmentSettingName)]
    assert sorted(placed) == sorted(expected)


def test_env_example_follows_the_report_sections() -> None:
    """.env.example uses the report's section titles, in order, with each key under its own."""
    lines = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    section_of = {
        setting.name.upper(): title
        for title, group in SETTING_SECTIONS.items()
        for setting in group
    }
    titles: list[str] = []
    used: set[str | None] = set()
    current = None
    for index, line in enumerate(lines):
        if line == SECTION_RULE and index + 2 < len(lines) and lines[index + 2] == SECTION_RULE:
            current = lines[index + 1].removeprefix("# ")
            titles.append(current)
        elif key := re.match(r"^(?:# )?([A-Z][A-Z0-9_]+)=", line):
            assert section_of.get(key[1]) == current, f"{key[1]} is under {current}"
            used.add(current)

    assert titles == [title for title in SETTING_SECTIONS if title in used]


def test_report_prints_safe_values_and_hides_secrets(
    env_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Modes and flags print their values; secrets and URLs print only present or absent."""
    (env_dir / ".env").write_text(
        "".join(f"{key}={value}\n" for key, value in SECRET_VALUES.items())
        + "DATABASE_PLUGIN=postgres\nPAIRING_SWAPS_ENABLED=true\n"
        + "OLD_SMTP_PASSWORD=hidden-smtp-value\nLEGACY_FLAG=\n",
        encoding="utf-8",
    )
    before = (env_dir / ".env").read_bytes()
    monkeypatch.setenv("APP_ENV", "test")
    settings = AppSettings(_env_file=env_dir / ".env")
    database = InMemoryDatabasePlugin()
    database.driver.store.environment_settings = EnvironmentSettings.from_app_settings(settings)
    monkeypatch.setattr("cli.get_settings", lambda: settings)
    monkeypatch.setattr("cli.build_database", lambda _settings: database)

    assert main(["check-env"]) == 0
    output = capsys.readouterr().out
    report = _lines(output)

    for secret in [*SECRET_VALUES.values(), "hidden-smtp-value"]:
        assert secret not in output
    assert "  - LEGACY_FLAG\n  - OLD_SMTP_PASSWORD\n" in output
    assert (env_dir / ".env").read_bytes() == before
    assert report["APP_ENV"] == "test (environment)"
    assert report["DATABASE_PLUGIN"] == "postgres (.env)"
    assert report["DATABASE_URL"] == "present (.env)"
    assert report["ADMIN_SECRET_PATH"] == "present (.env)"
    assert report["PAIRING_SWAPS_ENABLED"] == "on (database)"
    assert report["REVEAL_DAY_PAIRINGS_ENABLED"] == "off (database)"
    assert report["ADMIN_SESSION_IDLE_SECONDS"] == "900 (default)"
    assert report["SMTP_HOST"] == "present (.env)"
    assert report["SMTP_PORT"] == "587 (default)"
    assert report["SMTP_SENDER_EMAIL"] == "present (.env)"
    assert report["SMTP_APP_PASSWORD"] == "present (.env)"
    assert output.count("| SETTING") == len(SETTING_SECTIONS)
    assert "Settings are valid." in output


def test_report_lists_problems_without_values(
    env_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Invalid live settings fail by name and still never print a secret."""
    monkeypatch.setenv("APP_ENV", "live")
    monkeypatch.setenv("ADMIN_PIN", "hidden-pin-value")
    monkeypatch.setenv("TEST_SAFE_RECIPIENT_OVERRIDE", "johndoe@example.com")

    assert main(["check-env"]) == 1
    output = capsys.readouterr().out
    report = _lines(output)

    assert "hidden-pin-value" not in output
    assert "johndoe@example.com" not in output
    assert LIVE_IGNORES_OVERRIDE in output
    assert report["APP_ENV"] == "live (environment, not validated)"
    assert report["ADMIN_PIN"] == "present (environment)"
    assert report["DATABASE_PLUGIN"] == "not set (default)"
    assert "Problems:" in output
    assert "DATABASE_PLUGIN must be one of" in output
    assert "Not used by the app" not in output
