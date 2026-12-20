"""Provider-neutral contract for atomic participant thank-you submissions."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend.constants import (
    MAX_THANK_YOU_IMAGES,
    MAX_THANK_YOU_NORMALIZED_BYTES,
    RecoveryKind,
    ThankYouImageFormat,
    ThankYouImageMediaType,
)
from backend.models.domain import EncryptedThankYouImage, EncryptedThankYouRecord
from backend.tests.fakes import InMemoryDriver, sample_manifest


def _record() -> EncryptedThankYouRecord:
    """Build one valid encrypted aggregate for repository contract tests."""
    return EncryptedThankYouRecord(
        draw_id="draw-thank-you-contract",
        recipient_giver_id="p_001",
        message_ciphertext=b"encrypted-note",
        images=(
            EncryptedThankYouImage(
                ciphertext=b"encrypted-image",
                content_type=ThankYouImageMediaType.JPEG,
            ),
        ),
        created_at="2026-12-20T10:00:00+00:00",
    )


def test_thank_you_constants_and_queue_kind_are_typed_and_bounded() -> None:
    """Thank-you limits, input formats and queue identity have one typed home."""
    assert MAX_THANK_YOU_IMAGES == 2
    assert MAX_THANK_YOU_NORMALIZED_BYTES == 10 * 1024 * 1024
    assert set(ThankYouImageFormat) == {
        ThankYouImageFormat.JPEG,
        ThankYouImageFormat.PNG,
        ThankYouImageFormat.WEBP,
        ThankYouImageFormat.HEIC,
        ThankYouImageFormat.HEIF,
        ThankYouImageFormat.AVIF,
    }
    assert RecoveryKind.THANK_YOU.value == "thank_you"
    assert ThankYouImageMediaType.JPEG.value == "image/jpeg"


def test_encrypted_thank_you_record_rejects_more_than_two_images() -> None:
    """The encrypted aggregate cannot represent an unbounded image collection."""
    image = EncryptedThankYouImage(
        ciphertext=b"encrypted-image",
        content_type=ThankYouImageMediaType.JPEG,
    )

    with pytest.raises(ValidationError):
        EncryptedThankYouRecord(
            draw_id="draw-thank-you-contract",
            recipient_giver_id="p_001",
            message_ciphertext=None,
            images=(image, image, image),
            created_at="2026-12-20T10:00:00+00:00",
        )


def test_encrypted_thank_you_record_preserves_binary_payloads() -> None:
    """Encrypted content stays typed binary data instead of becoming base64 text."""
    record = _record()

    assert record.message_ciphertext == b"encrypted-note"
    assert record.images[0].ciphertext == b"encrypted-image"
    assert record.images[0].content_type == ThankYouImageMediaType.JPEG


async def test_repository_commits_positive_receipt_through_one_atomic_operation() -> None:
    """The first positive answer delegates receipt, encrypted content and queueing together."""
    driver = InMemoryDriver()
    repository = driver.fresh_repository()
    manifest = sample_manifest("draw-thank-you-contract")
    await repository.initialize_manifest(manifest)

    result = await repository.record_positive_receipt_thank_you(
        "p_001",
        thank_you=_record(),
        updated_at_iso="2026-12-20T10:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )

    assert result.created
    assert result.receipt.received is True
    assert result.receipt.received_at == "2026-12-20T10:00:00+00:00"
    assert driver.committed_store.positive_receipt_write_count == 1
    assert driver.committed_store.thank_you_records["p_001"] == _record()
    assert driver.committed_store.thank_you_queue_intents == {"p_001"}


async def test_repository_duplicate_positive_receipt_does_not_replace_content() -> None:
    """A later positive answer is idempotent and keeps the first immutable aggregate."""
    driver = InMemoryDriver()
    repository = driver.fresh_repository()
    manifest = sample_manifest("draw-thank-you-contract")
    await repository.initialize_manifest(manifest)
    first = _record()
    await repository.record_positive_receipt_thank_you(
        "p_001",
        thank_you=first,
        updated_at_iso="2026-12-20T10:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )
    replacement = first.model_copy(update={"message_ciphertext": b"replacement"})

    duplicate = await repository.record_positive_receipt_thank_you(
        "p_001",
        thank_you=replacement,
        updated_at_iso="2026-12-20T11:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )

    assert not duplicate.created
    assert duplicate.receipt.received_at == "2026-12-20T10:00:00+00:00"
    assert driver.committed_store.positive_receipt_write_count == 1
    assert driver.committed_store.thank_you_records["p_001"] == first
    assert driver.committed_store.thank_you_queue_intents == {"p_001"}
