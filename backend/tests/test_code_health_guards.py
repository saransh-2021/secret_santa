"""Automated code-health, boundary-hardening, anti-SSRF, and zero-PII log guard tests."""

from __future__ import annotations

import argparse
import ast
import json
import logging
import shutil
import subprocess
from http import HTTPStatus
from typing import cast

import httpx
import pyotp
import pytest
from pydantic import SecretStr, ValidationError

import cli
from backend.api.participant import CheckInLink, Match
from backend.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SUBROUTE_ACTIONS_PAGE,
    ADMIN_SUBROUTE_ACTIVITY_PAGE,
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
    ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
    ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
    ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_EMAIL_PAGE,
    ADMIN_SUBROUTE_EMAIL_REVIEW,
    ADMIN_SUBROUTE_EVENTS,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_LOGOUT,
    ADMIN_SUBROUTE_PAIRING_EDITOR,
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_SETTINGS,
    ADMIN_SUBROUTE_SETUP_PAGE,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    CHECK_IN_SPECS,
    MAX_EXCEL_FILE_BYTES,
    ROUTE_CHECK_IN_EMAIL,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_DISPATCH_STATUS,
    ROUTE_FORGOT_PIN,
    ROUTE_INDEX,
    ROUTE_POSTAL_CODE,
    ROUTE_RECEIPT_EMAIL,
    ROUTE_RECEIPT_STATUS,
    ROUTE_RECOVER_PIN,
    ROUTE_REGISTER,
    ROUTE_RESEND_CHECK_IN,
    ROUTE_RESEND_DISPATCH,
    ROUTE_RESEND_RECEIPT,
    ROUTE_REVEAL,
    AppEnv,
    CheckInPurpose,
    CliInitDrawAction,
    CliMailAction,
    CliMailTransport,
    EmailCampaignKind,
    EmailDeliveryMode,
    EmailWorkerPlugin,
    OrganizerCommand,
    OrganizerTabKey,
    ParticipantStatus,
)
from backend.database import ManifestStorageError
from backend.database.repository import RelationalManifestRepository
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


