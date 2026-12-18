"""Automated code-health, boundary-hardening, anti-SSRF, and zero-PII log guard tests."""

from __future__ import annotations

import ast
import logging
from collections.abc import Sequence
from http import HTTPStatus

import httpx
import pyotp
import pytest
from pydantic import SecretStr, ValidationError

from backend.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    ADMIN_SESSION_COOKIE_NAME,
    MAX_EXCEL_FILE_BYTES,
    AppEnv,
)
from backend.database import ManifestStorageError
from backend.database.buffer.in_memory import InMemoryStagedRepository
from backend.email import EmailConfigurationError
from backend.main import create_app
from backend.models.domain import DrawManifest, EncryptedEntry, ParticipantInput
from backend.security.mfa import AdminAuthenticator
from backend.security.rate_limit import extract_client_ip
from backend.security.sanitize import validate_https_webhook_url
from backend.services.mailer import dispatch_messages_via_google_script, prepare_invite_pin_email
from backend.services.matcher import generate_verified_draw
from backend.settings import AppSettings
from backend.tests import APP_DIR, PROJECT_ROOT, web_sources
from backend.tests.fakes import InMemoryCommittedStore, InMemoryDatabasePlugin, InMemoryDriver

CLI_FILE = PROJECT_ROOT / "cli.py"
GUARD_SECRET_PATH = "/reveal_yourself/admin/superuser"
GUARD_ADMIN_PIN = "AdminGuard#2026"
GUARD_MFA_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
API_HEADERS = {"Origin": "http://testserver", "X-Requested-With": "XMLHttpRequest"}


def test_legacy_ssr_package_and_templates_removed() -> None:
    """Ensure the legacy SSR package is removed and only active email templates remain."""
    assert not (PROJECT_ROOT / "legacy").exists()
    assert list((APP_DIR / "templates").glob("*.html")) == []
    email_templates = list((APP_DIR / "templates" / "emails").glob("*.html"))
    assert len(email_templates) >= 5
    for py_file in web_sources():
        text = py_file.read_text(encoding="utf-8")
        assert "TemplateResponse" not in text, py_file
        assert "from legacy" not in text, py_file
        assert "import legacy" not in text, py_file


def test_ast_guard_zero_raw_http_status_integers_in_app() -> None:
    """Enforce http.HTTPStatus across the backend package."""
    violations: list[str] = []
    for py_file in web_sources():
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        rel = py_file.relative_to(PROJECT_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "status_code":
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, int):
                    violations.append(f"{rel}:{node.lineno} raw status_code={node.value.value}")
            elif isinstance(node, ast.Compare):
                comparators = [node.left, *node.comparators]
                has_status_attr = any(
                    isinstance(expr, ast.Attribute) and expr.attr == "status_code"
                    for expr in comparators
                )
                if has_status_attr:
                    for expr in comparators:
                        if isinstance(expr, ast.Constant) and isinstance(expr.value, int):
                            violations.append(
                                f"{rel}:{node.lineno} raw status_code comparison with {expr.value}"
                            )
    assert violations == []


def test_ast_guard_zero_catch_all_except_exception_and_logged_tracebacks() -> None:
    """Forbid bare/catch-all except blocks and require exc_info on except-handler logs."""
    catch_violations: list[str] = []
    log_violations: list[str] = []

    for py_file in (*web_sources(), CLI_FILE):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        rel = py_file.relative_to(PROJECT_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if node.type is None:
                catch_violations.append(f"{rel}:{node.lineno} bare except:")
            elif isinstance(node.type, ast.Name) and node.type.id in {
                "Exception",
                "BaseException",
            }:
                catch_violations.append(f"{rel}:{node.lineno} catch-all except {node.type.id}:")

            if py_file.is_relative_to(APP_DIR):
                for child in ast.walk(node):
                    if (
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Attribute)
                        and isinstance(child.func.value, ast.Name)
                        and child.func.value.id == "logger"
                        and child.func.attr in {"warning", "error"}
                    ):
                        has_exc_info = any(
                            kw.arg == "exc_info"
                            and not (isinstance(kw.value, ast.Constant) and kw.value.value is False)
                            for kw in child.keywords
                        )
                        if not has_exc_info:
                            msg = (
                                f"{rel}:{child.lineno} "
                                f"logger.{child.func.attr} missing exc_info=True"
                            )
                            log_violations.append(msg)

    assert catch_violations == []
    assert log_violations == []


