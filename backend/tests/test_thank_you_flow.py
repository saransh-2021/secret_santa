"""Receipt finalization, private delivery, and Santa-only thank-you access."""

from __future__ import annotations

import base64
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr

from backend.constants import (
    API_PREFIX,
    BRAND_CRIMSON,
    EMAIL_CONSUMER_AUTH_HEADER,
    ROUTE_CHECK_IN_EMAIL,
    ROUTE_EMAIL_CONSUMER_CLAIM,
    ROUTE_REVEAL,
    ROUTE_THANK_YOU_IMAGE,
    ROUTE_THANK_YOU_VIEW,
    CheckInPurpose,
    DispatchAnswer,
)
from backend.database import ManifestStorageError
from backend.database.repository import RelationalManifestRepository
from backend.main import create_app
from backend.models.domain import DrawManifest, EncryptedEntry, RecipientPayload
from backend.security.check_in_email import create_check_in_update_link
from backend.security.thank_you import decrypt_thank_you_content
from backend.services.campaigns import decrypt_verified_fallback_payload_sync
from backend.services.email_worker import EmailQueueWorker
from backend.services.matcher import DrawGenerationBundle
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin, InMemoryEmailPlugin
from backend.tests.test_public_routes import API_HEADERS, _setup_draw


def _png() -> bytes:
    """Build one small real PNG payload for multipart route coverage."""
    output = BytesIO()
    Image.new("RGB", (20, 12), (12, 90, 130)).save(output, format="PNG")
    return output.getvalue()


def _santa_for_recipient(
    settings: AppSettings, manifest: DrawManifest, recipient_id: str
) -> tuple[EncryptedEntry, RecipientPayload]:
    """Resolve the verified Santa mapping only inside a test that already owns the draw secrets."""
    recipient = next(entry for entry in manifest.entries if entry.giver_id == recipient_id)
    matches = []
    for candidate in manifest.entries:
        payload = decrypt_verified_fallback_payload_sync(
            manifest,
            candidate,
            master_key=settings.master_encryption_key.get_secret_value(),
            pbkdf2_iterations=1_000,
        )
        if payload.email == recipient.giver_email and payload.name == recipient.giver_name:
            matches.append((candidate, payload))
    assert len(matches) == 1
    return matches[0]


async def _receipt_app(
    tmp_path: Path,
) -> tuple[
    AppSettings,
    RelationalManifestRepository,
    DrawGenerationBundle,
    InMemoryDatabasePlugin,
    str,
]:
    """Build one active receipt draw, shared test database and valid combined fragment."""
    settings, repository, bundle, driver = await _setup_draw(tmp_path)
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
    database = InMemoryDatabasePlugin(driver=driver, manifests=repository)
    return settings, repository, bundle, database, urlsplit(link).fragment


async def test_positive_receipt_accepts_no_file_generic_submission_and_is_idempotent(
    tmp_path: Path,
) -> None:
    """A simple positive form creates one generic-capable record and cannot overwrite it."""
    settings, repository, bundle, database, token = await _receipt_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
        ),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        submitted = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
                "thank_you_message": "Loved the gift!",
            },
        )
        duplicate = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
                "thank_you_message": "Replacement that must not persist",
            },
        )
        reopened = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={"check_in_token": token},
        )

    assert submitted.status_code == HTTPStatus.OK
    assert duplicate.status_code == HTTPStatus.OK
    assert reopened.status_code == HTTPStatus.OK
    assert reopened.json()["purposes"] == []
    assert reopened.json()["message"] == (
        "You're all caught up. There are no pending requests from the organizer, "
        "so no new check-in email will be sent."
    )
    assert "Loved the gift" not in submitted.text
    stored = await database.driver.committed_store.read_thank_you(bundle.manifest.draw_id, "p_001")
    assert stored is not None
    decrypted = await decrypt_thank_you_content(
        stored,
        master_key=settings.master_encryption_key.get_secret_value(),
        iterations=1_000,
    )
    assert decrypted.message == "Loved the gift!"
    assert decrypted.images == ()
    saved = await repository.fetch_manifest()
    assert saved is not None
    assert saved.entries[0].received is True
    assert database.driver.committed_store.positive_receipt_write_count == 1


async def test_not_yet_receipt_does_not_create_thank_you_or_queue_mail(tmp_path: Path) -> None:
    """Receipt Not yet remains independent and never invokes thank-you persistence."""
    settings, repository, _bundle, database, token = await _receipt_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
        ),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.NO,
                "confirm": "1",
                "thank_you_message": "Must be ignored",
            },
        )

    assert response.status_code == HTTPStatus.OK
    saved = await repository.fetch_manifest()
    assert saved is not None
    assert saved.entries[0].received is False
    assert database.driver.committed_store.thank_you_records == {}
    assert database.driver.committed_store.thank_you_queue_intents == set()


