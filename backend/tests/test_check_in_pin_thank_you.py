"""PIN-authenticated portal submissions use the unified check-in route."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path

import httpx

from backend.constants import API_PREFIX, ROUTE_CHECK_IN_EMAIL, CheckInPurpose, DispatchAnswer
from backend.main import create_app
from backend.tests.fakes import InMemoryDatabasePlugin
from backend.tests.test_public_routes import API_HEADERS, _setup_draw


async def test_combined_route_authenticates_portal_pin_for_positive_receipt(
    tmp_path: Path,
) -> None:
    """A portal participant can finalize receipt and thank-you without an email token."""
    settings, repository, bundle, driver = await _setup_draw(tmp_path)
    await repository.mark_receipt_requested(
        draw_id=bundle.manifest.draw_id,
        giver_ids=["p_001"],
        arrival_date_label="Dec 24th",
    )
    database = InMemoryDatabasePlugin(driver=driver, manifests=repository)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        accepted = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "giver_id": "p_001",
                "pin": bundle.pins_by_giver_id["p_001"],
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
                "thank_you_message": "Thank you!",
            },
        )
        denied = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "giver_id": "p_001",
                "pin": "wrong-pin",
                "check_in_purpose": CheckInPurpose.DISPATCH,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
            },
        )

    assert accepted.status_code == HTTPStatus.OK
    assert denied.status_code == HTTPStatus.FORBIDDEN
    record = await driver.committed_store.read_thank_you(bundle.manifest.draw_id, "p_001")
    assert record is not None
    assert driver.committed_store.thank_you_queue_intents == {"p_001"}
