"""Shared pytest configuration."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.constants import DatabasePluginName
from backend.database import registry
from backend.settings import get_settings


@pytest.fixture
def fake_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve DATABASE_PLUGIN=postgres from the in-memory test plugin."""
    monkeypatch.setitem(registry.PLUGIN_MODULES, DatabasePluginName.POSTGRES, "backend.tests.fakes")


@pytest.fixture(autouse=True)
def _isolate_working_directory_from_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure tests never read or affect a real .env file in secret_santa_app/."""
    isolated_cwd = tmp_path / "_isolated_cwd"
    isolated_cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(isolated_cwd)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    monkeypatch.delenv("APP_URL", raising=False)
    for name in ("DATABASE_PLUGIN", "DATABASE_URL", "REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
