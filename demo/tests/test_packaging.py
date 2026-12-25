"""Contract tests for slim wheel and standalone release packaging."""

from __future__ import annotations

import tomllib
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError

import pytest
from PIL import Image

import demo.packaging as packaging
from demo.packaging import (
    DEMO_RUNTIME_PACKAGE_NAMES,
    slim_project_text,
    stage_release_tree,
)
from demo.release_notes import merge_download_section
from demo.scenarios import CLIENT_SCENARIO_IDS
from demo.support import (
    KULHAD_BUTTON_URL,
    KULHAD_LABEL,
    KULHAD_NEW_TAB_ATTRIBUTES,
    KULHAD_RELEASE_LINK,
)


@pytest.mark.parametrize(
    ("system", "expected"),
    [
        ("Windows", "secret-santa-demo-windows.exe"),
        ("Darwin", "secret-santa-demo-macos"),
        ("Linux", "secret-santa-demo-linux"),
    ],
)
def test_standalone_release_names_are_unique(system: str, expected: str) -> None:
    """Every supported runner produces a distinct GitHub release asset name."""
    assert packaging._standalone_release_name(system) == expected


def test_prepare_output_directory_accepts_runner_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub runner temp may live on a different filesystem root than Python temp."""
    system_temp = tmp_path / "python-temp"
    runner_temp = tmp_path / "runner-temp"
    monkeypatch.setattr("demo.packaging.tempfile.gettempdir", lambda: str(system_temp))
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))

    accepted = packaging._prepare_output_directory(runner_temp / "demo-wheel")

    assert accepted == (runner_temp / "demo-wheel").resolve()
    with pytest.raises(packaging.ReleaseBuildError, match="trusted temporary directory"):
        packaging._prepare_output_directory(tmp_path / "untrusted")


def test_merge_download_section_adds_current_links_once() -> None:
    """Release download links use the tag and remain stable across workflow reruns."""
    body = "## Secret Santa\n\nShowcase release."

    updated = merge_download_section(body, "saransh-2021/secret_santa", "v1.0.0")
    rerun = merge_download_section(updated, "saransh-2021/secret_santa", "v1.0.0")

    assert rerun == updated
    assert updated.count("## Download the Offline Demo") == 1
    assert (
        "https://github.com/saransh-2021/secret_santa/releases/download/"
        "v1.0.0/secret-santa-demo-windows.exe"
    ) in updated
    assert "/secret-santa-demo-macos" in updated
    assert "/secret-santa-demo-linux" in updated
    assert "secret_santa_platform-1.0.0-py3-none-any.whl" in updated
    assert "### Run from the Python wheel (`uv`)" in updated
    assert (
        'uvx --from "https://github.com/saransh-2021/secret_santa/releases/download/'
        'v1.0.0/secret_santa_platform-1.0.0-py3-none-any.whl" secret-santa-demo'
    ) in updated
    assert "### Windows Smart App Control" in updated
    assert "Do not turn off Smart App Control" in updated
    assert (
        'uv run --no-project --isolated --with "https://github.com/saransh-2021/secret_santa/'
        'releases/download/v1.0.0/secret_santa_platform-1.0.0-py3-none-any.whl" '
        "python -m demo"
    ) in updated
    assert "press `Ctrl+C` to stop" in updated
    assert KULHAD_RELEASE_LINK in updated
    assert KULHAD_RELEASE_LINK.startswith('<p align="left">')
    assert KULHAD_RELEASE_LINK.endswith("</p>")
    assert KULHAD_NEW_TAB_ATTRIBUTES in KULHAD_RELEASE_LINK
    assert f'<img src="{KULHAD_BUTTON_URL}"' in KULHAD_RELEASE_LINK
    assert f'alt="{KULHAD_LABEL}" height="44"' in KULHAD_RELEASE_LINK
    assert "## Support the Project" not in updated


def test_slim_project_text_installs_only_demo_runtime_dependencies() -> None:
    """The staged wheel retains only the explicit dependency set needed by the demo."""
    project = Path(__file__).resolve().parents[2]
    original = (project / "pyproject.toml").read_text(encoding="utf-8")

    slim = slim_project_text(original)

    parsed = tomllib.loads(slim)
    original_dependencies = set(tomllib.loads(original)["project"]["dependencies"])
    slim_dependencies = set(parsed["project"]["dependencies"])
    slim_names = {packaging._dependency_name(item) for item in slim_dependencies}
    assert slim_names == set(DEMO_RUNTIME_PACKAGE_NAMES)
    assert slim_dependencies < original_dependencies
    assert {
        "asyncpg==0.32.0",
        "beanie==2.2.0",
        "pymongo==4.20.3",
        "sqlalchemy==2.1.10",
        "pywin32==312; sys_platform == 'win32'",
    }.isdisjoint(slim_dependencies)
    assert {"fastapi==0.167.0", "cryptography==51.0.1", "uvicorn==0.56.0"}.issubset(
        slim_dependencies
    )
    assert "secret-santa-demo" in parsed["project"]["scripts"]
    assert slim_project_text(slim) == slim
    assert original == (project / "pyproject.toml").read_text(encoding="utf-8")


def test_stage_release_tree_bundles_complete_portal(tmp_path: Path) -> None:
    """An isolated source stage contains tracked code plus one complete local portal copy."""
    project = Path(__file__).resolve().parents[2]
    staged = tmp_path / "staged"
    portal = tmp_path / "portal"
    (portal / ".vite").mkdir(parents=True)
    (portal / "assets").mkdir()
    (portal / "index.html").write_text("<html></html>", encoding="utf-8")
    (portal / "routes.json").write_text('{"public":["/"],"organizer":[""]}', encoding="utf-8")
    (portal / ".vite" / "manifest.json").write_text("{}", encoding="utf-8")
    (portal / "assets" / "index.js").write_text("export {};", encoding="utf-8")

    stage_release_tree(project, staged, portal_root=portal)

    assert (staged / "pyproject.toml").is_file()
    assert (staged / "demo" / "__main__.py").is_file()
    assert (staged / "backend" / "templates" / "emails").is_dir()
    bundled = staged / "demo" / "_portal"
    staged_icon = staged / "frontend" / "src" / "assets" / "brand" / "secret-santa.ico"
    assert staged_icon.is_file()
    with Image.open(staged_icon) as icon_image:
        assert icon_image.format == "ICO"
        icon_sizes = icon_image.info.get("sizes")
        assert isinstance(icon_sizes, set)
        assert {(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)}.issubset(icon_sizes)
    assert (bundled / "index.html").read_text(encoding="utf-8") == "<html></html>"
    assert (bundled / ".vite" / "manifest.json").is_file()
    assert (bundled / "assets" / "index.js").is_file()
    assert (bundled / "routes.json").is_file()
    assert not (staged / "demo" / "tests").exists()
    assert not (staged / "backend" / "tests").exists()


def test_stage_release_tree_requires_complete_portal(tmp_path: Path) -> None:
    """Release staging fails clearly instead of falling back to a remote portal."""
    project = Path(__file__).resolve().parents[2]
    with pytest.raises(SystemExit, match="frontend portal build is missing"):
        stage_release_tree(project, tmp_path / "staged", portal_root=tmp_path / "missing")


def test_standalone_icon_enforces_windows_brand_asset(tmp_path: Path) -> None:
    """Windows standalone builds embed the branded .ico and fail if it is missing."""
    with pytest.raises(packaging.ReleaseBuildError, match="Windows release icon is missing"):
        packaging._standalone_icon(tmp_path, "Windows")

    icon = tmp_path / "frontend" / "src" / "assets" / "brand" / "secret-santa.ico"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b"ico")

    assert packaging._standalone_icon(tmp_path, "Windows") == icon
    assert packaging._standalone_icon(tmp_path, "Darwin") is None
    assert packaging._standalone_icon(tmp_path, "Linux") is None


def test_release_link_parser_accepts_new_tab_attributes() -> None:
    """Smoke checks find a portal link regardless of new-tab attribute order."""
    document = (
        '<a target="_blank" rel="noopener noreferrer" '
        'href="/demo-organizer/private" class="action">Organizer portal</a>'
    )

    assert packaging._link_href(document, "Organizer portal") == "/demo-organizer/private"


def test_readiness_does_not_retry_definite_http_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bound server returning an HTTP error fails immediately, without 180 retries."""

    class RunningProcess:
        """Report one long-running smoke process."""

        def poll(self) -> int | None:
            """Report that the fake smoke process remains running."""
            return None

    def fail(_base_url: str, _path: str) -> dict[str, object]:
        """Raise a definite HTTP error from the readiness probe."""
        raise HTTPError("http://127.0.0.1/health", 404, "Not Found", Message(), None)

    clock = iter((0.0, 0.0, 181.0))
    monkeypatch.setattr(packaging, "_get_json", fail)
    monkeypatch.setattr("demo.packaging.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("demo.packaging.time.sleep", lambda _seconds: None)

    with pytest.raises(HTTPError):
        packaging._wait_for_json("http://127.0.0.1:54321", "/health", RunningProcess())


def test_release_smoke_requires_the_compact_client_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wheel and executable smoke checks reject any leaked developer scenarios."""
    compact = [{"id": scenario_id} for scenario_id in CLIENT_SCENARIO_IDS]
    monkeypatch.setattr(packaging, "_get_json_array", lambda *_args: compact)
    packaging._smoke_compact_catalog("http://127.0.0.1:54321")

    monkeypatch.setattr(
        packaging,
        "_get_json_array",
        lambda *_args: [*compact, {"id": "queue-pending-worker-pass"}],
    )
    with pytest.raises(packaging.ReleaseBuildError, match="compact client catalog"):
        packaging._smoke_compact_catalog("http://127.0.0.1:54321")


def test_release_workflow_builds_both_visitor_paths_without_pyinstaller_dependency() -> None:
    """Release CI builds one slim wheel plus standalone binaries on every target OS."""
    project = Path(__file__).resolve().parents[2]
    workflow = (project / ".github" / "workflows" / "demo-release.yml").read_text(encoding="utf-8")
    pyproject = (project / "pyproject.toml").read_text(encoding="utf-8")

    assert "--wheel-only" in workflow
    assert "--binary-only" in workflow
    assert "--no-smoke" not in workflow
    assert "ubuntu-latest" in workflow
    assert "windows-latest" in workflow
    assert "macos-latest" in workflow
    assert 'node-version: "lts/*"' in workflow
    assert "actions/checkout@v7" in workflow
    assert "actions/setup-python@v7" in workflow
    assert "actions/setup-node@v7" in workflow
    assert "actions/upload-artifact@v7" in workflow
    assert "astral-sh/setup-uv@v10" in workflow
    assert "gh release upload" in workflow
    assert "pyinstaller" not in pyproject.lower()
