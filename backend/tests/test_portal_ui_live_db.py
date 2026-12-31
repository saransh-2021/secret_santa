"""Portal UI integration coverage across live and offline relational drivers."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from PIL import Image

from backend.constants import (
    API_PREFIX,
    DRAWS_TABLE,
    PARTICIPANTS_TABLE,
    ROUTE_CHECK_IN_EMAIL,
    ROUTE_THANK_YOU_IMAGE,
    ROUTE_THANK_YOU_VIEW,
    SETTINGS_TABLE,
    CheckInPurpose,
    DispatchAnswer,
)
from backend.database import DatabaseDriver, RelationalDatabase
from backend.database.plugins.mongodb.models import (
    DrawDocument,
    EnvironmentDocument,
    ParticipantDocument,
    ParticipantDocumentId,
    ThankYouDocument,
    ThankYouDocumentId,
)
from backend.database.plugins.mongodb.repository import MongoDriver
from backend.database.plugins.postgres.repository import PostgresDriver
from backend.database.relational import draw_row, participant_row, settings_rows, thank_you_row
from backend.main import create_app
from backend.models.domain import DrawManifest, EnvironmentSettings
from backend.security.check_in_email import create_check_in_update_link
from backend.security.thank_you import encrypt_thank_you_content
from backend.services.thank_you_images import normalize_thank_you_images
from backend.settings import AppSettings
from backend.tests.database.conftest import (
    DRIVER_KINDS,
    TEST_SANDBOX_PREFIX_ENV,
    sandboxed_driver,
)
from backend.tests.fakes import make_relational_repository
from backend.tests.test_public_routes import API_HEADERS, _setup_draw
from backend.tests.test_thank_you_flow import _santa_for_recipient


@pytest.fixture(params=DRIVER_KINDS)
async def driver(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> AsyncIterator[DatabaseDriver]:
    """Open one portal storage driver and close it after the test."""
    async with sandboxed_driver(request.param, tmp_path) as built:
        await built.open()
        try:
            yield built
        finally:
            await built.close()


def _png() -> bytes:
    """Build one small PNG for the positive receipt route."""
    output = BytesIO()
    Image.new("RGB", (20, 12), (12, 90, 130)).save(output, format="PNG")
    return output.getvalue()


def _assert_exchange_stages(payload: dict[str, object]) -> None:
    """Verify the stable five-stage portal projection shape."""
    stages = payload["exchange_stages"]
    assert isinstance(stages, list)
    assert len(stages) == 5
    assert all(set(stage) == {"stage", "label", "state"} for stage in stages)


async def _seed_standalone_mongo_draw(
    driver: MongoDriver,
    settings: AppSettings,
    manifest: DrawManifest,
) -> None:
    """Seed one draw directly on standalone MongoDB servers without replica-set sessions."""
    env_settings = EnvironmentSettings.from_app_settings(settings).model_copy(
        update={"active_draw_id": manifest.draw_id, "registration_open": False}
    )
    for row in settings_rows(env_settings, 1):
        doc = EnvironmentDocument(id=row["key"], value=row["value"], updated_at=row["updated_at"])
        await driver._database[SETTINGS_TABLE].replace_one(
            {"_id": doc.id}, doc.model_dump(by_alias=True), upsert=True
        )
    draw_values = draw_row(manifest)
    draw_doc = DrawDocument(id=draw_values.pop("draw_id"), **draw_values)
    await driver._database[DRAWS_TABLE].insert_one(draw_doc.model_dump(by_alias=True))
    for entry in manifest.entries:
        values = participant_row(manifest.draw_id, entry)
        participant_doc = ParticipantDocument(
            id=ParticipantDocumentId(draw_id=values["draw_id"], giver_id=values["giver_id"]),
            **values,
        )
        await driver._database[PARTICIPANTS_TABLE].insert_one(
            participant_doc.model_dump(by_alias=True)
        )


async def test_portal_ui_relational_routes_live_and_offline(
    driver: DatabaseDriver,
    tmp_path: Path,
) -> None:
    """Exercise portal and reveal projection across every configured driver."""
    settings, _memory_repository, bundle, _memory_driver = await _setup_draw(tmp_path)

    if isinstance(driver, PostgresDriver) and driver._engine.dialect.name == "postgresql":
        translate_map = driver._engine.get_execution_options()["schema_translate_map"]
        sandbox_schema = str(translate_map[None])
        if os.environ.get(TEST_SANDBOX_PREFIX_ENV) == "ss_portal_ui_":
            assert sandbox_schema.startswith("ss_portal_ui_")
            assert sandbox_schema != "public"

    standalone_live_mongo = False
    if isinstance(driver, MongoDriver) and hasattr(driver._database.client, "start_session"):
        hello = await driver._database.command({"hello": 1})
        standalone_live_mongo = not bool(hello.get("setName"))

    repository = make_relational_repository(driver.committed_store)
    if standalone_live_mongo and isinstance(driver, MongoDriver):
        await _seed_standalone_mongo_draw(driver, settings, bundle.manifest)
    else:
        await repository.initialize_manifest(bundle.manifest)
    database = RelationalDatabase(driver, repository)

    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        portal = await client.get(API_PREFIX + "/")
        assert portal.status_code == HTTPStatus.OK
        portal_payload = portal.json()
        _assert_exchange_stages(portal_payload)

        giver_id = "p_001"
        reveal = await client.post(
            API_PREFIX + "/reveal",
            data={
                "giver_id": giver_id,
                "pin": bundle.pins_by_giver_id[giver_id],
            },
        )
        assert reveal.status_code == HTTPStatus.OK
        reveal_payload = reveal.json()
        _assert_exchange_stages(reveal_payload)
        assert reveal_payload["thank_you_available"] is False

        if standalone_live_mongo and isinstance(driver, MongoDriver):
            now_iso = datetime.now(UTC).isoformat()
            normalized = await normalize_thank_you_images((_png(),))
            encrypted = await encrypt_thank_you_content(
                draw_id=bundle.manifest.draw_id,
                recipient_giver_id="p_001",
                message="Private thanks",
                images=normalized,
                master_key=settings.master_encryption_key.get_secret_value(),
                iterations=1_000,
                created_at=now_iso,
            )
            ty_values = thank_you_row(encrypted)
            ty_doc = ThankYouDocument(
                id=ThankYouDocumentId(
                    draw_id=bundle.manifest.draw_id,
                    recipient_giver_id="p_001",
                ),
                **ty_values,
            )
            await driver._database[ThankYouDocument.Settings.name].insert_one(
                ty_doc.model_dump(by_alias=True)
            )
            await driver._database[PARTICIPANTS_TABLE].update_one(
                {"_id": {"draw_id": bundle.manifest.draw_id, "giver_id": "p_001"}},
                {"$set": {"received": True, "received_at": datetime.now(UTC)}},
            )
        else:
            entry = bundle.manifest.entries[0]
            await repository.mark_receipt_requested(
                draw_id=bundle.manifest.draw_id,
                giver_ids=[entry.giver_id],
                arrival_date_label="Dec 24th",
            )
            link = create_check_in_update_link(
                settings=settings,
                draw_id=bundle.manifest.draw_id,
                giver_id=entry.giver_id,
                purposes=(CheckInPurpose.RECEIPT,),
            )
            submitted = await client.post(
                API_PREFIX + ROUTE_CHECK_IN_EMAIL,
                data={
                    "check_in_token": urlsplit(link).fragment,
                    "check_in_purpose": CheckInPurpose.RECEIPT,
                    "answer": DispatchAnswer.YES,
                    "confirm": "1",
                    "thank_you_message": "Private thanks",
                },
                files={"thank_you_images": ("gift.png", _png(), "image/png")},
            )
            assert submitted.status_code == HTTPStatus.OK

        santa, _recipient = _santa_for_recipient(settings, bundle.manifest, "p_001")
        santa_reveal = await client.post(
            API_PREFIX + "/reveal",
            data={
                "giver_id": santa.giver_id,
                "pin": bundle.pins_by_giver_id[santa.giver_id],
            },
        )
        assert santa_reveal.status_code == HTTPStatus.OK
        _assert_exchange_stages(santa_reveal.json())
        assert santa_reveal.json()["thank_you_available"] is True

        view = await client.post(
            API_PREFIX + ROUTE_THANK_YOU_VIEW,
            data={
                "giver_id": santa.giver_id,
                "pin": bundle.pins_by_giver_id[santa.giver_id],
            },
        )
        assert view.status_code == HTTPStatus.OK
        assert view.json()["message"] == "Private thanks"
        image_id = view.json()["image_ids"][0]

        image = await client.post(
            API_PREFIX + ROUTE_THANK_YOU_IMAGE.format(image_id=image_id),
            data={
                "giver_id": santa.giver_id,
                "pin": bundle.pins_by_giver_id[santa.giver_id],
            },
        )
        assert image.status_code == HTTPStatus.OK
        assert image.headers["content-type"] == "image/jpeg"
