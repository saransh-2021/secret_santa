"""Contract tests for slim wheel and standalone release packaging."""

from __future__ import annotations

import io
import subprocess
import tomllib
import urllib.request
from collections.abc import Sequence
from email.message import Message
from http import HTTPStatus
from pathlib import Path
from typing import NoReturn
from urllib.error import HTTPError
from urllib.request import Request

import pytest
from PIL import Image

import demo.packaging as packaging
import demo.release.smoke as release_smoke
import demo.release.staging as release_staging
import demo.release_notes as release_notes
from demo.packaging import (
    DEMO_RUNTIME_PACKAGE_NAMES,
    slim_project_text,
    stage_release_tree,
)
from demo.release import link_href as release_link_href
from demo.release.build import standalone_icon
from demo.release.metadata import (
    HealthResponse,
    dependency_name,
    load_release_metadata,
    parse_session,
)
from demo.release_notes import download_section, merge_download_section
from demo.constants import CLIENT_SCENARIO_IDS
from demo.support import (
    KULHAD_BUTTON_URL,
    KULHAD_LABEL,
    KULHAD_NEW_TAB_ATTRIBUTES,
    KULHAD_RELEASE_LINK,
)


class _RunningReleaseProcess:
    def poll(self) -> None:
        return None


class _StatusResponse(io.BytesIO):
    status = 200


def _complete_portal(root: Path) -> Path:
    (root / ".vite").mkdir(parents=True)
    (root / "assets").mkdir()
    (root / "index.html").write_text("<html></html>", encoding="utf-8")
    (root / "routes.json").write_text("{}", encoding="utf-8")
    (root / ".vite" / "manifest.json").write_text("{}", encoding="utf-8")
    (root / "assets" / "index.js").write_text("export {};", encoding="utf-8")
    return root


def _release_project(root: Path) -> Path:
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (root / "demo").mkdir()
    (root / "demo" / "linked.py").write_text("linked = True\n", encoding="utf-8")
    return root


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
    assert load_release_metadata().standalone_release_name(system) == expected


