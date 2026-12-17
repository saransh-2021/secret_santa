"""Shared pytest configuration and reusable in-memory GitHub Gist HTTP simulator."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from backend.constants import GIST_MANIFEST_FILENAME, DatabasePluginName
from backend.database import registry
from backend.repositories.gist_store import GitHubGistRepository
from backend.settings import get_settings


@pytest.fixture
def fake_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve DATABASE_PLUGIN=postgres from the in-memory test plugin."""
    monkeypatch.setitem(registry.PLUGIN_MODULES, DatabasePluginName.POSTGRES, "backend.tests.fakes")


class MockGistBackend:
    """In-memory HTTP simulator for GitHub Gist GET/PATCH API endpoints."""

    def __init__(self, gist_id: str = "gist_test_sim") -> None:
        self.gist_id = gist_id
        self.files: dict[str, str] = {}
        self.get_calls = 0
        self.patch_calls = 0

    @property
    def content(self) -> str | None:
        return self.files.get(GIST_MANIFEST_FILENAME)

    @content.setter
    def content(self, value: str | None) -> None:
        if value is None:
            self.files.pop(GIST_MANIFEST_FILENAME, None)
        else:
            self.files[GIST_MANIFEST_FILENAME] = value

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.get_calls += 1
            files_payload = {name: {"content": val} for name, val in self.files.items()}
            return httpx.Response(200, json={"id": self.gist_id, "files": files_payload})
        if request.method == "PATCH":
            self.patch_calls += 1
            body = json.loads(request.content.decode("utf-8"))
            for fname, fobj in body.get("files", {}).items():
                if isinstance(fobj, dict) and "content" in fobj:
                    self.files[str(fname)] = str(fobj["content"])
            files_payload = {name: {"content": val} for name, val in self.files.items()}
            return httpx.Response(
                200,
                json={
                    "id": self.gist_id,
                    "files": files_payload,
                },
            )
        return httpx.Response(405)

    def make_repo(
        self,
        *,
        master_key: str = "m" * 48,
        pbkdf2_iterations: int = 1_000,
        flush_interval_seconds: float = 180.0,
    ) -> GitHubGistRepository:
        return GitHubGistRepository(
            gist_id=self.gist_id,
            github_token="ghp_mock_test_token",
            master_encryption_key=master_key,
            pbkdf2_iterations=pbkdf2_iterations,
            flush_interval_seconds=flush_interval_seconds,
            transport=httpx.MockTransport(self.handler),
        )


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
    get_settings.cache_clear()
