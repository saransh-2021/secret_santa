"""Session lifecycle and extension hooks for one disposable demo process."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict, cast

import pyotp
from fastapi import APIRouter, FastAPI

from backend.constants import PBKDF2_ITERATIONS, TOTP_INTERVAL_SECONDS
from backend.main import create_app
from backend.models.domain import ParticipantInput
from backend.security.crypto import decrypt_participant_pin
from backend.security.mfa import AdminAuthenticator
from backend.services.keep_alive import SelfPingKeepAliveService
from backend.services.matcher import generate_verified_draw
from demo.database import DemoStagedDatabase, build_demo_database
from demo.portal import PortalAssets, discover_portal_root, load_portal_assets
from demo.settings import DemoSettings, build_demo_settings


class ParticipantPass(TypedDict):
    """One participant's identity and decrypted private PIN, never a pairing."""

    giver_id: str
    name: str
    pin: str


class OrganizerPass(TypedDict):
    """Organizer credentials for the current disposable session."""

    pin: str
    totp: str
    seconds_remaining: int


class SessionPayload(TypedDict):
    """Zero-spoiler values shown on the demo control page."""

    participant_passes: list[ParticipantPass]
    organizer: OrganizerPass


@dataclass(frozen=True, slots=True)
class SessionHooks:
    """Additive extension points for feature branches; core plumbing stays unchanged."""

    create_app_kwargs: Mapping[str, object] = field(default_factory=dict)
    routers: tuple[APIRouter, ...] = ()


class DemoSession:
    """Own the settings, encrypted database and real backend for one process."""

    def __init__(
        self,
        *,
        settings: DemoSettings,
        portal: PortalAssets,
        database: DemoStagedDatabase,
        hooks: SessionHooks,
        pbkdf2_iterations: int,
    ) -> None:
        """Compose one session without starting background work."""
        self.settings = settings
        self.portal = portal
        self.database = database
        self.hooks = hooks
        self.pbkdf2_iterations = pbkdf2_iterations
        self.authenticator = AdminAuthenticator(settings=settings)
        keep_alive = SelfPingKeepAliveService(ping_url=None)
        app_factory = cast(Callable[..., FastAPI], create_app)
        self.backend_app = app_factory(
            settings=settings,
            database=database,
            admin_authenticator=self.authenticator,
            keep_alive_service=keep_alive,
            pbkdf2_iterations=pbkdf2_iterations,
            **hooks.create_app_kwargs,
        )

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        """Start the production backend, seed once if needed, then drain it on exit."""
        async with self.backend_app.router.lifespan_context(self.backend_app):
            if await self.database.manifests.fetch_manifest() is None:
                bundle = generate_verified_draw(
                    _default_roster(),
                    self.settings,
                    pbkdf2_iterations=self.pbkdf2_iterations,
                )
                await self.database.manifests.initialize_manifest(bundle.manifest)
            yield

    async def participant_passes(self) -> list[ParticipantPass]:
        """Decrypt only PIN vault blobs and never inspect any pairing ciphertext."""
        manifest = await self.database.manifests.fetch_manifest()
        if manifest is None:
            raise RuntimeError("The demo draw is not initialized.")
        master_key = self.settings.master_encryption_key.get_secret_value()

        async def decrypt(entry_index: int) -> ParticipantPass:
            entry = manifest.entries[entry_index]
            if entry.pin_encrypted_blob is None:
                raise RuntimeError("The demo participant PIN vault is unavailable.")
            pin = await asyncio.to_thread(
                decrypt_participant_pin,
                entry.pin_encrypted_blob,
                master_key,
                draw_id=manifest.draw_id,
                giver_id=entry.giver_id,
                iterations=self.pbkdf2_iterations,
            )
            return {"giver_id": entry.giver_id, "name": entry.giver_name, "pin": pin}

        return list(
            await asyncio.gather(*(decrypt(index) for index in range(len(manifest.entries))))
        )

    async def helper_payload(self) -> SessionPayload:
        """Return current zero-spoiler participant passes and organizer sign-in material."""
        now = int(time.time())
        totp = pyotp.TOTP(self.settings.admin_mfa_secret.get_secret_value())
        return {
            "participant_passes": await self.participant_passes(),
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
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    hooks: SessionHooks | None = None,
) -> DemoSession:
    """Create the complete local session without touching ambient configuration."""
    settings = build_demo_settings(port=port)
    root = discover_portal_root() if portal_root is None else portal_root
    portal = load_portal_assets(root, admin_root=settings.admin_secret_path)
    database = build_demo_database(settings, pbkdf2_iterations=pbkdf2_iterations)
    return DemoSession(
        settings=settings,
        portal=portal,
        database=database,
        hooks=hooks or SessionHooks(),
        pbkdf2_iterations=pbkdf2_iterations,
    )


def _default_roster() -> tuple[ParticipantInput, ...]:
    """Build one fictional six-person roster for the default ready-to-unwrap draw."""
    return tuple(
        ParticipantInput(
            giver_id=f"p_{index:03d}",
            name=f"Participant {index}",
            email=f"johndoe{index}@example.com",
            address=f"{100 + index} Example Street",
            phone="",
            interests=("Books" if index % 2 else "Music"),
            please_avoid="",
        )
        for index in range(1, 7)
    )
