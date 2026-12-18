"""The settings report shows safe values and hides secrets, URLs and paths."""

import re
from pathlib import Path

import pytest

from backend.env_report import SETTING_SECTIONS
from backend.settings import AppSettings
from backend.tests import PROJECT_ROOT
from cli import main

SECTION_RULE = "# " + "=" * 78

SECRET_DATABASE_URL = "postgresql://johndoe:hidden-password@db.example.com:5432/santa"
SECRET_VALUES = {
    "DATABASE_URL": SECRET_DATABASE_URL,
    "MASTER_ENCRYPTION_KEY": "k" * 48,
    "ADMIN_SECRET_PATH": "/hidden-organizer",
    "PORTAL_BASE_URL": "https://santa.example.com",
}


@pytest.fixture
def env_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run from an empty folder with no setting taken from the machine environment."""
    for name in AppSettings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _lines(output: str) -> dict[str, str]:
    """Map each setting name in the report to its status text."""
    keys = {name.upper() for name in AppSettings.model_fields}
    report = {}
    for line in output.splitlines():
        key, _, state = line.strip().partition(" ")
        if key in keys:
            report[key] = state.strip()
    assert set(report) == keys
    return report


def test_every_setting_has_one_section() -> None:
    """A new setting must be placed in a section before it shows in the report."""
    placed = [name for names in SETTING_SECTIONS.values() for name in names]
    assert sorted(placed) == sorted(AppSettings.model_fields)


def test_env_example_follows_the_report_sections() -> None:
    """.env.example uses the report's section titles, in order, with each key under its own."""
    lines = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    section_of = {
        name.upper(): title for title, names in SETTING_SECTIONS.items() for name in names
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
    assert report["PAIRING_SWAPS_ENABLED"] == "on (.env)"
    assert report["REVEAL_DAY_PAIRINGS_ENABLED"] == "off (default)"
    assert report["REDIS_URL"] == "absent"
    assert report["ADMIN_SESSION_IDLE_SECONDS"] == "900 (default)"
    assert "Settings are valid." in output


def test_report_lists_problems_without_values(
    env_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Invalid live settings fail by name and still never print a secret."""
    monkeypatch.setenv("APP_ENV", "live")
    monkeypatch.setenv("ADMIN_PIN", "hidden-pin-value")

    assert main(["check-env"]) == 1
    output = capsys.readouterr().out
    report = _lines(output)

    assert "hidden-pin-value" not in output
    assert report["APP_ENV"] == "live (environment, not validated)"
    assert report["ADMIN_PIN"] == "present (environment)"
    assert report["DATABASE_PLUGIN"] == "not set (default)"
    assert "Problems:" in output
    assert "DATABASE_PLUGIN must be one of" in output
    assert "Not used by the app" not in output
