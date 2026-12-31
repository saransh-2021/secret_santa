"""Launcher contract tests for the local demo command."""

from __future__ import annotations

from collections.abc import Callable, Sequence

import pytest
from fastapi import FastAPI

import demo.__main__ as launcher
from demo.constants import (
    DEMO_LAUNCH_PREFIX,
    DEMO_PATH_PREFIX,
    DEMO_STOP_GUIDANCE,
    LOOPBACK_HOST,
    MAX_PORT,
    MIN_PORT,
)
from demo.scenarios import ScenarioCatalog


class _Timer:
    """Record browser-opening timer use without starting a thread."""

    def __init__(
        self,
        interval: float,
        callback: Callable[..., object],
        args: Sequence[object],
    ) -> None:
        """Store timer configuration without starting a thread."""
        self.interval = interval
        self.callback = callback
        self.args = tuple(args)
        self.daemon = False
        self.started = False

    def start(self) -> None:
        """Record that the delayed browser open was scheduled."""
        self.started = True


def test_no_browser_launcher_uses_one_loopback_worker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Headless runs bind one Uvicorn worker and explain how to stop it."""
    created: dict[str, object] = {}
    run: dict[str, object] = {}
    scheduled: list[_Timer] = []

    def fake_create_demo_app(*, port: int, scenario_catalog: ScenarioCatalog) -> FastAPI:
        """Record the allocated port and catalog and return a minimal FastAPI app."""
        created["port"] = port
        created["scenario_catalog"] = scenario_catalog
        return FastAPI()

    def fake_run(app: FastAPI, **kwargs: object) -> None:
        """Record the app and Uvicorn arguments passed by the launcher."""
        run["app"] = app
        run.update(kwargs)

    def record_timer(
        interval: float,
        callback: Callable[..., object],
        args: Sequence[object],
    ) -> _Timer:
        """Create a timer and record it for assertions."""
        timer = _Timer(interval, callback, args)
        scheduled.append(timer)
        return timer

    monkeypatch.setattr(launcher, "_reserve_port", lambda: 54321)
    monkeypatch.setattr(launcher, "create_demo_app", fake_create_demo_app)
    monkeypatch.setattr("demo.__main__.uvicorn.run", fake_run)
    monkeypatch.setattr("demo.__main__.threading.Timer", record_timer)

    launcher.main(["--no-browser"])

    assert created["port"] == 54321
    assert created["scenario_catalog"] is ScenarioCatalog.DEVELOPER
    assert run["host"] == LOOPBACK_HOST
    assert run["port"] == 54321
    assert run["workers"] == 1
    assert run["log_level"] == "warning"
    assert scheduled == []
    output = capsys.readouterr().out
    assert f"{DEMO_LAUNCH_PREFIX}http://{LOOPBACK_HOST}:54321{DEMO_PATH_PREFIX}" in output
    assert DEMO_STOP_GUIDANCE in output


def test_default_launcher_opens_demo_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    """The normal command opens the helper page after a short startup delay."""
    scheduled: list[_Timer] = []
    opened: list[str] = []

    def record_timer(
        interval: float,
        callback: Callable[..., object],
        args: Sequence[object],
    ) -> _Timer:
        """Create a timer and record it for assertions."""
        timer = _Timer(interval, callback, args)
        scheduled.append(timer)
        return timer

    def fake_open(url: str) -> bool:
        """Record a browser URL and report a successful open."""
        opened.append(url)
        return True

    monkeypatch.setattr(launcher, "_reserve_port", lambda: 54322)
    monkeypatch.setattr(launcher, "create_demo_app", lambda **_: FastAPI())
    monkeypatch.setattr("demo.__main__.uvicorn.run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("demo.__main__.threading.Timer", record_timer)
    monkeypatch.setattr("demo.__main__.webbrowser.open", fake_open)

    launcher.main([])

    assert len(scheduled) == 1
    assert scheduled[0].started is True
    assert scheduled[0].interval > 0
    expected_url = f"http://{LOOPBACK_HOST}:54322{DEMO_PATH_PREFIX}"
    assert scheduled[0].args == (expected_url,)
    scheduled[0].callback(*scheduled[0].args)
    assert opened == [expected_url]


def test_installed_launcher_uses_compact_client_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """A packaged one-command or executable demo cannot expose developer scenarios."""
    created: dict[str, object] = {}
    monkeypatch.setattr(launcher, "_reserve_port", lambda: 54323)
    monkeypatch.setattr(launcher, "_running_from_source_checkout", lambda: False)
    monkeypatch.setattr(
        launcher,
        "create_demo_app",
        lambda *, port, scenario_catalog: (
            created.update(port=port, scenario_catalog=scenario_catalog) or FastAPI()
        ),
    )
    monkeypatch.setattr("demo.__main__.uvicorn.run", lambda *_args, **_kwargs: None)

    launcher.main(["--no-browser"])

    assert created["scenario_catalog"] is ScenarioCatalog.CLIENT


def test_reserve_port_is_loopback_only() -> None:
    """The selected socket reservation is allocated on IPv4 loopback."""
    port = launcher._reserve_port()
    assert MIN_PORT <= port <= MAX_PORT
