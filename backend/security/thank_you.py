"""Authenticated encryption for private participant thank-you content."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from backend.constants import (
    MAX_THANK_YOU_MESSAGE_BYTES,
    PBKDF2_ITERATIONS,
    ThankYouImageMediaType,
)
from backend.database.relational import open_blob, sealed_blob
from backend.models.domain import (
    DecryptedThankYouContent,
    EncryptedThankYouImage,
    EncryptedThankYouRecord,
    NormalizedThankYouImage,
)
from backend.security.crypto import _decrypt_bytes_blob, _encrypt_bytes_blob


def _thank_you_aad(draw_id: str, recipient_giver_id: str, component: str) -> bytes:
    """Bind every sealed component to its draw, recipient and logical component."""
    return b":thank-you:".join((draw_id.encode(), recipient_giver_id.encode(), component.encode()))


def _encrypt_component(
    plaintext: bytes,
    master_key: str,
    *,
    draw_id: str,
    recipient_giver_id: str,
    component: str,
    iterations: int,
) -> bytes:
    """Create one self-contained salt/nonce/tag ciphertext value."""
    blob = _encrypt_bytes_blob(
        plaintext,
        master_key,
        iterations=iterations,
        associated_data=_thank_you_aad(draw_id, recipient_giver_id, component),
    )
    return sealed_blob(blob)


def _decrypt_component(
    ciphertext: bytes,
    master_key: str,
    *,
    draw_id: str,
    recipient_giver_id: str,
    component: str,
    iterations: int,
) -> bytes:
    """Authenticate and open one self-contained thank-you ciphertext."""
    blob = open_blob(ciphertext)
    if blob is None:
        raise ValueError("Thank-you ciphertext is missing.")
    return _decrypt_bytes_blob(
        blob,
        master_key,
        iterations=iterations,
        associated_data=_thank_you_aad(draw_id, recipient_giver_id, component),
    )


def _encrypt_content(
    draw_id: str,
    recipient_giver_id: str,
    message: str | None,
    images: Sequence[NormalizedThankYouImage],
    master_key: str,
    iterations: int,
    created_at: str,
) -> EncryptedThankYouRecord:
    """Seal all validated plaintext components without persisting any plaintext."""
    cleaned_message = message.strip() if message is not None else None
    if (
        cleaned_message is not None
        and len(cleaned_message.encode("utf-8")) > MAX_THANK_YOU_MESSAGE_BYTES
    ):
        raise ValueError("Thank-you message exceeds the allowed byte length.")
    message_ciphertext = (
        _encrypt_component(
            cleaned_message.encode("utf-8"),
            master_key,
            draw_id=draw_id,
            recipient_giver_id=recipient_giver_id,
            component="message",
            iterations=iterations,
        )
        if cleaned_message
        else None
    )
    encrypted_images = tuple(
        EncryptedThankYouImage(
            ciphertext=_encrypt_component(
                image.data,
                master_key,
                draw_id=draw_id,
                recipient_giver_id=recipient_giver_id,
                component=f"image-{index}",
                iterations=iterations,
            ),
            content_type=ThankYouImageMediaType.JPEG,
        )
        for index, image in enumerate(images)
    )
    return EncryptedThankYouRecord(
        draw_id=draw_id,
        recipient_giver_id=recipient_giver_id,
        message_ciphertext=message_ciphertext,
        images=encrypted_images,
        created_at=created_at,
    )


def _decrypt_content(
    record: EncryptedThankYouRecord,
    master_key: str,
    iterations: int,
) -> DecryptedThankYouContent:
    """Authenticate and decrypt every component of one stored aggregate."""
    message = None
    if record.message_ciphertext is not None:
        raw_message = _decrypt_component(
            record.message_ciphertext,
            master_key,
            draw_id=record.draw_id,
            recipient_giver_id=record.recipient_giver_id,
            component="message",
            iterations=iterations,
        )
        message = raw_message.decode("utf-8")
    images = tuple(
        NormalizedThankYouImage(
            data=_decrypt_component(
                image.ciphertext,
                master_key,
                draw_id=record.draw_id,
                recipient_giver_id=record.recipient_giver_id,
                component=f"image-{index}",
                iterations=iterations,
            ),
            content_type=image.content_type,
        )
        for index, image in enumerate(record.images)
    )
    return DecryptedThankYouContent(message=message, images=images)


async def encrypt_thank_you_content(
    *,
    draw_id: str,
    recipient_giver_id: str,
    message: str | None,
    images: Sequence[NormalizedThankYouImage],
    master_key: str,
    iterations: int = PBKDF2_ITERATIONS,
    created_at: str,
) -> EncryptedThankYouRecord:
    """Encrypt validated thank-you content on a worker thread for durable storage."""
    return await asyncio.to_thread(
        _encrypt_content,
        draw_id,
        recipient_giver_id,
        message,
        tuple(images),
        master_key,
        iterations,
        created_at,
    )


async def decrypt_thank_you_content(
    record: EncryptedThankYouRecord,
    *,
    master_key: str,
    iterations: int = PBKDF2_ITERATIONS,
) -> DecryptedThankYouContent:
    """Decrypt one authenticated aggregate on a worker thread for authorized delivery."""
    return await asyncio.to_thread(_decrypt_content, record, master_key, iterations)