def test_prepare_output_directory_accepts_runner_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub runner temp may live on a different filesystem root than Python temp."""
    system_temp = tmp_path / "python-temp"
    runner_temp = tmp_path / "runner-temp"
    monkeypatch.setattr("demo.release.staging.tempfile.gettempdir", lambda: str(system_temp))
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))

    accepted = release_staging.prepare_output_directory(runner_temp / "demo-wheel")

    assert accepted == (runner_temp / "demo-wheel").resolve()
    with pytest.raises(packaging.ReleaseBuildError, match="trusted temporary directory"):
        release_staging.prepare_output_directory(tmp_path / "untrusted")


def test_merge_download_section_adds_current_links_once() -> None:
    """Release download links use the tag and remain stable across workflow reruns."""
    body = "## Secret Santa\n\nShowcase release."
    wheel_filename = load_release_metadata().wheel_filename

    updated = merge_download_section(body, "saransh-2021/secret_santa", "v1.0.1")
    rerun = merge_download_section(updated, "saransh-2021/secret_santa", "v1.0.1")

    assert wheel_filename == "secret_santa_platform-1.0.1-py3-none-any.whl"
    assert rerun == updated
    assert updated.count("## Download the Offline Demo") == 1
    assert (
        "https://github.com/saransh-2021/secret_santa/releases/download/"
        "v1.0.1/secret-santa-demo-windows.exe"
    ) in updated
    assert "/secret-santa-demo-macos" in updated
    assert "/secret-santa-demo-linux" in updated
    assert wheel_filename in updated
    assert "### Run from the Python wheel (`uv`)" in updated
    assert (
        'uvx --from "https://github.com/saransh-2021/secret_santa/releases/download/'
        f'v1.0.1/{wheel_filename}" secret-santa-demo'
    ) in updated
    assert "### Windows Smart App Control" in updated
    assert "Do not turn off Smart App Control" in updated
    assert (
        'uv run --no-project --isolated --with "https://github.com/saransh-2021/secret_santa/'
        f'releases/download/v1.0.1/{wheel_filename}" python -m demo'
    ) in updated
    assert "press `Ctrl+C` to stop" in updated
    assert KULHAD_RELEASE_LINK in updated
    assert KULHAD_RELEASE_LINK.startswith('<p align="left">')
    assert KULHAD_RELEASE_LINK.endswith("</p>")
    assert KULHAD_NEW_TAB_ATTRIBUTES in KULHAD_RELEASE_LINK
    assert f'<img src="{KULHAD_BUTTON_URL}"' in KULHAD_RELEASE_LINK
    assert f'alt="{KULHAD_LABEL}" height="44"' in KULHAD_RELEASE_LINK
    assert "## Support the Project" not in updated


@pytest.mark.parametrize(
    ("tag", "encoded_tag"),
    [
        ("v1.0.0+rc1", "v1.0.0%2Brc1"),
        ("release/v1", "release%2Fv1"),
        ("v1.0.1+rc/1", "v1.0.1%2Brc%2F1"),
    ],
)
def test_release_download_tag_is_url_encoded(tag: str, encoded_tag: str) -> None:
    """Plus and slash characters in release tags remain literal in download URLs."""
    section = download_section("saransh-2021/secret_santa", tag)

    assert f"/releases/download/{encoded_tag}/secret-santa-demo-windows.exe" in section
    assert f"/releases/download/{encoded_tag}/secret-santa-demo-macos" in section
    assert f"/releases/download/{encoded_tag}/secret-santa-demo-linux" in section
    assert f"/releases/download/{encoded_tag}/secret_santa_platform-" in section
    assert f"/releases/tag/{encoded_tag}" in section


@pytest.mark.parametrize(
    "body",
    [
        "<!-- secret-santa-downloads:start -->incomplete",
        "incomplete<!-- secret-santa-downloads:end -->",
        "<!-- secret-santa-downloads:end -->crossed<!-- secret-santa-downloads:start -->",
    ],
)
def test_merge_download_section_rejects_incomplete_markers(body: str) -> None:
    """A lone or crossed marker pair cannot produce half a release section."""
    with pytest.raises(ValueError, match="incomplete download markers"):
        merge_download_section(body, "saransh-2021/secret_santa", "v1.0.0")


def test_slim_project_text_installs_only_demo_runtime_dependencies() -> None:
    """The staged wheel retains only the explicit dependency set needed by the demo."""
    project = Path(__file__).resolve().parents[2]
    original = (project / "pyproject.toml").read_text(encoding="utf-8")

    slim = slim_project_text(original)

    parsed = tomllib.loads(slim)
    original_dependencies = set(tomllib.loads(original)["project"]["dependencies"])
    slim_dependencies = set(parsed["project"]["dependencies"])
    slim_names = {dependency_name(item) for item in slim_dependencies}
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
    staged_icon = staged / "frontend" / "src" / "assets" / "brand" / "secret-santa.ico"
    assert staged_icon.is_file()
    with Image.open(staged_icon) as icon_image:
        assert icon_image.format == "ICO"
        icon_sizes = icon_image.info.get("sizes")
        assert isinstance(icon_sizes, set)
        assert {(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)}.issubset(icon_sizes)
    bundled = staged / "demo" / "_portal"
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


@pytest.mark.parametrize(
    "missing_entry",
    ["index.html", "routes.json", ".vite/manifest.json", "assets-directory", "assets-file"],
)
def test_stage_release_tree_rejects_every_incomplete_asset_entry(
    tmp_path: Path,
    missing_entry: str,
) -> None:
    """Release staging pins every required portal file and the assets directory contract."""
    project = Path(__file__).resolve().parents[2]
    portal = tmp_path / "portal"
    (portal / ".vite").mkdir(parents=True)
    (portal / "assets").mkdir()
    (portal / "index.html").write_text("<html></html>", encoding="utf-8")
    (portal / "routes.json").write_text('{"public":["/"],"organizer":[""]}', encoding="utf-8")
    (portal / ".vite" / "manifest.json").write_text("{}", encoding="utf-8")

    if missing_entry == "assets-directory":
        (portal / "assets").rmdir()
    elif missing_entry == "assets-file":
        (portal / "assets").rmdir()
        (portal / "assets").write_text("not a directory", encoding="utf-8")
    else:
        (portal / missing_entry).unlink()

    with pytest.raises(SystemExit, match="frontend portal build is missing"):
        stage_release_tree(project, tmp_path / "staged", portal_root=portal)


def test_release_link_parser_accepts_new_tab_attributes() -> None:
    """Smoke checks find a portal link regardless of new-tab attribute order."""
    document = (
        '<a target="_blank" rel="noopener noreferrer" '
        'href="/demo-organizer/private" class="action">Organizer portal</a>'
    )

    assert release_link_href(document, "Organizer portal") == "/demo-organizer/private"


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
    monkeypatch.setattr(release_smoke, "_json_object", fail)
    monkeypatch.setattr("demo.release.smoke.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("demo.release.smoke.time.sleep", lambda _seconds: None)

    with pytest.raises(HTTPError):
        release_smoke._wait_for_json("http://127.0.0.1:54321", "/health", RunningProcess())


def test_release_smoke_requires_the_compact_client_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wheel and executable smoke checks reject any leaked developer scenarios."""
    compact = [{"id": scenario_id} for scenario_id in CLIENT_SCENARIO_IDS]
    monkeypatch.setattr(release_smoke, "_wait_for_json", lambda *_args: HealthResponse("ok"))
    monkeypatch.setattr(
        release_smoke, "_open_loopback", lambda *_args, **_kwargs: _StatusResponse()
    )
    monkeypatch.setattr(
        release_smoke,
        "_json_object",
        lambda *_args: {
            "participant_passes": [{"giver_id": "giver", "pin": "1234"}],
            "organizer": {"pin": "5678", "totp": "123456"},
        },
    )
    monkeypatch.setattr(release_smoke, "_post_form", lambda *_args: None)
    monkeypatch.setattr(release_smoke, "_link_href", lambda *_args: "/organizer")
    monkeypatch.setattr(release_smoke, "_json_array", lambda *_args: compact)
    release_smoke._smoke_requests("http://127.0.0.1:54321", _RunningReleaseProcess())

    monkeypatch.setattr(
        release_smoke,
        "_json_array",
        lambda *_args: [*compact, {"id": "queue-pending-worker-pass"}],
    )
    with pytest.raises(packaging.ReleaseBuildError, match="compact client catalog"):
        release_smoke._smoke_requests("http://127.0.0.1:54321", _RunningReleaseProcess())


