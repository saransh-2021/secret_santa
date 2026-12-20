"""Bounded validation and JPEG normalization for participant thank-you images."""

from __future__ import annotations

import asyncio
import warnings
from collections.abc import Sequence
from io import BytesIO

from fastapi import UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener

from backend.constants import (
    MAX_THANK_YOU_IMAGE_DIMENSION,
    MAX_THANK_YOU_IMAGE_PIXELS,
    MAX_THANK_YOU_IMAGES,
    MAX_THANK_YOU_MULTIPART_BYTES,
    MAX_THANK_YOU_NORMALIZED_BYTES,
    THANK_YOU_JPEG_QUALITY,
)
from backend.models.domain import NormalizedThankYouImage

register_heif_opener()

_ACCEPTED_FORMATS = frozenset({"JPEG", "PNG", "WEBP", "HEIF", "AVIF"})


class ThankYouImageError(ValueError):
    """An uploaded thank-you image violates the static image contract."""


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    """Flatten alpha content onto white before saving email-compatible JPEG bytes."""
    converted = image.convert("RGBA" if image.mode == "P" else image.mode)
    if converted.mode in {"RGBA", "LA"}:
        rgba = converted.convert("RGBA")
        white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        flattened = Image.alpha_composite(white, rgba).convert("RGB")
        rgba.close()
        white.close()
        converted.close()
        return flattened
    if converted.mode == "RGB":
        return converted
    flattened = converted.convert("RGB")
    converted.close()
    return flattened


def _normalize_one(raw: bytes) -> bytes:
    """Decode, validate and re-encode one approved static image without metadata."""
    if not raw:
        raise ThankYouImageError("Thank-you images cannot be empty.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(raw)) as decoded:
                if decoded.format not in _ACCEPTED_FORMATS:
                    raise ThankYouImageError("Image format is not supported.")
                if getattr(decoded, "n_frames", 1) != 1 or getattr(decoded, "is_animated", False):
                    raise ThankYouImageError("Only one static image is allowed per upload.")
                width, height = decoded.size
                if (
                    width > MAX_THANK_YOU_IMAGE_DIMENSION
                    or height > MAX_THANK_YOU_IMAGE_DIMENSION
                    or width * height > MAX_THANK_YOU_IMAGE_PIXELS
                ):
                    raise ThankYouImageError("Image pixel dimensions exceed the allowed limit.")
                oriented = ImageOps.exif_transpose(decoded)
                oriented.load()
        rgb = _flatten_to_rgb(oriented)
        oriented.close()
        output = BytesIO()
        rgb.save(
            output,
            format="JPEG",
            quality=THANK_YOU_JPEG_QUALITY,
            optimize=True,
            progressive=True,
        )
        rgb.close()
        return output.getvalue()
    except ThankYouImageError:
        raise
    except (
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise ThankYouImageError("Image decoding failed or the file is damaged.") from exc


def _normalize_all(raw_images: Sequence[bytes]) -> tuple[NormalizedThankYouImage, ...]:
    """Apply count, raw-size, per-image, and combined normalized-size limits."""
    if len(raw_images) > MAX_THANK_YOU_IMAGES:
        raise ThankYouImageError(f"Submit at most {MAX_THANK_YOU_IMAGES} thank-you images.")
    if sum(len(raw) for raw in raw_images) > MAX_THANK_YOU_MULTIPART_BYTES:
        raise ThankYouImageError("Raw thank-you image uploads exceed the multipart limit.")
    images = tuple(NormalizedThankYouImage(data=_normalize_one(raw)) for raw in raw_images)
    if sum(len(image.data) for image in images) > MAX_THANK_YOU_NORMALIZED_BYTES:
        raise ThankYouImageError("Normalized thank-you images must stay within 10 MiB combined.")
    return images


async def read_thank_you_uploads(
    uploads: Sequence[UploadFile],
) -> tuple[bytes, ...]:
    """Read bounded chunks from at most two multipart uploads without loading over the cap."""
    if len(uploads) > MAX_THANK_YOU_IMAGES:
        raise ThankYouImageError(f"Submit at most {MAX_THANK_YOU_IMAGES} thank-you images.")
    chunks_by_file: list[bytes] = []
    remaining = MAX_THANK_YOU_MULTIPART_BYTES
    for upload in uploads:
        file_chunks: list[bytes] = []
        while remaining >= 0:
            chunk = await upload.read(min(64 * 1024, remaining + 1))
            if not chunk:
                break
            if len(chunk) > remaining:
                raise ThankYouImageError("Raw thank-you image uploads exceed the multipart limit.")
            remaining -= len(chunk)
            file_chunks.append(chunk)
        chunks_by_file.append(b"".join(file_chunks))
    return tuple(chunks_by_file)


async def normalize_thank_you_images(
    raw_images: Sequence[bytes],
) -> tuple[NormalizedThankYouImage, ...]:
    """Validate and normalize approved uploads on a worker thread off the event loop."""
    return await asyncio.to_thread(_normalize_all, tuple(raw_images))
