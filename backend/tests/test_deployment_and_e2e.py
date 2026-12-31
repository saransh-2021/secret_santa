"""TDD tests for Render deployment packaging (.env.example, render.yaml) and full E2E lifecycle."""

from __future__ import annotations

import json
import re
import sys
import tomllib
from email import policy
from email.parser import BytesParser
from pathlib import Path

import httpx
import openpyxl
import pyotp
import pytest
import yaml
from pydantic import SecretStr

from backend import container
from backend.constants import (
    API_PREFIX,
    EXPECTED_INPUT_HEADERS,
    AppEnv,
    DatabasePluginName,
    EmailCampaignKind,
    ParticipantStatus,
)
from backend.main import create_app, get_asgi_app
from backend.security.mfa import AdminAuthenticator
from backend.services.matcher import verify_pairing_invariants
from backend.settings import AppSettings, get_settings
from backend.tests import (
    APP_DIR,
    ORGANIZER_ROUTES_JS,
    PROJECT_ROOT,
    PUBLIC_ROUTES_JS,
    browser_route_table,
    web_sources,
)
from backend.tests.fakes import MEMORY_DATABASE_URL, InMemoryDatabasePlugin, InMemoryDriver
from cli import run_init_draw, run_mail


def test_render_yaml_env_example_and_pinned_requirements_packaging() -> None:
    """Verify render.yaml, .env.example, and requirements.txt exist and follow strict safety."""
    render_yaml_path = PROJECT_ROOT / "render.yaml"
    env_example_path = PROJECT_ROOT / ".env.example"
    req_path = PROJECT_ROOT / "requirements.txt"

    assert render_yaml_path.is_file()
    assert env_example_path.is_file()
    assert req_path.is_file()

    # All lines in requirements.txt must be pinned with ==
    req_lines = [
        line.strip()
        for line in req_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(req_lines) >= 10
    assert all("==" in line for line in req_lines)
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert sorted(req_lines) == sorted(project["project"]["dependencies"])

    # Validate render.yaml structure and secret sync: false flags
    blueprint = yaml.safe_load(render_yaml_path.read_text(encoding="utf-8"))
    services = blueprint["services"]
    assert len(services) == 1
    web = services[0]
    assert web["type"] == "web"
    assert web["runtime"] == "docker"
    assert web["autoDeployTrigger"] == "off"
    assert web["healthCheckPath"] == "/health"
    assert (PROJECT_ROOT / web["dockerfilePath"]).is_file()
    assert not {"buildCommand", "startCommand", "dockerCommand"}.intersection(web)

    env_vars = {item["key"]: item for item in web["envVars"]}
    assert env_vars["DATABASE_PLUGIN"]["value"] == DatabasePluginName.POSTGRES.value
    for secret_key in (
        "DATABASE_URL",
        "MASTER_ENCRYPTION_KEY",
        "ADMIN_PIN_HASH",
        "ADMIN_MFA_SECRET",
        "ADMIN_SESSION_SECRET",
    ):
        assert secret_key in env_vars
        assert env_vars[secret_key].get("sync") is False
    assert not [key for key in env_vars if key.startswith("GITHUB_")]
    # ADMIN_SECRET_PATH and APP_URL stay optional so initial Blueprint deploy never blocks on them
    assert "APP_URL" not in env_vars
    assert "ADMIN_SECRET_PATH" not in env_vars

    # Validate .env.example documents safe defaults without real secrets
    env_example_text = env_example_path.read_text(encoding="utf-8")
    for documented_var in (
        "APP_ENV=test",
        "DATABASE_PLUGIN=",
        "DATABASE_URL=",
        "GOOGLE_SCRIPT_WEBHOOK_URL=",
        "GOOGLE_SCRIPT_SECRET=",
        "SMTP_HOST=",
        "SMTP_PORT=587",
        "SMTP_SENDER_EMAIL=",
        "SMTP_APP_PASSWORD=",
        "OUTLOOK_MODE=none",
        "python cli.py settings show",
        "python cli.py settings set <name> <value>",
        "MASTER_ENCRYPTION_KEY=",
        "ADMIN_SECRET_PATH=",
        "ADMIN_PIN=",
        "ADMIN_MFA_SECRET=",
        "ADMIN_SESSION_SECRET=",
    ):
        assert documented_var in env_example_text
    for removed in ("GITHUB_", "STORAGE_BACKEND", "MONGODB_URI", "MONGODB_DATABASE"):
        assert removed not in env_example_text

    readme_path = PROJECT_ROOT / "README.md"
    deploy_path = PROJECT_ROOT / "docs" / "DEPLOY.md"
    assert readme_path.is_file()
    assert deploy_path.is_file()
    deploy_text = deploy_path.read_text(encoding="utf-8")
    assert "## Part 1: Running the Local Organizer CLI (`cli.py`)" in deploy_text
    assert "## Part 2: Deploying the Web Portal on Render" in deploy_text


def test_compose_uses_shared_image_and_private_optional_data_services() -> None:
    """Compose builds one shared image and keeps optional data services private."""
    compose = yaml.safe_load((PROJECT_ROOT / "compose.yaml").read_text(encoding="utf-8"))
    web = compose["services"]["web"]

    assert web["build"] == {"context": ".", "dockerfile": "Dockerfile"}
    assert "command" not in web
    assert "depends_on" not in web
    assert web["stop_grace_period"] == "60s"
    for name, mount in (
        ("postgres", "/var/lib/postgresql/data"),
        ("mongodb", "/data/db"),
    ):
        service = compose["services"][name]
        assert service["profiles"] == [name]
        assert "ports" not in service
        assert set(service["networks"]) < set(web["networks"])
        assert all(compose["networks"][network]["internal"] for network in service["networks"])
        assert f"{name}-data:{mount}" in service["volumes"]
        assert f"{name}-data" in compose["volumes"]

    worker = compose["services"]["email-worker"]
    assert worker["profiles"] == ["email-worker"]
    assert worker["image"] == web["image"]
    assert worker["command"] == [
        "python",
        "-m",
        "cli",
        "worker",
        "--via",
        "smtp",
        "--watch",
    ]
    assert worker["cap_drop"] == ["ALL"]
    assert worker["security_opt"] == ["no-new-privileges:true"]
    assert "ports" not in worker
    assert set(worker["networks"]) == set(web["networks"])
    assert compose["networks"]["data"]["internal"] is True
    assert "default" in worker["networks"]


def _route_patterns(entries: str) -> list[re.Pattern[str]]:
    """Compile the Nginx route-map expressions emitted by the container setup."""
    return [re.compile(line.split()[0].removeprefix("~")) for line in entries.splitlines()]


def test_container_spa_routes_are_read_only_and_exact() -> None:
    """Page routes match only exact GET and HEAD paths, and unsafe admin paths fail."""
    entries = container.spa_route_entries(
        {"public": ["/", "/register"], "organizer": ["", "/setup"]},
        "/private-organizer",
    )
    patterns = _route_patterns(entries)

    assert patterns[0].fullmatch("GET:/")
    assert patterns[1].fullmatch("HEAD:/register")
    assert patterns[2].fullmatch("GET:/private-organizer")
    assert patterns[3].fullmatch("GET:/private-organizer/setup")
    for fallback in (
        "POST:/register",
        "GET:/unknown",
        "GET:/private-organizer-extra",
        "GET:/private-organizer/api/setup",
        "GET:/private-organizer/download-pairings.xlsx",
    ):
        assert not any(pattern.fullmatch(fallback) for pattern in patterns)

    with pytest.raises(ValueError, match="ADMIN_SECRET_PATH"):
        container.spa_route_entries({"public": ["/"], "organizer": [""]}, "/unsafe;path")


def test_container_real_route_tables_keep_spa_and_backend_paths_separate() -> None:
    """Real page, API, action, and export routes reach exactly one container target."""
    admin_root = "/private-organizer"
    public_pages = list(browser_route_table(PUBLIC_ROUTES_JS, "routes").values())
    organizer_pages = list(browser_route_table(ORGANIZER_ROUTES_JS, "pages").values())
    assert "export const paths = Object.values(routes)" in PUBLIC_ROUTES_JS.read_text(
        encoding="utf-8"
    )
    routes: container.PageRoutes = {
        "public": public_pages,
        "organizer": organizer_pages,
    }
    spa_patterns = _route_patterns(container.spa_route_entries(routes, admin_root))
    backend_patterns = _route_patterns(container._backend_route_entries(admin_root))

    page_paths = [
        *public_pages,
        *(admin_root + suffix for suffix in organizer_pages),
    ]
    assert len(page_paths) == len(set(page_paths))
    for path in page_paths:
        assert any(pattern.fullmatch(f"GET:{path}") for pattern in spa_patterns), path
        assert any(pattern.fullmatch(f"HEAD:{path}") for pattern in spa_patterns), path
        assert not any(pattern.match(path) for pattern in backend_patterns), path

    public_api_calls = [
        *(
            ("GET", API_PREFIX + path)
            for path in browser_route_table(PUBLIC_ROUTES_JS, "routes").values()
        ),
        *(
            ("GET", API_PREFIX + path)
            for path in browser_route_table(PUBLIC_ROUTES_JS, "reads").values()
        ),
        *(
            ("POST", API_PREFIX + path)
            for path in browser_route_table(PUBLIC_ROUTES_JS, "actions").values()
        ),
    ]
    organizer_api_calls = [
        *(
            ("GET", admin_root + API_PREFIX + path)
            for path in browser_route_table(ORGANIZER_ROUTES_JS, "pages").values()
        ),
        *(
            ("GET", admin_root + API_PREFIX + path)
            for path in browser_route_table(ORGANIZER_ROUTES_JS, "streams").values()
        ),
        *(
            ("POST", admin_root + API_PREFIX + path)
            for path in browser_route_table(ORGANIZER_ROUTES_JS, "actions").values()
        ),
        *(
            ("GET", admin_root + path)
            for path in browser_route_table(ORGANIZER_ROUTES_JS, "exportsByKind").values()
        ),
    ]
    backend_calls = [("GET", "/health"), *public_api_calls, *organizer_api_calls]
    assert len(backend_calls) == len(set(backend_calls))
    for method, path in backend_calls:
        assert any(pattern.match(path) for pattern in backend_patterns), (method, path)
        assert not any(pattern.fullmatch(f"{method}:{path}") for pattern in spa_patterns), (
            method,
            path,
        )

    for method, path in (
        ("GET", "/unknown"),
        ("HEAD", admin_root + "/unknown"),
        ("POST", "/register"),
        ("GET", "/download-unknown.xlsx"),
    ):
        assert not any(pattern.match(path) for pattern in backend_patterns), (method, path)
        assert not any(pattern.fullmatch(f"{method}:{path}") for pattern in spa_patterns), (
            method,
            path,
        )


def _write_container_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lay out the template and page files the container setup reads."""
    template = (PROJECT_ROOT / "docker" / "nginx.conf.template").read_text(encoding="utf-8")
    (tmp_path / "nginx.conf.template").write_text(template, encoding="utf-8")
    (tmp_path / "routes.json").write_text('{"public":["/"],"organizer":[""]}', encoding="utf-8")
    (tmp_path / "index.html").write_text("<head></head><body></body>", encoding="utf-8")
    (tmp_path / ".vite").mkdir()
    (tmp_path / ".vite" / "manifest.json").write_text(
        json.dumps({"src/features/organizer/organizer.jsx": {"file": "assets/organizer-abc.js"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(container, "_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(container, "_STATIC_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["container", str(tmp_path), "8090", "8001"])


def test_container_refuses_to_start_without_database_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Container setup exits with an error and writes no config when no database is chosen."""
    _write_container_inputs(tmp_path, monkeypatch)
    monkeypatch.setattr(container, "get_settings", lambda: AppSettings(app_env=AppEnv.TEST))

    with pytest.raises(SystemExit, match="DATABASE_PLUGIN"):
        container.main()
    assert not (tmp_path / "nginx.conf").exists()


@pytest.mark.parametrize(
    "manifest",
    [{}, {"src/features/organizer/organizer.jsx": {"file": "../outside.js"}}],
)
@pytest.mark.usefixtures("fake_postgres")
def test_container_rejects_unexpected_organizer_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: dict[str, object]
) -> None:
    """A missing or unsafe organizer bundle path stops setup before any page is written."""
    _write_container_inputs(tmp_path, monkeypatch)
    (tmp_path / ".vite" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(
        container,
        "get_settings",
        lambda: AppSettings(
            app_env=AppEnv.TEST,
            admin_secret_path="/private-organizer",
            database_plugin=DatabasePluginName.POSTGRES,
            database_url=SecretStr(MEMORY_DATABASE_URL),
        ),
    )

    with pytest.raises(SystemExit, match="React page routes"):
        container.main()
    assert not (tmp_path / "organizer.html").exists()


@pytest.mark.usefixtures("fake_postgres")
def test_container_generates_react_only_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Container setup writes the proxy config and page files for the React app only."""
    _write_container_inputs(tmp_path, monkeypatch)
    public_pages = list(browser_route_table(PUBLIC_ROUTES_JS, "routes").values())
    organizer_pages = list(browser_route_table(ORGANIZER_ROUTES_JS, "pages").values())
    (tmp_path / "routes.json").write_text(
        json.dumps({"public": public_pages, "organizer": organizer_pages}), encoding="utf-8"
    )
    monkeypatch.setattr(
        container,
        "get_settings",
        lambda: AppSettings(
            app_env=AppEnv.TEST,
            admin_secret_path="/private-organizer",
            database_plugin=DatabasePluginName.POSTGRES,
            database_url=SecretStr(MEMORY_DATABASE_URL),
        ),
    )
    monkeypatch.delenv("PORTAL_UI", raising=False)

    container.main()

    config = (tmp_path / "nginx.conf").read_text(encoding="utf-8")
    assert "listen 0.0.0.0:8090" in config
    assert "proxy_pass http://127.0.0.1:8001" in config
    assert "__SPA_ROUTES__" not in config
    assert "organizer-root" not in (tmp_path / "public.html").read_text(encoding="utf-8")
    organizer_page = (tmp_path / "organizer.html").read_text(encoding="utf-8")
    assert "%2Fprivate-organizer" in organizer_page
    assert '<link rel="modulepreload" href="/assets/organizer-abc.js">' in organizer_page
    assert "modulepreload" not in (tmp_path / "public.html").read_text(encoding="utf-8")

    assert "map $uri $backend_route {" in config
    assert 'if ($portal_shell = "") { return 404; }' in config
    proxy_patterns = re.findall(r"^\s+~(.+) 1;$", config, re.MULTILINE)
    downloads = browser_route_table(ORGANIZER_ROUTES_JS, "exportsByKind").values()
    for path in (
        "/health",
        "/ping",
        "/api/reveal",
        "/private-organizer/api/email",
        "/private-organizer/api/actions",
        *("/private-organizer" + suffix for suffix in downloads),
        "/private-organizer/download-unreceived.xlsx",
    ):
        assert any(re.match(pattern, path) for pattern in proxy_patterns)
    for path in ("/reveal", "/register", "/private-organizer/setup", "/unknown"):
        assert not any(re.match(pattern, path) for pattern in proxy_patterns)
    page_patterns = re.findall(r"^\s+~\^\(\?:GET\|HEAD\):(.+) /\w+\.html;$", config, re.MULTILINE)
    for path in (*public_pages, *("/private-organizer" + suffix for suffix in organizer_pages)):
        assert any(re.fullmatch(pattern, path) for pattern in page_patterns), path


@pytest.mark.usefixtures("fake_postgres")
async def test_uvicorn_factory_entrypoint_health_smoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify get_asgi_app() factory starts cleanly and serves /health 200 OK."""
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("DATABASE_PLUGIN", DatabasePluginName.POSTGRES.value)
    monkeypatch.setenv("DATABASE_URL", MEMORY_DATABASE_URL)
    get_settings.cache_clear()
    try:
        asgi_app = get_asgi_app()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=asgi_app),
            base_url="http://testserver",
        ) as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok", "environment": "test"}
    finally:
        get_settings.cache_clear()