def test_standalone_icon_enforces_windows_brand_asset(tmp_path: Path) -> None:
    """Windows standalone builds embed the branded .ico and fail if it is missing."""
    with pytest.raises(packaging.ReleaseBuildError, match="Windows release icon is missing"):
        standalone_icon(tmp_path, "Windows")

    icon = tmp_path / "frontend" / "src" / "assets" / "brand" / "secret-santa.ico"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b"ico")

    assert standalone_icon(tmp_path, "Windows") == icon
    assert standalone_icon(tmp_path, "Darwin") is None
    assert standalone_icon(tmp_path, "Linux") is None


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


@pytest.mark.parametrize("kind", ["tracked", "icon", "portal"])
def test_stage_release_tree_rejects_symlinks(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tracked, icon, and portal symlinks cannot enter or escape a release stage."""
    project = _release_project(tmp_path / "project")
    portal = _complete_portal(tmp_path / "portal")
    tracked: tuple[Path, ...] = (Path("pyproject.toml"), Path("demo/linked.py"))
    symlink = project / "demo" / "linked.py"
    if kind == "icon":
        tracked = (Path("pyproject.toml"),)
        symlink = project / "frontend" / "src" / "assets" / "brand" / "secret-santa.ico"
        symlink.parent.mkdir(parents=True)
        symlink.write_bytes(b"ico")
    elif kind == "portal":
        tracked = (Path("pyproject.toml"),)
        symlink = portal / "assets" / "index.js"
    monkeypatch.setattr(release_staging, "_tracked_files", lambda _root: tracked)
    original_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda path: path == symlink or original_is_symlink(path),
    )

    with pytest.raises(packaging.ReleaseBuildError, match="symlink"):
        stage_release_tree(project, tmp_path / "staged", portal_root=portal)


def test_release_smoke_opener_disables_proxies_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loopback smoke traffic cannot use proxies or follow redirect targets."""
    handlers: list[object] = []

    def capture_handlers(*captured: object) -> urllib.request.OpenerDirector:
        handlers.extend(captured)
        return urllib.request.OpenerDirector()

    monkeypatch.setattr(urllib.request, "build_opener", capture_handlers)
    release_smoke._loopback_opener()
    proxy = next(
        handler for handler in handlers if isinstance(handler, urllib.request.ProxyHandler)
    )
    assert vars(proxy).get("proxies") == {}
    redirect = next(
        handler for handler in handlers if isinstance(handler, release_smoke._NoRedirect)
    )

    with pytest.raises(packaging.ReleaseBuildError, match="must not follow HTTP redirects"):
        redirect.redirect_request(
            Request("http://127.0.0.1:54321/start"),
            io.BytesIO(),
            HTTPStatus.FOUND,
            "Found",
            Message(),
            "http://127.0.0.1:54321/target",
        )


def test_release_smoke_popen_receives_isolated_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient credentials never cross into the release smoke child process."""
    monkeypatch.setenv("GH_TOKEN", "ambient-secret")
    monkeypatch.setenv("SECRET_API_KEY", "ambient-secret")
    captured: dict[str, str] = {}

    def capture_popen(_command: Sequence[str], **kwargs: object) -> NoReturn:
        environment = kwargs.get("env")
        assert isinstance(environment, dict)
        captured.update(environment)
        raise OSError("stop after environment capture")

    monkeypatch.setattr(subprocess, "Popen", capture_popen)
    with pytest.raises(OSError, match="environment capture"):
        release_smoke.smoke_artifact(["release-command"], cwd=Path.cwd())

    assert "GH_TOKEN" not in captured
    assert "SECRET_API_KEY" not in captured
    assert captured["DATABASE_PLUGIN"] == "mongodb"
    assert captured["PYTHONUNBUFFERED"] == "1"


@pytest.mark.parametrize(
    ("owner", "field", "missing"),
    [
        ("participant", "pin", True),
        ("participant", "pin", False),
        ("organizer", "totp", True),
        ("organizer", "totp", False),
    ],
)
def test_release_smoke_rejects_invalid_typed_credentials(
    owner: str, field: str, missing: bool
) -> None:
    """Missing or non-string PIN/TOTP fields fail at the JSON boundary."""
    participant: dict[str, object] = {"giver_id": "giver", "pin": "1234"}
    organizer: dict[str, object] = {"pin": "5678", "totp": "123456"}
    target = participant if owner == "participant" else organizer
    if missing:
        del target[field]
    else:
        target[field] = 123

    with pytest.raises(packaging.ReleaseBuildError, match="non-empty string"):
        parse_session(
            {
                "participant_passes": [participant],
                "organizer": organizer,
            }
        )


@pytest.mark.parametrize(
    "repository",
    ["owner/repo](https://evil.example)", "owner/..", "./repo", "owner/repo/extra"],
)
def test_release_notes_rejects_invalid_repository_syntax(repository: str) -> None:
    """Repository values cannot inject Markdown or URL path segments."""
    with pytest.raises(ValueError, match="owner/name"):
        merge_download_section("body", repository, "v1.0.0")


def test_release_notes_reject_duplicate_marker_blocks() -> None:
    """Release notes reject ambiguous duplicate download marker blocks."""
    body = "\n".join(
        (
            release_notes._DOWNLOADS_START,
            release_notes._DOWNLOADS_END,
            release_notes._DOWNLOADS_START,
            release_notes._DOWNLOADS_END,
        )
    )

    with pytest.raises(ValueError, match="duplicate download markers"):
        merge_download_section(body, "saransh-2021/secret_santa", "v1.0.0")
