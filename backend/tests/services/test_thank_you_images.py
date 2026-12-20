"""Static image normalization and encrypted thank-you content tests."""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image
from pillow_heif import from_pillow

from backend.constants import ThankYouImageFormat
from backend.models.domain import EncryptedThankYouRecord
from backend.security.crypto import CryptoDecryptionError
from backend.security.thank_you import (
    decrypt_thank_you_content,
    encrypt_thank_you_content,
)
from backend.services.thank_you_images import (
    ThankYouImageError,
    normalize_thank_you_images,
)


def _encoded_image(image_format: ThankYouImageFormat) -> bytes:
    """Encode a real static fixture with the selected registered decoder path."""
    image = Image.new("RGB", (32, 24), (24, 80, 120))
    output = BytesIO()
    if image_format in {ThankYouImageFormat.HEIC, ThankYouImageFormat.HEIF}:
        from_pillow(image).save(output, format="HEIF", quality=80)
    else:
        image.save(output, format=image_format.name)
    return output.getvalue()


@pytest.mark.parametrize("image_format", list(ThankYouImageFormat))
async def test_normalizes_every_accepted_format_to_jpeg(
    image_format: ThankYouImageFormat,
) -> None:
    """Every approved static input format has a real tested decode path."""
    normalized = await normalize_thank_you_images([_encoded_image(image_format)])

    assert len(normalized) == 1
    with Image.open(BytesIO(normalized[0].data)) as image:
        assert image.format == "JPEG"
        assert image.size == (32, 24)


async def test_rejects_damaged_or_unknown_images() -> None:
    """Unknown and damaged byte streams fail closed without partial normalization."""
    with pytest.raises(ThankYouImageError, match="decoding failed"):
        await normalize_thank_you_images([b"not-an-image"])


async def test_rejects_gif_even_when_its_real_format_can_be_decoded() -> None:
    """A decodable GIF is rejected because GIF is outside the approved static formats."""
    output = BytesIO()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(output, format="GIF")

    with pytest.raises(ThankYouImageError, match="not supported"):
        await normalize_thank_you_images([output.getvalue()])


async def test_rejects_animated_webp() -> None:
    """Animated or multi-frame input is rejected rather than flattening later frames."""
    first = Image.new("RGB", (8, 8), (255, 0, 0))
    second = Image.new("RGB", (8, 8), (0, 0, 255))
    output = BytesIO()
    first.save(output, format="WEBP", save_all=True, append_images=[second], duration=100, loop=0)

    with pytest.raises(ThankYouImageError, match="static image"):
        await normalize_thank_you_images([output.getvalue()])


async def test_rejects_more_than_two_images() -> None:
    """Normalization never accepts an unbounded image collection."""
    jpeg = _encoded_image(ThankYouImageFormat.JPEG)

    with pytest.raises(ThankYouImageError, match="at most 2"):
        await normalize_thank_you_images([jpeg, jpeg, jpeg])


async def test_rejects_bounded_raw_multipart_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raw uploads are bounded before expensive decoding to protect request memory."""
    jpeg = _encoded_image(ThankYouImageFormat.JPEG)
    monkeypatch.setattr("backend.services.thank_you_images.MAX_THANK_YOU_MULTIPART_BYTES", 1)

    with pytest.raises(ThankYouImageError, match="multipart limit"):
        await normalize_thank_you_images([jpeg])


async def test_rejects_pixel_and_combined_normalized_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pixel count and combined JPEG size are bounded after decoding and normalization."""
    jpeg = _encoded_image(ThankYouImageFormat.JPEG)
    monkeypatch.setattr("backend.services.thank_you_images.MAX_THANK_YOU_IMAGE_PIXELS", 100)
    with pytest.raises(ThankYouImageError, match="pixel"):
        await normalize_thank_you_images([jpeg])

    monkeypatch.undo()
    monkeypatch.setattr("backend.services.thank_you_images.MAX_THANK_YOU_NORMALIZED_BYTES", 1)
    with pytest.raises(ThankYouImageError, match="10 MiB"):
        await normalize_thank_you_images([jpeg])


async def test_normalization_removes_metadata_and_orientation() -> None:
    """Normalization applies orientation and saves a clean single JPEG without EXIF."""
    image = Image.new("RGB", (12, 8), (10, 20, 30))
    exif = image.getexif()
    exif[274] = 6
    exif[315] = "John Doe"
    output = BytesIO()
    image.save(output, format="JPEG", exif=exif)

    normalized = await normalize_thank_you_images([output.getvalue()])

    with Image.open(BytesIO(normalized[0].data)) as result:
        assert result.size == (8, 12)
        assert result.getexif() == {}
        assert "exif" not in result.info


async def test_encrypts_and_decrypts_optional_note_and_images_with_bound_identity() -> None:
    """AES-GCM content is round-trippable only for the original draw and recipient."""
    normalized = await normalize_thank_you_images([_encoded_image(ThankYouImageFormat.PNG)])
    encrypted = await encrypt_thank_you_content(
        draw_id="draw-images",
        recipient_giver_id="p_001",
        message="Loved the gift!",
        images=normalized,
        master_key="m" * 48,
        iterations=1_000,
        created_at="2026-12-20T10:00:00+00:00",
    )

    assert isinstance(encrypted, EncryptedThankYouRecord)
    decrypted = await decrypt_thank_you_content(
        encrypted,
        master_key="m" * 48,
        iterations=1_000,
    )
    assert decrypted.message == "Loved the gift!"
    assert tuple(image.data for image in decrypted.images) == tuple(
        image.data for image in normalized
    )

    wrong_identity = encrypted.model_copy(update={"recipient_giver_id": "p_002"})
    with pytest.raises(CryptoDecryptionError):
        await decrypt_thank_you_content(
            wrong_identity,
            master_key="m" * 48,
            iterations=1_000,
        )


async def test_encrypts_generic_empty_content_as_a_valid_record() -> None:
    """An empty thank-you still produces one authenticated aggregate for generic mail."""
    encrypted = await encrypt_thank_you_content(
        draw_id="draw-empty",
        recipient_giver_id="p_001",
        message=None,
        images=(),
        master_key="m" * 48,
        iterations=1_000,
        created_at="2026-12-20T10:00:00+00:00",
    )

    assert encrypted.message_ciphertext is None
    assert encrypted.images == ()
    decrypted = await decrypt_thank_you_content(
        encrypted,
        master_key="m" * 48,
        iterations=1_000,
    )
    assert decrypted.message is None
    assert decrypted.images == ()