@pytest.mark.parametrize("payload", [b"not-an-image", b"GIF89a"])
async def test_invalid_image_does_not_finalize_receipt(tmp_path: Path, payload: bytes) -> None:
    """Damaged or unsupported uploads fail before receipt status or queue persistence."""
    settings, repository, _bundle, database, token = await _receipt_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
        ),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
            },
            files={"thank_you_images": ("gift.bin", payload, "image/png")},
        )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    saved = await repository.fetch_manifest()
    assert saved is not None
    assert saved.entries[0].received is None
    assert database.driver.committed_store.thank_you_records == {}


async def test_oversize_upload_does_not_finalize_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bounded multipart gate rejects an upload before image decoding or persistence."""
    settings, repository, _bundle, database, token = await _receipt_app(tmp_path)
    monkeypatch.setattr("backend.routes.check_in_email.MAX_THANK_YOU_MULTIPART_BYTES", 1)
    monkeypatch.setattr("backend.services.thank_you_images.MAX_THANK_YOU_MULTIPART_BYTES", 1)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
        ),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
            },
            files={"thank_you_images": ("gift.png", _png(), "image/png")},
        )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    saved = await repository.fetch_manifest()
    assert saved is not None
    assert saved.entries[0].received is None


async def test_storage_failure_never_shows_positive_receipt_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An injected atomic-write failure returns an error and leaves receipt unanswered."""
    settings, repository, _bundle, database, token = await _receipt_app(tmp_path)
    monkeypatch.setattr(
        repository,
        "record_positive_receipt_thank_you",
        AsyncMock(side_effect=ManifestStorageError("Injected failure.", retryable=False)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
        ),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
            },
        )

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    saved = await repository.fetch_manifest()
    assert saved is not None
    assert saved.entries[0].received is None


async def test_worker_delivers_note_and_jpeg_directly_to_verified_santa(tmp_path: Path) -> None:
    """The worker resolves only the forward Santa mapping and emails private content directly."""
    settings, _repository, bundle, database, token = await _receipt_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
        ),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
                "thank_you_message": "Thank you for the thoughtful gift!",
            },
            files={"thank_you_images": ("gift.png", _png(), "image/png")},
        )
    assert response.status_code == HTTPStatus.OK

    email = InMemoryEmailPlugin()
    worker = EmailQueueWorker(
        settings,
        database=database,
        email=email,
        pbkdf2_iterations=1_000,
    )
    counts = await worker.process()

    assert counts.sent == 1
    assert len(email.sent_batches) == 1
    prepared = email.sent_batches[0][0]
    santa, recipient = _santa_for_recipient(settings, bundle.manifest, "p_001")
    assert prepared.to == santa.giver_email
    assert "Thank you for the thoughtful gift!" in prepared.plain_body
    anonymity = (
        f"Your identity remains private. {recipient.name} has not been told who their "
        "Secret Santa is."
    )
    assert anonymity in prepared.plain_body
    assert anonymity in prepared.html_body
    assert "background-color:#2b1114" in prepared.html_body
    assert f"background-color:{BRAND_CRIMSON}" in prepared.html_body
    assert "Zero-Knowledge Secret Santa" in prepared.html_body
    assert len(prepared.attachments) == 1
    assert prepared.attachments[0].content_type == "image/jpeg"
    mime = prepared.to_smtp_message(sender_email="host@example.com", sender_name="Host")
    assert list(mime.iter_attachments())


async def test_generic_worker_email_sends_without_note_or_attachments(tmp_path: Path) -> None:
    """Even an empty positive submission queues and sends one generic thank-you email."""
    settings, _, _, database, token = await _receipt_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
        ),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        response = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
            },
        )
    assert response.status_code == HTTPStatus.OK
    email = InMemoryEmailPlugin()
    counts = await EmailQueueWorker(
        settings, database=database, email=email, pbkdf2_iterations=1_000
    ).process()

    assert counts.sent == 1
    prepared = email.sent_batches[0][0]
    assert "wanted to let you know" in prepared.plain_body
    assert prepared.attachments == ()


async def test_apps_script_consumer_receives_only_base64_attachment_payloads(
    tmp_path: Path,
) -> None:
    """The trusted external consumer gets JPEG bytes transiently as base64, never queue rows."""
    settings, _, _, database, token = await _receipt_app(tmp_path)
    settings.google_script_secret = SecretStr("consumer-secret")
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        submitted = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
            },
            files={"thank_you_images": ("gift.png", _png(), "image/png")},
        )
        assert submitted.status_code == HTTPStatus.OK
        claimed = await client.post(
            API_PREFIX + ROUTE_EMAIL_CONSUMER_CLAIM,
            headers={EMAIL_CONSUMER_AUTH_HEADER: settings.google_script_secret.get_secret_value()},
        )

    assert claimed.status_code == HTTPStatus.OK
    attachments = claimed.json()["jobs"][0]["message"]["attachments"]
    assert len(attachments) == 1
    assert attachments[0]["content_type"] == "image/jpeg"
    assert base64.b64decode(attachments[0]["data_base64"]).startswith(b"\xff\xd8")