async def test_full_12_participant_lifecycle_e2e(tmp_path: Path) -> None:
    """Full lifecycle: Excel -> init-draw -> 10x reveals -> Admin MFA -> .xlsx -> fallback .emls."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Participants"
    ws.append(list(EXPECTED_INPUT_HEADERS))
    for i in range(1, 13):
        ws.append(
            [
                f"Member {i:02d}",
                f"Hobby {i}" if i % 2 == 0 else None,
                f"{100 + i} Festive Road, Suite {i}",
                float(9876500000 + i),
                f"member{i:02d}@example.com",
                f"Avoid item {i}" if i % 4 == 0 else "",
            ]
        )
    # Add trailing empty formatted rows
    for _ in range(10):
        ws.append([None, None, None, None, None, None])
    excel_file = tmp_path / "team_12.xlsx"
    wb.save(excel_file)
    wb.close()

    driver = InMemoryDriver()
    mfa_secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    admin_pin = "Organizer#Secret2026"
    secret_path = "/vault_secret/admin/portal"

    settings = AppSettings(
        app_env=AppEnv.TEST,
        master_encryption_key=SecretStr("m" * 48),
        admin_secret_path=secret_path,
        admin_pin=SecretStr(admin_pin),
        admin_mfa_secret=SecretStr(mfa_secret),
        admin_session_secret=SecretStr("s" * 48),
    )

    invite_dir = tmp_path / "invites"
    init_res = await run_init_draw(
        excel_path=excel_file,
        output_dir=invite_dir,
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=driver.fresh_repository(),
    )
    assert init_res.participant_count == 12
    assert init_res.drafted_count == 12
    assert init_res.outlook_count == 0

    # Extract Base62 PINs from drafted .eml files
    pins_by_email: dict[str, str] = {}
    for eml_path in sorted(invite_dir.rglob("*.eml")):
        parsed = BytesParser(policy=policy.default).parsebytes(eml_path.read_bytes())
        to_addr = str(parsed["To"]).strip()
        plain = parsed.get_body(preferencelist=("plain",))
        assert plain is not None
        match = re.search(r"Your Private PIN:\s*([A-Za-z0-9]+)", plain.get_content())
        assert match is not None
        pins_by_email[to_addr] = match.group(1)

    repo = driver.fresh_repository()
    manifest_init = await repo.fetch_manifest()
    assert manifest_init is not None

    fixed_ts = 1_765_500_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        database=InMemoryDatabasePlugin(driver=driver, manifests=repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )

    revealed_recipients: dict[str, str] = {}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Origin": "http://testserver", "X-Requested-With": "XMLHttpRequest"},
    ) as client:
        # 7 participants reveal online; first participant reveals 10 times in a row!
        for idx, entry in enumerate(manifest_init.entries[:7]):
            pin = pins_by_email[entry.giver_email]
            visits = 10 if idx == 0 else 1
            seen_names: set[str] = set()
            for _ in range(visits):
                resp = await client.post(
                    "/api/reveal",
                    data={"giver_id": entry.giver_id, "pin": pin},
                )
                assert resp.status_code == 200
                seen_names.add(resp.json()["recipient"]["name"])
            assert len(seen_names) == 1
            revealed_recipients[entry.giver_name] = next(iter(seen_names))

        # Admin logs in with PIN + TOTP MFA and downloads unrevealed .xlsx
        totp_code = pyotp.TOTP(mfa_secret).at(int(fixed_ts))
        login_resp = await client.post(
            f"{secret_path}/api",
            data={"admin_pin": admin_pin, "totp_code": totp_code},
        )
        assert login_resp.status_code == 200
        dash_resp = await client.get(f"{secret_path}/api")
        assert dash_resp.status_code == 200
        assert dash_resp.json()["integrity_ok"] is True
        assert dash_resp.json()["proof"]["cycle_length"] == 12

        dl_resp = await client.get(f"{secret_path}/download-unrevealed.xlsx")
        assert dl_resp.status_code == 200
        unrevealed_xlsx = tmp_path / "unrevealed_5.xlsx"
        unrevealed_xlsx.write_bytes(dl_resp.content)

    # Organizer runs the unrevealed fallback locally on the downloaded .xlsx
    fallback_dir = tmp_path / "fallbacks"
    fb_res = await run_mail(
        kind=EmailCampaignKind.UNREVEALED_FALLBACK,
        unrevealed_excel_path=unrevealed_xlsx,
        output_dir=fallback_dir,
        settings=settings,
        pbkdf2_iterations=1_000,
        repository=driver.fresh_repository(),
    )
    assert fb_res.drafted_count == 5
    assert fb_res.outlook_count == 0

    for eml_path in sorted(fallback_dir.rglob("*.eml")):
        parsed = BytesParser(policy=policy.default).parsebytes(eml_path.read_bytes())
        plain = parsed.get_body(preferencelist=("plain",))
        assert plain is not None
        text = plain.get_content()
        giver_match = re.search(r"Hi (Member \d+),", text)
        recip_match = re.search(r"You are Secret Santa for: (Member \d+)", text)
        assert giver_match is not None
        assert recip_match is not None
        revealed_recipients[giver_match.group(1)] = recip_match.group(1)

    # Combine all 12 reveals (7 online + 5 fallback .emls) and verify single 12-cycle!
    assert len(revealed_recipients) == 12
    bijection, no_self, no_mutual, single_cycle, cycle_len = verify_pairing_invariants(
        list(revealed_recipients.items())
    )
    assert bijection is True
    assert no_self is True
    assert no_mutual is True
    assert single_cycle is True
    assert cycle_len == 12

    final_manifest = await driver.fresh_repository().fetch_manifest()
    assert final_manifest is not None
    assert final_manifest.verify_integrity() is True
    assert final_manifest.entries[0].reveal_count == 10
    assert sum(1 for e in final_manifest.entries if e.status == ParticipantStatus.REVEALED) == 7
    assert sum(1 for e in final_manifest.entries if e.status == ParticipantStatus.PENDING) == 5


def test_single_source_of_truth_constants_guard() -> None:
    """Domain constants belong in backend/constants.py."""
    constants_file = APP_DIR / "constants.py"
    guarded_literals = (
        "#a31d24",
        "#faf3e3",
        "210_000",
        "210000",
        "/reveal_yourself/admin/superuser",
        "Please Avoid (Optional)",
    )
    for py_file in web_sources():
        if py_file == constants_file:
            continue
        source = py_file.read_text(encoding="utf-8")
        for literal in guarded_literals:
            assert literal not in source, f"Magic literal '{literal}' found in {py_file}"


def test_render_web_app_never_uses_smtp_or_desktop_outlook_com() -> None:
    """Ensure web routes never invoke SMTP or Desktop Outlook COM, and public routes have 0 mail."""
    blueprint = yaml.safe_load((PROJECT_ROOT / "render.yaml").read_text(encoding="utf-8"))
    env_vars = {item["key"]: item for item in blueprint["services"][0]["envVars"]}
    assert all(not key.startswith("SMTP_") for key in env_vars)
    assert "OUTLOOK_MODE" not in env_vars

    for public_file in (
        PROJECT_ROOT / "backend" / "main.py",
        PROJECT_ROOT / "backend" / "routes" / "public.py",
    ):
        assert "mailer" not in public_file.read_text(encoding="utf-8")

    web_python_files = [
        PROJECT_ROOT / "backend" / "main.py",
        PROJECT_ROOT / "backend" / "routes" / "public.py",
        PROJECT_ROOT / "backend" / "routes" / "admin.py",
    ]
    for web_file in web_python_files:
        text = web_file.read_text(encoding="utf-8")
        assert "win32com" not in text
        assert "dispatch_messages_via_outlook" not in text


async def test_live_uvicorn_server_socket_health_smoke() -> None:
    """Boot a real uvicorn.Server on an ephemeral localhost socket and verify GET /health."""
    import asyncio
    import socket

    import uvicorn

    settings = AppSettings(app_env=AppEnv.TEST)
    app = create_app(settings=settings, database=InMemoryDatabasePlugin())

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    config = uvicorn.Config(app=app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(40):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started is True

        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"http://127.0.0.1:{port}/health")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok", "environment": "test"}
    finally:
        server.should_exit = True
        await serve_task
        sock.close()
