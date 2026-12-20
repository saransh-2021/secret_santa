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
from demo.email import DemoEmailPlugin
from demo.portal import PortalAssets, discover_portal_root, load_portal_assets
from demo.scenarios import DEFAULT_SCENARIO, get_scenario, list_scenarios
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
    organizer: OrganizerPass


@dataclass(frozen=True, slots=True)
class DemoHelperCard:
    """One trusted feature-branch helper card rendered on the local control page."""

    title: str
    body: str


@dataclass(frozen=True, slots=True)
class SessionHooks:
    """Additive extension points for feature branches; core plumbing stays unchanged."""

    create_app_kwargs: Mapping[str, object] = field(default_factory=dict)
    routers: tuple[APIRouter, ...] = ()
    cards: tuple[DemoHelperCard, ...] = ()


class DemoSessionPreparationError(RuntimeError):
    """The replacement demo could not be prepared; the active session is unchanged."""


class DemoSession:
    """Own the settings, encrypted database and real backend for one process."""

    def __init__(
        self,
        *,
        settings: DemoSettings,
        portal: PortalAssets,
        database: DemoDatabase,
        email: DemoEmailPlugin,
        hooks: SessionHooks,
        scenario: ScenarioSpec,
        pbkdf2_iterations: int,
    ) -> None:
        """Compose one session without starting background work."""
        self.settings = settings
        self.portal = portal
        self.database = database
        self.email = email
        self.hooks = hooks
        self.scenario = scenario
        self.pbkdf2_iterations = pbkdf2_iterations
        self.csrf_token = secrets.token_urlsafe(32)
        self.seed_context = SeedContext(
            settings=settings,
            database=database,
            participants=shared_roster(),
            today=datetime.now(UTC).date(),
            pbkdf2_iterations=pbkdf2_iterations,
            extra={"email": email},
        )
        self._seeded = False
        self._participant_pass_key: str | None = None
        self._participant_pass_cache: tuple[ParticipantPass, ...] = ()
        self._participant_pass_lock = asyncio.Lock()
        self.authenticator = AdminAuthenticator(settings=settings)
        keep_alive = SelfPingKeepAliveService(ping_url=None)
        app_factory = cast(Callable[..., FastAPI], create_app)
        app_kwargs = dict(hooks.create_app_kwargs)
        app_kwargs.setdefault("email", email)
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
        """Start the production backend, seed the selected scenario once, then drain it."""
        async with self.backend_app.router.lifespan_context(self.backend_app):
            if not self._seeded:
                try:
                    await self.scenario.seed(self.seed_context)
                except (KeyError, RuntimeError, TypeError, ValueError) as exc:
                    raise DemoSessionPreparationError(
                        "The selected demo starting point could not be prepared."
                    ) from exc
                self._seeded = True
            yield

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
        """Return current zero-spoiler participant passes and organizer sign-in material."""
        now = int(time.time())
        totp = pyotp.TOTP(self.settings.admin_mfa_secret.get_secret_value())
        manifest = await self.database.manifests.fetch_manifest()
        return {
            "csrf_token": self.csrf_token,
            "draw_id": manifest.draw_id if manifest else None,
            "scenario": self.scenario.to_payload(),
            "scenarios": [scenario.to_payload() for scenario in list_scenarios()],
            "participant_passes": await self._participant_passes_for(manifest),
            "email_count": self.email.message_count,
            "organizer": {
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
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    hooks: SessionHooks | None = None,
) -> DemoSession:
    """Create the complete local session without touching ambient configuration."""
    settings = build_demo_settings(port=port)
    root = discover_portal_root() if portal_root is None else portal_root
    portal = load_portal_assets(root, admin_root=settings.admin_secret_path)
    database = build_demo_database(settings, pbkdf2_iterations=pbkdf2_iterations)
    scenario = get_scenario(scenario_id)
    email = DemoEmailPlugin(
        settings.portal_base_url,
        scenario_title=scenario.title,
        inbox_mode=scenario.inbox_mode,
        inbox_categories=scenario.inbox_categories,
    )
    base_hooks = hooks or SessionHooks()
    composed_hooks = SessionHooks(
        create_app_kwargs=base_hooks.create_app_kwargs,
        routers=(email.build_router(), *base_hooks.routers),
        cards=base_hooks.cards,
    )
    return DemoSession(
        settings=settings,
        portal=portal,
        database=database,
        email=email,
        hooks=composed_hooks,
        scenario=scenario,
        pbkdf2_iterations=pbkdf2_iterations,
    )