async def test_reveal_exposes_thank_you_only_after_positive_giftee_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Santa gets no receipt-state leak before the giftee's positive submission."""
    settings, repository, bundle, database, token = await _receipt_app(tmp_path)
    fetch_thank_you = AsyncMock(wraps=repository.fetch_thank_you)
    monkeypatch.setattr(repository, "fetch_thank_you", fetch_thank_you)
    santa, _recipient = _santa_for_recipient(settings, bundle.manifest, "p_001")
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    santa_credentials = {
        "giver_id": santa.giver_id,
        "pin": bundle.pins_by_giver_id[santa.giver_id],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        before_receipt = await client.post(API_PREFIX + ROUTE_REVEAL, data=santa_credentials)
        assert before_receipt.status_code == HTTPStatus.OK
        assert before_receipt.json()["thank_you_available"] is False
        fetch_thank_you.assert_not_awaited()

        not_yet = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.NO,
                "confirm": "1",
            },
        )
        assert not_yet.status_code == HTTPStatus.OK
        after_not_yet = await client.post(API_PREFIX + ROUTE_REVEAL, data=santa_credentials)
        assert after_not_yet.status_code == HTTPStatus.OK
        assert after_not_yet.json()["thank_you_available"] is False
        fetch_thank_you.assert_not_awaited()

        positive = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
                "thank_you_message": "Thank you, Santa!",
            },
        )
        assert positive.status_code == HTTPStatus.OK

        santa_reveal = await client.post(API_PREFIX + ROUTE_REVEAL, data=santa_credentials)
        assert santa_reveal.status_code == HTTPStatus.OK
        assert santa_reveal.json()["thank_you_available"] is True
        fetch_thank_you.assert_awaited_once_with("p_001")

        fetch_thank_you.reset_mock()
        giftee_reveal = await client.post(
            API_PREFIX + ROUTE_REVEAL,
            data={
                "giver_id": "p_001",
                "pin": bundle.pins_by_giver_id["p_001"],
            },
        )
        assert giftee_reveal.status_code == HTTPStatus.OK
        assert giftee_reveal.json()["thank_you_available"] is False
        fetch_thank_you.assert_not_awaited()


async def test_authenticated_santa_can_view_only_their_recipient_thank_you(tmp_path: Path) -> None:
    """PIN auth plus pairing re-check gates note preview and opaque image downloads."""
    settings, _, bundle, database, token = await _receipt_app(tmp_path)
    app = create_app(settings=settings, database=database, pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        submitted = await client.post(
            API_PREFIX + ROUTE_CHECK_IN_EMAIL,
            data={
                "check_in_token": token,
                "check_in_purpose": CheckInPurpose.RECEIPT,
                "answer": DispatchAnswer.YES,
                "confirm": "1",
                "thank_you_message": "Private thanks",
            },
            files={"thank_you_images": ("gift.png", _png(), "image/png")},
        )
        assert submitted.status_code == HTTPStatus.OK
        santa, recipient = _santa_for_recipient(settings, bundle.manifest, "p_001")
        view = await client.post(
            API_PREFIX + ROUTE_THANK_YOU_VIEW,
            data={
                "giver_id": santa.giver_id,
                "pin": bundle.pins_by_giver_id[santa.giver_id],
            },
        )
        assert view.status_code == HTTPStatus.OK
        assert view.json()["message"] == "Private thanks"
        assert view.json()["recipient_name"] == recipient.name
        image_id = view.json()["image_ids"][0]
        assert "p_001" not in image_id

        image = await client.post(
            API_PREFIX + ROUTE_THANK_YOU_IMAGE.format(image_id=image_id),
            data={
                "giver_id": santa.giver_id,
                "pin": bundle.pins_by_giver_id[santa.giver_id],
            },
        )
        assert image.status_code == HTTPStatus.OK
        assert image.headers["content-type"] == "image/jpeg"
        with Image.open(BytesIO(image.content)) as decoded:
            assert decoded.format == "JPEG"

        recipient_self_view = await client.post(
            API_PREFIX + ROUTE_THANK_YOU_VIEW,
            data={
                "giver_id": "p_001",
                "pin": bundle.pins_by_giver_id["p_001"],
            },
        )
        assert recipient_self_view.status_code == HTTPStatus.NOT_FOUND

        other = next(entry for entry in bundle.manifest.entries if entry.giver_id != santa.giver_id)
        unauthorized = await client.post(
            API_PREFIX + ROUTE_THANK_YOU_IMAGE.format(image_id=image_id),
            data={
                "giver_id": other.giver_id,
                "pin": bundle.pins_by_giver_id[other.giver_id],
            },
        )
        assert unauthorized.status_code == HTTPStatus.NOT_FOUND