_DRIVER_PACKAGES = frozenset({"sqlalchemy", "asyncpg", "beanie", "pymongo", "lazy_model", "redis"})
_DATABASE_DIR = APP_DIR / "database"
_EMAIL_DIR = APP_DIR / "email"
_ALLOWED_DRIVERS = {
    _DATABASE_DIR / "plugins" / "postgres": frozenset({"sqlalchemy", "asyncpg"}),
    _DATABASE_DIR / "plugins" / "mongodb": frozenset({"beanie", "pymongo", "lazy_model"}),
    _DATABASE_DIR / "buffer" / "redis_stage.py": frozenset({"redis"}),
}


def _imported_modules(tree: ast.AST) -> list[tuple[int, str]]:
    """List the line and name of every absolute import in a parsed file."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.lineno, node.module))
    return found


def test_ast_guard_database_drivers_stay_inside_their_plugin() -> None:
    """Only a plugin folder may import its driver; the app imports only backend.database."""
    violations: list[str] = []
    for py_file in (*web_sources(), CLI_FILE):
        rel = py_file.relative_to(PROJECT_ROOT).as_posix()
        allowed = next(
            (drivers for home, drivers in _ALLOWED_DRIVERS.items() if py_file.is_relative_to(home)),
            frozenset[str](),
        )
        inside_database = py_file.is_relative_to(_DATABASE_DIR)
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, module in _imported_modules(tree):
            root = module.split(".")[0]
            internal = module.startswith(("backend.database.plugins", "backend.database.buffer"))
            if (root in _DRIVER_PACKAGES and root not in allowed) or (
                internal and not inside_database
            ):
                violations.append(f"{rel}:{lineno} imports {module}")
    assert violations == []


def test_ast_guard_email_drivers_stay_inside_their_plugin() -> None:
    """Only isolated email plugins may import their drivers or concrete providers."""
    violations: list[str] = []
    outlook_home = _EMAIL_DIR / "plugins" / "outlook"
    smtp_home = _EMAIL_DIR / "plugins" / "smtp"
    outlook_drivers = frozenset({"win32com", "pythoncom", "pywintypes"})
    for py_file in (*APP_DIR.rglob("*.py"), CLI_FILE):
        rel = py_file.relative_to(PROJECT_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for lineno, module in _imported_modules(tree):
            root = module.split(".")[0]
            if root in outlook_drivers and not py_file.is_relative_to(outlook_home):
                violations.append(f"{rel}:{lineno} imports {module}")
            if root == "smtplib" and not py_file.is_relative_to(smtp_home):
                violations.append(f"{rel}:{lineno} imports {module}")
            if module.startswith("backend.email.plugins") and not py_file.is_relative_to(
                _EMAIL_DIR
            ):
                violations.append(f"{rel}:{lineno} imports {module}")
    assert violations == []


class _OutageStore(InMemoryCommittedStore):
    """Committed store double simulating an outage carrying sensitive internal error text."""

    INTERNAL_LEAK_TOKEN = "postgres://db_admin:SuperSecretDbPass99@internal-pg.corp.local:5432"

    async def read_committed_manifest(self) -> DrawManifest | None:
        """Fail with the sensitive outage text."""
        raise ManifestStorageError(self.INTERNAL_LEAK_TOKEN)

    async def write_committed_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        """Fail with the sensitive outage text."""
        _ = (manifest, expected_draw_id, expected_manifest_hash, allow_overwrite)
        raise ManifestStorageError(self.INTERNAL_LEAK_TOKEN)

    async def read_committed_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Fail with the sensitive outage text."""
        raise ManifestStorageError(self.INTERNAL_LEAK_TOKEN)

    async def write_committed_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Fail with the sensitive outage text."""
        _ = (participants, registration_open)
        raise ManifestStorageError(self.INTERNAL_LEAK_TOKEN)


async def test_failure_is_not_empty_503_on_outage_and_zero_str_exc_leaks() -> None:
    """Storage outages return 503 (never fake 200 OK empty state) and never leak str(exc)."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        admin_secret_path=GUARD_SECRET_PATH,
        admin_pin=SecretStr(GUARD_ADMIN_PIN),
        admin_mfa_secret=SecretStr(GUARD_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr("m" * 48),
        reveal_day_pairings_enabled=True,
    )
    fixed_ts = 1_765_500_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    outage_repo = InMemoryStagedRepository(_OutageStore(), max_retries=1)
    app = create_app(
        settings=settings,
        database=InMemoryDatabasePlugin(manifests=outage_repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    leak_markers = ("SuperSecretDbPass99", "internal-pg.corp.local", "db_admin")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        # 1) Public GET /api/ returns 503 and does NOT fake empty participants or 0 signups
        idx_resp = await client.get("/api/")
        assert idx_resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "temporarily unreachable" in idx_resp.json()["detail"].lower()
        assert "participants" not in idx_resp.json()
        for marker in leak_markers:
            assert marker not in idx_resp.text

        # 2) Public GET /api/register returns 503 and does NOT fake registered_count=0
        reg_resp = await client.get("/api/register")
        assert reg_resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert "temporarily unreachable" in reg_resp.json()["detail"].lower()
        assert "registered_count" not in reg_resp.json()
        for marker in leak_markers:
            assert marker not in reg_resp.text

        # 3) Authenticate as Admin and verify admin views & mutations return 503 with zero leaks
        totp_code = pyotp.TOTP(GUARD_MFA_SECRET).at(int(fixed_ts))
        login_resp = await client.post(
            f"{GUARD_SECRET_PATH}/api",
            data={"admin_pin": GUARD_ADMIN_PIN, "totp_code": totp_code},
        )
        assert login_resp.status_code == HTTPStatus.OK

        for admin_get_path in (
            f"{GUARD_SECRET_PATH}/api",
            f"{GUARD_SECRET_PATH}/api/setup",
            f"{GUARD_SECRET_PATH}/api/actions",
            f"{GUARD_SECRET_PATH}/api/pairings",
            f"{GUARD_SECRET_PATH}/download-unrevealed.xlsx",
            f"{GUARD_SECRET_PATH}/download-undispatched.xlsx",
            f"{GUARD_SECRET_PATH}/download-pairings.xlsx",
            f"{GUARD_SECRET_PATH}/download-registrations.xlsx",
        ):
            resp = await client.get(admin_get_path)
            assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
            assert "entries" not in resp.json()
            for marker in leak_markers:
                assert marker not in resp.text

        session = auth.sessions.active_session(client.cookies.get(ADMIN_SESSION_COOKIE_NAME))
        assert session is not None
        toggle_resp = await client.post(
            f"{GUARD_SECRET_PATH}/api/toggle-registration",
            data={
                "action": "close",
                "submission_id": session.issue(f"{GUARD_SECRET_PATH}/toggle-registration"),
            },
        )
        assert toggle_resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        for marker in leak_markers:
            assert marker not in toggle_resp.text

        init_reg_resp = await client.post(
            f"{GUARD_SECRET_PATH}/api/init-draw-from-registrations",
            data={
                "force_reinitialize": "true",
                "submission_id": session.issue(f"{GUARD_SECRET_PATH}/init-draw-from-registrations"),
            },
        )
        assert init_reg_resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        for marker in leak_markers:
            assert marker not in init_reg_resp.text

        reset_resp = await client.post(
            f"{GUARD_SECRET_PATH}/api/reset-status",
            data={
                "reset_scope": "all",
                "submission_id": session.issue(f"{GUARD_SECRET_PATH}/reset-status"),
            },
        )
        assert reset_resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        for marker in leak_markers:
            assert marker not in reset_resp.text

        # 4) Oversized multipart upload (> MAX_EXCEL_FILE_BYTES) rejected with 413
        oversized_payload = b"x" * (MAX_EXCEL_FILE_BYTES + 128)
        upload_413 = await client.post(
            f"{GUARD_SECRET_PATH}/api/init-draw",
            files={"excel_file": ("huge.csv", oversized_payload, "text/csv")},
            data={
                "sheet_name": "",
                "force_reinitialize": "true",
                "submission_id": session.issue(f"{GUARD_SECRET_PATH}/init-draw"),
            },
        )
        assert upload_413.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert "exceeds the maximum allowed size" in upload_413.json()["detail"]


async def test_spoof_safe_client_ip_and_webhook_ssrf_guards() -> None:
    """Verify X-Forwarded-For spoofing is ignored by default and SSRF webhook URLs fail closed."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        admin_secret_path=GUARD_SECRET_PATH,
        admin_pin=SecretStr(GUARD_ADMIN_PIN),
        admin_mfa_secret=SecretStr(GUARD_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr("m" * 48),
        trust_proxy_headers=False,
    )
    app = create_app(settings=settings, database=InMemoryDatabasePlugin())

    # 1) Rotating X-Forwarded-For on every request CANNOT bypass admin login rate limiting!
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        for idx in range(ADMIN_RATE_LIMIT_MAX_ATTEMPTS):
            r = await client.post(
                f"{GUARD_SECRET_PATH}/api",
                data={"admin_pin": "WrongPin", "totp_code": "000000"},
                headers={"X-Forwarded-For": f"198.51.100.{idx + 1}"},
            )
            assert r.status_code == HTTPStatus.UNAUTHORIZED

        blocked = await client.post(
            f"{GUARD_SECRET_PATH}/api",
            data={"admin_pin": "WrongPin", "totp_code": "000000"},
            headers={"X-Forwarded-For": "203.0.113.250"},
        )
        assert blocked.status_code == HTTPStatus.TOO_MANY_REQUESTS

    # 2) When trust_proxy_headers=True, rightmost valid IP hop wins over spoofed leftmost hop
    scope = {
        "type": "http",
        "headers": [(b"x-forwarded-for", b"1.2.3.4, not-an-ip, 203.0.113.42")],
        "client": ("10.0.0.5", 50000),
    }
    from starlette.requests import Request as StarletteRequest

    req = StarletteRequest(scope)
    assert extract_client_ip(req, trust_proxy_headers=False) == "10.0.0.5"
    assert extract_client_ip(req, trust_proxy_headers=True) == "203.0.113.42"

    # 3) Webhook SSRF validation blocks HTTP, localhost, internal hosts, private/metadata IPs & auth
    assert (
        validate_https_webhook_url("https://script.google.com/macros/s/abc123/exec")
        == "https://script.google.com/macros/s/abc123/exec"
    )
    for bad_webhook in (
        "http://script.google.com/macros/s/abc/exec",
        "https://localhost/webhook",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://vault.internal/api",
        "https://127.0.0.1/exec",
        "https://10.0.0.8/exec",
        "https://192.168.1.20/exec",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/exec",
        "https://user:secret@script.google.com/macros/s/abc/exec",
    ):
        with pytest.raises(ValueError, match=r"https://|Webhook URL"):
            validate_https_webhook_url(bad_webhook)
        with pytest.raises(ValidationError):
            AppSettings(google_script_webhook_url=bad_webhook)

    # 4) Redirect-based SSRF (302 from HTTPS host -> cloud metadata IP) is blocked by event hook!
    def malicious_redirect_handler(_request: httpx.Request) -> httpx.Response:
        """Answer every request with a redirect to the cloud metadata address."""
        return httpx.Response(
            302,
            headers={"Location": "https://169.254.169.254/latest/meta-data/"},
        )

    prepared = prepare_invite_pin_email(
        giver_name="johndoe",
        giver_email="johndoe@example.com",
        pin="AbCdEf12",
        settings=settings,
    )
    with pytest.raises(EmailConfigurationError, match="SSRF"):
        await dispatch_messages_via_google_script(
            [prepared],
            webhook_url="https://script.google.com/macros/s/abc123/exec",
            webhook_secret="valid-secret-12345678",
            transport=httpx.MockTransport(malicious_redirect_handler),
        )


async def test_zero_pii_written_to_logs_across_end_to_end_flows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ensure participant names, emails, addresses, phone numbers, and PINs never enter logs."""
    caplog.set_level(logging.DEBUG)
    master_key = "m" * 48
    settings = AppSettings(
        app_env=AppEnv.TEST,
        admin_secret_path=GUARD_SECRET_PATH,
        admin_pin=SecretStr(GUARD_ADMIN_PIN),
        admin_mfa_secret=SecretStr(GUARD_MFA_SECRET),
        admin_session_secret=SecretStr("s" * 48),
        master_encryption_key=SecretStr(master_key),
        reveal_day_pairings_enabled=True,
        deterministic_seed=404,
    )

    class TransientWriteErrorRepo(InMemoryStagedRepository):
        """Inject one transient reveal-write failure."""

        fail_next_reveal_write = False

        async def record_reveal(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
            """Fail once when armed, then record the reveal as usual."""
            if self.fail_next_reveal_write:
                self.fail_next_reveal_write = False
                msg = "Simulated transient storage timeout"
                raise ManifestStorageError(msg)
            return await super().record_reveal(giver_id, revealed_at_iso)

    repo = TransientWriteErrorRepo(InMemoryDriver().store, max_retries=1)
    fixed_ts = 1_765_510_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    app = create_app(
        settings=settings,
        database=InMemoryDatabasePlugin(manifests=repo),
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )

    pii_records = [
        {
            "name": "PiiGuardAlphaPerson",
            "email": "piiguard.alpha@example.com",
            "address": "742 Confidential Evergreen Apt 9Z",
            "phone": "9876501234",
            "interests": "Origami",
            "please_avoid": "Peanuts",
        },
        {
            "name": "PiiGuardBetaPerson",
            "email": "piiguard.beta@example.com",
            "address": "888 Private Maple Penthouse 4A",
            "phone": "9876505678",
            "interests": "Astronomy",
            "please_avoid": "Lavender",
        },
    ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        for person in pii_records:
            r = await client.post("/api/register", data=person)
            assert r.status_code == HTTPStatus.OK

        # Initialize draw via generate_verified_draw so we also know exact private PINs
        roster = await repo.fetch_registrations()
        bundle = generate_verified_draw(roster, settings, pbkdf2_iterations=1_000)
        await repo.initialize_manifest(bundle.manifest)

        # Trigger wrong PIN + transient reveal storage warning + valid reveal
        await client.post("/api/reveal", data={"giver_id": "p_001", "pin": "WrongPin99"})
        repo.fail_next_reveal_write = True
        ok_rev = await client.post(
            "/api/reveal",
            data={"giver_id": "p_001", "pin": bundle.pins_by_giver_id["p_001"]},
        )
        assert ok_rev.status_code == HTTPStatus.OK

        # Admin login + dashboard + pairings
        totp_code = pyotp.TOTP(GUARD_MFA_SECRET).at(int(fixed_ts))
        login_resp = await client.post(
            f"{GUARD_SECRET_PATH}/api",
            data={"admin_pin": GUARD_ADMIN_PIN, "totp_code": totp_code},
        )
        assert login_resp.status_code == HTTPStatus.OK
        dash_resp = await client.get(f"{GUARD_SECRET_PATH}/api")
        assert dash_resp.status_code == HTTPStatus.OK
        pairings_resp = await client.get(f"{GUARD_SECRET_PATH}/api/pairings")
        assert pairings_resp.status_code == HTTPStatus.OK

    forbidden_pii_tokens = [
        "PiiGuardAlphaPerson",
        "PiiGuardBetaPerson",
        "piiguard.alpha@example.com",
        "piiguard.beta@example.com",
        "742 Confidential Evergreen",
        "888 Private Maple",
        "9876501234",
        "9876505678",
        *bundle.pins_by_giver_id.values(),
    ]
    all_logged_text = "\n".join(
        f"{rec.getMessage()} {rec.exc_text or ''}" for rec in caplog.records
    )
    for sensitive in forbidden_pii_tokens:
        assert sensitive not in all_logged_text
