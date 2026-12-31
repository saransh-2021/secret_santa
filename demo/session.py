"""Session lifecycle and extension hooks for one disposable demo process."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict, cast

import pyotp
from fastapi import APIRouter, FastAPI

from backend.constants import PBKDF2_ITERATIONS, TOTP_INTERVAL_SECONDS
from backend.main import create_app
from backend.models.domain import DrawManifest
from backend.security.mfa import AdminAuthenticator
from backend.services.keep_alive import SelfPingKeepAliveService
from demo.database import DemoDatabase, build_demo_database
from demo.email import DemoEmailPlugin, DemoMailController
from demo.portal import PortalAssets, discover_portal_root, load_portal_assets
from demo.scenarios import (
    DEFAULT_SCENARIO,
    ScenarioCatalog,
    get_scenario,
    list_scenarios,
)
from demo.scenarios.contract import (
    ParticipantPass,
    ScenarioPayload,
    ScenarioSpec,
    SeedContext,
    shared_roster,
)
from demo.settings import DemoSettings, build_demo_settings


class OrganizerPass(TypedDict):
    """Organizer credentials for the current disposable session."""

    username: str
    pin: str
    totp: str
    seconds_remaining: int


class SessionPayload(TypedDict):
    """Zero-spoiler values shown on the demo control page."""

    csrf_token: str
    draw_id: str | None
    scenario: ScenarioPayload
    scenarios: list[ScenarioPayload]
    participant_passes: list[ParticipantPass]
    email_count: int
    scenario_action_path: str
    organizer: OrganizerPass


@dataclass(frozen=True, slots=True)
class DemoHelperCard:
    """One trusted feature-branch helper card rendered on the local control page."""

    title: str
    body: str


@dataclass(frozen=True, slots=True)
class SessionHooks:
    """Provide optional routes, helper cards and mail hooks for one demo session."""

    create_app_kwargs: Mapping[str, object] = field(default_factory=dict)
    routers: tuple[APIRouter, ...] = ()
    cards: tuple[DemoHelperCard, ...] = ()
    mail: DemoMailController | None = None


class DemoSessionPreparationError(RuntimeError):
    """The replacement demo could not be prepared; the active session is unchanged."""


class DemoSession:
    """Own the settings, in-memory database and backend app for one demo session."""

    def __init__(
        self,
        *,
        settings: DemoSettings,
        portal: PortalAssets,
        database: DemoDatabase,
        hooks: SessionHooks,
        scenario: ScenarioSpec,
        scenario_catalog: ScenarioCatalog,
        pbkdf2_iterations: int,
        csrf_token: str,
    ) -> None:
        """Compose one session without starting background work."""
        self.settings = settings
        self.portal = portal
        self.database = database
        self.hooks = hooks
        if hooks.mail is None:
            raise ValueError("The demo mail controller hook is required.")
        self.scenario = scenario
        self.scenario_catalog = scenario_catalog
        self.pbkdf2_iterations = pbkdf2_iterations
        self.csrf_token = csrf_token
        self.seed_context = SeedContext(
            settings=settings,
            database=database,
            participants=shared_roster(),
            today=datetime.now(UTC).date(),
            pbkdf2_iterations=pbkdf2_iterations,
            extra={"email": hooks.mail.email, "mail": hooks.mail},
        )
        self._seeded = False
        self._participant_pass_key: str | None = None
        self._participant_pass_cache: tuple[ParticipantPass, ...] = ()
        self._participant_pass_lock = asyncio.Lock()
        self.authenticator = AdminAuthenticator(settings=settings)
        keep_alive = SelfPingKeepAliveService(ping_url=None)
        app_factory = cast(Callable[..., FastAPI], create_app)
        app_kwargs = dict(hooks.create_app_kwargs)
        app_kwargs["email"] = None
        self.backend_app = app_factory(
            settings=settings,
            database=database,
            admin_authenticator=self.authenticator,
            keep_alive_service=keep_alive,
            pbkdf2_iterations=pbkdf2_iterations,
            **app_kwargs,
        )
        self.hook_app = FastAPI(
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )
        for router in self.hooks.routers:
            self.hook_app.include_router(router)

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        """Start backend and queue worker, seed once, and stop both on exit."""
        async with self.backend_app.router.lifespan_context(self.backend_app):
            if not self._seeded:
                try:
                    await self.scenario.seed(self.seed_context)
                except (KeyError, RuntimeError, TypeError, ValueError) as exc:
                    raise DemoSessionPreparationError(
                        "The selected demo starting point could not be prepared."
                    ) from exc
                self._seeded = True
            mail = self.hooks.mail
            assert mail is not None
            await mail.start()
            try:
                yield
            finally:
                await mail.stop()

    def scenario_action_path(self) -> str:
        """Resolve one scenario action against public, demo or organizer routes."""
        path = self.scenario.action.path
        if path.startswith("/__demo/") or path in self.portal.public_routes:
            return path
        organizer_path = self.settings.admin_secret_path + path
        if organizer_path in self.portal.organizer_routes:
            return organizer_path
        raise ValueError(f"Scenario action path is unavailable: {path}")

    async def participant_passes(self) -> list[ParticipantPass]:
        """Decrypt PIN vaults once per immutable manifest and copy the cached passes."""
        manifest = await self.database.manifests.fetch_manifest()
        return await self._participant_passes_for(manifest)

    async def _participant_passes_for(
        self,
        manifest: DrawManifest | None,
    ) -> list[ParticipantPass]:
        """Return cached passes for one manifest, rechecking its hash inside the lock."""
        if manifest is None:
            self._participant_pass_key = None
            self._participant_pass_cache = ()
            return []
        manifest_key = manifest.manifest_hash
        if manifest_key == self._participant_pass_key:
            return [participant.copy() for participant in self._participant_pass_cache]

        async with self._participant_pass_lock:
            current = await self.database.manifests.fetch_manifest()
            if current is None:
                self._participant_pass_key = None
                self._participant_pass_cache = ()
                return []
            current_key = current.manifest_hash
            if current_key != self._participant_pass_key:
                passes = await self.seed_context.participant_passes(current)
                self._participant_pass_key = current_key
                self._participant_pass_cache = tuple(passes)
            return [participant.copy() for participant in self._participant_pass_cache]

    async def helper_payload(self) -> SessionPayload:
        """Return zero-spoiler session data after one automatic worker pass when enabled."""
        now = int(time.time())
        totp = pyotp.TOTP(self.settings.admin_mfa_secret.get_secret_value())
        manifest = await self.database.manifests.fetch_manifest()
        mail = self.hooks.mail
        if mail is not None and mail.auto_process:
            await mail.process_automatic_once()
        return {
            "csrf_token": self.csrf_token,
            "draw_id": manifest.draw_id if manifest else None,
            "scenario": self.scenario.to_payload(),
            "scenarios": [
                scenario.to_payload() for scenario in list_scenarios(self.scenario_catalog)
            ],
            "participant_passes": await self._participant_passes_for(manifest),
            "email_count": mail.message_count if mail is not None else 0,
            "scenario_action_path": self.scenario_action_path(),
            "organizer": {
                "username": self.settings.admin_username,
                "pin": self.settings.admin_pin.get_secret_value(),
                "totp": totp.at(now),
                "seconds_remaining": TOTP_INTERVAL_SECONDS - (now % TOTP_INTERVAL_SECONDS),
            },
        }


def build_demo_session(
    *,
    port: int,
    portal_root: Path | None = None,
    scenario_id: str = DEFAULT_SCENARIO,
    scenario_catalog: ScenarioCatalog = ScenarioCatalog.CLIENT,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    hooks: SessionHooks | None = None,
) -> DemoSession:
    """Create the complete local session without touching ambient configuration."""
    settings = build_demo_settings(port=port)
    root = discover_portal_root() if portal_root is None else portal_root
    portal = load_portal_assets(root, admin_root=settings.admin_secret_path)
    database = build_demo_database(settings, pbkdf2_iterations=pbkdf2_iterations)
    scenario = get_scenario(scenario_id, scenario_catalog)
    email = DemoEmailPlugin(
        settings.portal_base_url,
        scenario_title=scenario.title,
        inbox_mode=scenario.inbox_mode,
        inbox_categories=scenario.inbox_categories,
    )
    csrf_token = secrets.token_urlsafe(32)
    mail = DemoMailController(
        settings,
        database=database,
        email=email,
        csrf_token=csrf_token,
        auto_process=scenario.auto_process,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    base_hooks = hooks or SessionHooks()
    composed_hooks = SessionHooks(
        create_app_kwargs=base_hooks.create_app_kwargs,
        routers=(mail.build_router(), *base_hooks.routers),
        cards=base_hooks.cards,
        mail=mail,
    )
    return DemoSession(
        settings=settings,
        portal=portal,
        database=database,
        hooks=composed_hooks,
        scenario=scenario,
        scenario_catalog=scenario_catalog,
        pbkdf2_iterations=pbkdf2_iterations,
        csrf_token=csrf_token,
    )