def _run_node_json(script: str) -> dict[str, object]:
    """Execute a Node module script and decode its JSON object output."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable in this Python-only environment")
    completed = subprocess.run(  # noqa: S603
        [node, "--input-type=module", "-e", script],
        cwd=PROJECT_ROOT / "frontend",
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    payload = json.loads(completed.stdout)
    assert isinstance(payload, dict)
    return cast(dict[str, object], payload)


def _mapping(payload: dict[str, object], key: str) -> dict[str, str]:
    """Read one string-to-string object from decoded Node JSON."""
    value = payload[key]
    assert isinstance(value, dict)
    mapping = cast(dict[str, object], value)
    assert all(isinstance(item, str) for item in mapping.values())
    return cast(dict[str, str], mapping)


def _string_set(payload: dict[str, object], key: str) -> set[str]:
    """Read one JavaScript string array or string-valued object as a set."""
    value = payload[key]
    if isinstance(value, list):
        assert all(isinstance(item, str) for item in value)
        return set(cast(list[str], value))
    if isinstance(value, dict):
        mapping = cast(dict[str, object], value)
        assert all(isinstance(item, str) for item in mapping.values())
        return set(cast(dict[str, str], mapping).values())
    raise AssertionError(f"Node output {key!r} is not a string array or object")


def _camel_case_name(name: str) -> str:
    """Convert an enum-style name to the matching JavaScript property name."""
    words = name.lower().split("_")
    return words[0] + "".join(word[:1].upper() + word[1:] for word in words[1:])


def _assert_cross_runtime_set(
    contract: str,
    runtime_values: set[str],
    owner_values: set[str],
) -> None:
    """Report symmetric set mismatches between JavaScript and Python owners."""
    missing_in_runtime = owner_values - runtime_values
    extra_in_runtime = runtime_values - owner_values
    assert not missing_in_runtime, f"{contract} mismatch: missing={sorted(missing_in_runtime)}"
    assert not extra_in_runtime, f"{contract} mismatch: extra={sorted(extra_in_runtime)}"


def _ast_contains_call_name(node: ast.AST | None, names: set[str]) -> bool:
    """Return whether one AST subtree contains a call with one of the names."""
    if node is None:
        return False
    return any(
        isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id in names
        for child in ast.walk(node)
    )


def _ast_form_fields(relative_path: str, function_names: set[str]) -> set[str]:
    """Collect Form and File parameter names from named Python route functions."""
    tree = ast.parse((PROJECT_ROOT / relative_path).read_text(encoding="utf-8"))
    fields: set[str] = set()

    for node in ast.walk(tree):
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        if node.name not in function_names:
            continue

        regular_args = [*node.args.posonlyargs, *node.args.args]
        regular_defaults = [None] * (len(regular_args) - len(node.args.defaults)) + list(
            node.args.defaults
        )
        for argument, default in zip(regular_args, regular_defaults, strict=True):
            if (
                isinstance(default, ast.Call)
                and isinstance(default.func, ast.Name)
                and default.func.id in {"Form", "File"}
            ) or _ast_contains_call_name(argument.annotation, {"File"}):
                fields.add(argument.arg)
        for argument, default in zip(
            node.args.kwonlyargs,
            node.args.kw_defaults,
            strict=True,
        ):
            if (
                isinstance(default, ast.Call)
                and isinstance(default.func, ast.Name)
                and default.func.id in {"Form", "File"}
            ) or _ast_contains_call_name(argument.annotation, {"File"}):
                fields.add(argument.arg)

    return fields


def test_guard_cross_runtime_set_helper_detects_one_sided_mismatch() -> None:
    """Prove the shared set guard fails for an extra JavaScript-only value."""
    with pytest.raises(AssertionError, match="frontend-only"):
        _assert_cross_runtime_set(
            "falsifiable contract",
            {"PENDING", "frontend-only"},
            {"PENDING"},
        )


def _parser_option_choices(parser: argparse.ArgumentParser, option: str) -> set[str]:
    """Return normalized choices for one parser option."""
    action = next(action for action in parser._actions if option in action.option_strings)
    assert action.choices is not None
    return {str(choice) for choice in action.choices}


def test_cli_parser_matches_single_source_command_and_delivery_enums() -> None:
    """Guard CLI commands and delivery choices against their enum owners."""
    parser = cli.build_parser()
    subparsers = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    expected_commands = {command.value for command in OrganizerCommand}
    assert len(expected_commands) == 9
    _assert_cross_runtime_set("CLI commands", set(subparsers.choices), expected_commands)

    init_draw = subparsers.choices[OrganizerCommand.INIT_DRAW.value]
    _assert_cross_runtime_set(
        "init-draw action choices",
        _parser_option_choices(init_draw, "--action"),
        {action.value for action in CliInitDrawAction},
    )
    _assert_cross_runtime_set(
        "init-draw transport choices",
        _parser_option_choices(init_draw, "--via"),
        {transport.value for transport in CliMailTransport},
    )

    mail = subparsers.choices[OrganizerCommand.MAIL.value]
    _assert_cross_runtime_set(
        "mail campaign choices",
        _parser_option_choices(mail, "--kind"),
        {kind.value for kind in EmailCampaignKind},
    )
    _assert_cross_runtime_set(
        "mail action choices",
        _parser_option_choices(mail, "--action"),
        {action.value for action in CliMailAction},
    )
    _assert_cross_runtime_set(
        "mail transport choices",
        _parser_option_choices(mail, "--via"),
        {transport.value for transport in CliMailTransport},
    )

    worker = subparsers.choices[OrganizerCommand.WORKER.value]
    _assert_cross_runtime_set(
        "worker transport choices",
        _parser_option_choices(worker, "--via"),
        {plugin.value for plugin in EmailWorkerPlugin},
    )


def test_removed_cli_commands_and_flags_absent_from_active_code_and_compose() -> None:
    """Reject removed organizer command and delivery flag literals in active sources."""
    removed_literals = (
        "send-reminders",
        "send-dispatch-request",
        "send-dispatch-reminders",
        "send-receipt-request",
        "send-receipt-reminders",
        "send-unrevealed",
        "send-campaign",
        "retry-campaign",
        "process-email-requests",
        "watch-email-requests",
        "--outlook-drafts",
        "--outlook-send",
        "--smtp-send",
        "--draft-only",
        "--invites-dir",
        "--force-reinitialize",
        "load_pins_from_invite_dir",
    )
    active_sources = [CLI_FILE, PROJECT_ROOT / "compose.yaml"]
    active_sources.extend(
        py_file
        for py_file in APP_DIR.rglob("*.py")
        if not py_file.is_relative_to(APP_DIR / "tests")
        and py_file != APP_DIR / "models" / "domain.py"
    )

    violations = [
        f"{source.relative_to(PROJECT_ROOT).as_posix()}: {literal}"
        for source in active_sources
        for literal in removed_literals
        if literal in source.read_text(encoding="utf-8")
    ]
    assert violations == []


def test_participant_statuses_match_python_owner() -> None:
    """Guard JavaScript participant status keys and values against ParticipantStatus."""
    payload = _run_node_json(
        """
        const status = await import('./src/features/organizer/status.js')
        console.log(JSON.stringify({ participantStatus: status.participantStatus }))
        """
    )
    js_status = _mapping(payload, "participantStatus")
    owner_values = {status.value for status in ParticipantStatus}
    owner_keys = {_camel_case_name(status.name) for status in ParticipantStatus}
    _assert_cross_runtime_set(
        "participant status values",
        set(js_status.values()),
        owner_values,
    )
    _assert_cross_runtime_set("participant status keys", set(js_status), owner_keys)


def test_campaign_and_delivery_values_match_python_owners() -> None:
    """Guard campaign kinds and delivery modes across JavaScript and Python."""
    payload = _run_node_json(
        """
        const email = await import('./src/features/organizer/email/constants.js')
        console.log(JSON.stringify({
          emailCampaignKind: email.emailCampaignKind,
          emailDeliveryMode: email.emailDeliveryMode,
        }))
        """
    )
    js_kinds = _mapping(payload, "emailCampaignKind")
    js_modes = _mapping(payload, "emailDeliveryMode")
    kind_values = {kind.value for kind in EmailCampaignKind}
    kind_keys = {_camel_case_name(kind.name) for kind in EmailCampaignKind}
    mode_values = {mode.value for mode in EmailDeliveryMode}
    mode_keys = {_camel_case_name(mode.name) for mode in EmailDeliveryMode}
    _assert_cross_runtime_set("email campaign kind values", set(js_kinds.values()), kind_values)
    _assert_cross_runtime_set("email campaign kind keys", set(js_kinds), kind_keys)
    _assert_cross_runtime_set("email delivery mode values", set(js_modes.values()), mode_values)
    _assert_cross_runtime_set("email delivery mode keys", set(js_modes), mode_keys)


def test_check_in_contract_matches_python_specs_and_models() -> None:
    """Guard check-in purposes, routes, form fields, and response fields."""
    payload = _run_node_json(
        """
        const router = await import('./src/app/router.js')
        console.log(JSON.stringify({
          routes: router.routes,
          reads: router.reads,
          routeActions: router.actions,
          checkIns: router.checkIns,
        }))
        """
    )

    js_routes = _mapping(payload, "routes")
    expected_routes = {
        "home": ROUTE_INDEX,
        "register": ROUTE_REGISTER,
        "forgot": ROUTE_FORGOT_PIN,
        "resendCheckIn": ROUTE_RESEND_CHECK_IN,
        "resend": ROUTE_RESEND_DISPATCH,
        "resendReceipt": ROUTE_RESEND_RECEIPT,
        "dispatch": ROUTE_DISPATCH_EMAIL,
        "receipt": ROUTE_RECEIPT_EMAIL,
        "checkInEmail": ROUTE_CHECK_IN_EMAIL,
        "recover": ROUTE_RECOVER_PIN,
    }
    assert js_routes == expected_routes

    js_reads = _mapping(payload, "reads")
    assert js_reads == {"postalCode": ROUTE_POSTAL_CODE}
    js_actions = _mapping(payload, "routeActions")
    assert js_actions == {
        "reveal": ROUTE_REVEAL,
        "dispatchStatus": ROUTE_DISPATCH_STATUS,
        "receiptStatus": ROUTE_RECEIPT_STATUS,
    }

    js_check_ins = payload["checkIns"]
    assert isinstance(js_check_ins, dict)
    js_check_ins_mapping = cast(dict[str, object], js_check_ins)
    _assert_cross_runtime_set(
        "check-in purposes",
        set(js_check_ins_mapping),
        {purpose.value for purpose in CheckInPurpose},
    )

    match_fields = set(Match.model_fields)
    for purpose, spec in CHECK_IN_SPECS.items():
        js_spec = js_check_ins_mapping[purpose.value]
        assert isinstance(js_spec, dict)
        config = cast(dict[str, object], js_spec)

        expected_config = {
            "key": purpose.value,
            "path": spec.email_route,
            "resendPath": spec.resend_route,
            "action": spec.status_route,
            "tokenField": spec.token_form_field,
            "answerField": spec.answer_form_field,
            "responseField": spec.status_attr,
            "visibleField": f"{purpose.value}_visible",
            "requestField": spec.request_attr,
            "statusField": spec.status_attr,
        }
        for field, expected in expected_config.items():
            assert config[field] == expected, f"check-in {purpose.value} {field} mismatch"

        assert spec.status_attr in match_fields
        assert spec.request_attr in match_fields
        assert f"{purpose.value}_visible" in match_fields

    assert "purposes" in CheckInLink.model_fields

    route_form_fields = set().union(
        _ast_form_fields(
            "backend/routes/check_in_email.py",
            {"check_in_response"},
        ),
        _ast_form_fields("backend/routes/dispatch_email.py", {"email_response"}),
        _ast_form_fields(
            "backend/routes/pin_recovery.py",
            {"request_email", "show_pin"},
        ),
    )

    jsx_payload = _run_node_json(
        """
        import fs from 'node:fs'
        import { parse } from '@babel/parser'

        const files = [
          './src/features/dispatch/check-in.jsx',
          './src/features/recovery/recovery.jsx',
        ]
        const formFields = new Set()
        const objectKeys = new Set()

        function literals(node) {
          if (!node || typeof node !== 'object') return []
          if (node.type === 'StringLiteral') return [node.value]
          const found = []
          for (const [key, value] of Object.entries(node)) {
            if (key === 'loc' || key === 'start' || key === 'end') continue
            if (Array.isArray(value)) {
              for (const child of value) found.push(...literals(child))
            } else {
              found.push(...literals(value))
            }
          }
          return found
        }

        function collectMatchObjectKeys(node) {
          if (!node || typeof node !== 'object') return
          if (node.type === 'ObjectExpression') {
            for (const property of node.properties) {
              if (property?.key?.type === 'Identifier') objectKeys.add(property.key.name)
              if (property?.key?.type === 'StringLiteral') objectKeys.add(property.key.value)
            }
          }
          for (const [key, value] of Object.entries(node)) {
            if (key === 'loc' || key === 'start' || key === 'end') continue
            if (Array.isArray(value)) {
              for (const child of value) collectMatchObjectKeys(child)
            } else {
              collectMatchObjectKeys(value)
            }
          }
        }

        function walk(node) {
          if (!node || typeof node !== 'object') return
          if (node.type === 'CallExpression') {
            const method = node.callee?.property?.name
            if ((method === 'set' || method === 'append') && node.arguments[0]) {
              for (const value of literals(node.arguments[0])) formFields.add(value)
            }
          }
          if (node.type === 'JSXAttribute' && node.name?.name === 'name') {
            if (node.value?.type === 'StringLiteral') formFields.add(node.value.value)
          }
          if (
            node.type === 'FunctionDeclaration' &&
            node.id?.name === 'buildCombinedCheckInMatch'
          ) {
            collectMatchObjectKeys(node.body)
          }
          for (const [key, value] of Object.entries(node)) {
            if (key === 'loc' || key === 'start' || key === 'end') continue
            if (Array.isArray(value)) {
              for (const child of value) walk(child)
            } else {
              walk(value)
            }
          }
        }

        for (const file of files) {
          const source = fs.readFileSync(file, 'utf8')
          const ast = parse(source, { sourceType: 'module', plugins: ['jsx'] })
          walk(ast)
        }

        console.log(JSON.stringify({
          formFields: [...formFields],
          objectKeys: [...objectKeys],
        }))
        """
    )

    js_form_fields = _string_set(jsx_payload, "formFields")
    backend_common_form_fields = route_form_fields - {"giver_id", "pin", "dispatch_token"}
    _assert_cross_runtime_set(
        "check-in form fields",
        js_form_fields,
        backend_common_form_fields,
    )

    js_object_keys = _string_set(jsx_payload, "objectKeys")
    expected_match_fields = {
        "dispatched",
        "dispatch_request",
        "dispatch_visible",
        "received",
        "receipt_request",
        "receipt_visible",
    }
    _assert_cross_runtime_set(
        "check-in response and status fields",
        js_object_keys,
        expected_match_fields,
    )


def test_organizer_pages_tabs_actions_and_exports_match_python_owners() -> None:
    """Guard organizer page names, subroutes, actions, and exports."""
    payload = _run_node_json(
        """
        const organizer = await import('./src/features/organizer/routes.js')
        console.log(JSON.stringify({
          pages: organizer.pages,
          tabContracts: Object.fromEntries(
            organizer.organizerTabs.map((tab) => [tab.tab, tab.path]),
          ),
          actions: organizer.actions,
          exportsByKind: organizer.exportsByKind,
          streams: organizer.streams,
        }))
        """
    )

    assert _mapping(payload, "pages") == {
        "overview": "",
        "activity": ADMIN_SUBROUTE_ACTIVITY_PAGE,
        "setup": ADMIN_SUBROUTE_SETUP_PAGE,
        "email": ADMIN_SUBROUTE_EMAIL_PAGE,
        "actions": ADMIN_SUBROUTE_ACTIONS_PAGE,
        "settings": ADMIN_SUBROUTE_SETTINGS,
        "board": ADMIN_SUBROUTE_PAIRINGS_PAGE,
        "editor": ADMIN_SUBROUTE_PAIRING_EDITOR,
    }

    tab_contracts = _mapping(payload, "tabContracts")
    assert tab_contracts == {
        "overview": "",
        "activity": ADMIN_SUBROUTE_ACTIVITY_PAGE,
        "setup": ADMIN_SUBROUTE_SETUP_PAGE,
        "email": ADMIN_SUBROUTE_EMAIL_PAGE,
        "actions": ADMIN_SUBROUTE_ACTIONS_PAGE,
        "settings": ADMIN_SUBROUTE_SETTINGS,
        "pairings": ADMIN_SUBROUTE_PAIRINGS_PAGE,
        "pairing-editor": ADMIN_SUBROUTE_PAIRING_EDITOR,
    }
    _assert_cross_runtime_set(
        "organizer tab keys",
        set(tab_contracts),
        {tab.value for tab in OrganizerTabKey},
    )

    assert _mapping(payload, "actions") == {
        "logout": ADMIN_SUBROUTE_LOGOUT,
        "toggle": ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
        "fromRoster": ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
        "upload": ADMIN_SUBROUTE_INIT_DRAW,
        "email": ADMIN_SUBROUTE_EMAIL_ACTION,
        "review": ADMIN_SUBROUTE_EMAIL_REVIEW,
        "manual": ADMIN_SUBROUTE_CONFIRM_FALLBACK,
        "reset": ADMIN_SUBROUTE_RESET_STATUS,
        "checkInStatus": ADMIN_SUBROUTE_CHECK_IN_STATUS,
        "settings": ADMIN_SUBROUTE_SETTINGS,
    }
    assert _mapping(payload, "exportsByKind") == {
        "template": ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
        "registrations": ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
        "pending": ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
        "dispatch": ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
        "receipt": ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED,
        "board": ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    }
    assert _mapping(payload, "streams") == {"events": ADMIN_SUBROUTE_EVENTS}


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


_DRIVER_PACKAGES = frozenset({"sqlalchemy", "asyncpg", "beanie", "pymongo", "lazy_model"})
_DATABASE_DIR = APP_DIR / "database"
_EMAIL_DIR = APP_DIR / "email"
_ALLOWED_DRIVERS = {
    _DATABASE_DIR / "plugins" / "postgres": frozenset({"sqlalchemy", "asyncpg"}),
    _DATABASE_DIR / "plugins" / "mongodb": frozenset({"beanie", "pymongo", "lazy_model"}),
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
            internal = module.startswith("backend.database.plugins")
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

    async def read_active_draw(self) -> DrawManifest | None:
        """Fail the focused draw read with sensitive internal text."""
        raise ManifestStorageError(self.INTERNAL_LEAK_TOKEN)

    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Fail the focused signup read with sensitive internal text."""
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
    )
    fixed_ts = 1_765_500_000.0
    auth = AdminAuthenticator(settings=settings, clock=lambda: fixed_ts)
    outage_repo = RelationalManifestRepository(_OutageStore())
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
            f"{GUARD_SECRET_PATH}/api/email",
            f"{GUARD_SECRET_PATH}/api/actions",
            f"{GUARD_SECRET_PATH}/api/pairings",
            f"{GUARD_SECRET_PATH}/api/events",
            f"{GUARD_SECRET_PATH}/download-unrevealed.xlsx",
            f"{GUARD_SECRET_PATH}/download-undispatched.xlsx",
            f"{GUARD_SECRET_PATH}/download-unreceived.xlsx",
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
        deterministic_seed=404,
    )

    class TransientWriteErrorRepo(RelationalManifestRepository):
        """Inject one transient reveal-write failure."""

        fail_next_reveal_write = False

        async def record_reveal(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
            """Fail once when armed, then record the reveal as usual."""
            if self.fail_next_reveal_write:
                self.fail_next_reveal_write = False
                msg = "Simulated transient storage timeout"
                raise ManifestStorageError(msg)
            return await super().record_reveal(giver_id, revealed_at_iso)

    repo = TransientWriteErrorRepo(InMemoryDriver().store)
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
            "phone": "+91 98765 01234",
            "interests": "Origami",
            "please_avoid": "Peanuts",
        },
        {
            "name": "PiiGuardBetaPerson",
            "email": "piiguard.beta@example.com",
            "address": "888 Private Maple Penthouse 4A",
            "phone": "+91 98765 05678",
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
