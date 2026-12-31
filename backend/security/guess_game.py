"""Authenticated encryption and participant tokens for the guessing game."""

from __future__ import annotations

import hashlib
import hmac
import re
import time

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, Field, ValidationError

from backend.constants import (
    DRAW_ID_MAX_LENGTH,
    GUESS_GAME_STATE_AAD,
    GUESS_GAME_TOKEN_MAX_AGE_SECONDS,
    GUESS_GAME_TOKEN_SIGNER_SALT,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_SIGNED_TOKEN_LENGTH,
    PBKDF2_ITERATIONS,
    SHA256_HEX_LENGTH,
)
from backend.database.relational import open_blob, sealed_blob
from backend.models.domain import DrawManifest
from backend.security.crypto import CryptoDecryptionError, _decrypt_bytes_blob, _encrypt_bytes_blob
from backend.settings import AppSettings

_GUESS_GAME_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_.-]+")


class GuessGameTokenClaim(BaseModel, frozen=True, extra="forbid"):
    """Identity and commitment bound to one active drawing."""

    draw_id: str = Field(min_length=1, max_length=DRAW_ID_MAX_LENGTH)
    giver_id: str = Field(min_length=1, max_length=MAX_CREDENTIAL_INPUT_LENGTH)
    giftee_giver_id: str = Field(min_length=1, max_length=MAX_CREDENTIAL_INPUT_LENGTH)
    commitment: str = Field(
        min_length=SHA256_HEX_LENGTH,
        max_length=SHA256_HEX_LENGTH,
        pattern=r"[0-9a-f]+",
    )
    expires_at: int = Field(gt=0)


def _token_serializer(settings: AppSettings) -> URLSafeTimedSerializer:
    secret = settings.admin_session_secret.get_secret_value()
    if not secret.strip():
        raise ValueError("Guessing-game tokens require a signing key.")
    return URLSafeTimedSerializer(
        secret,
        salt=f"{GUESS_GAME_TOKEN_SIGNER_SALT}:{settings.app_env.value}",
        signer_kwargs={"digest_method": hashlib.sha256},
    )


def create_guess_game_token(
    *,
    settings: AppSettings,
    manifest: DrawManifest,
    giver_id: str,
    giftee_giver_id: str,
) -> str:
    """Sign one bounded participant session for the active drawing."""
    entry = next((item for item in manifest.entries if item.giver_id == giver_id), None)
    giftee = next(
        (item for item in manifest.entries if item.giver_id == giftee_giver_id),
        None,
    )
    if entry is None or giftee is None:
        raise ValueError("Guessing-game token participants must belong to the active draw.")
    claim = GuessGameTokenClaim(
        draw_id=manifest.draw_id,
        giver_id=entry.giver_id,
        giftee_giver_id=giftee.giver_id,
        commitment=entry.match_commitment_hash,
        expires_at=int(time.time()) + GUESS_GAME_TOKEN_MAX_AGE_SECONDS,
    )
    token = _token_serializer(settings).dumps(claim.model_dump())
    if len(token) > MAX_SIGNED_TOKEN_LENGTH:
        raise ValueError("Guessing-game token exceeds the allowed token length.")
    return token


def read_guess_game_token(
    token: str,
    *,
    settings: AppSettings,
    manifest: DrawManifest,
) -> GuessGameTokenClaim | None:
    """Verify one token against the current draw and viewer commitment."""
    if len(token) > MAX_SIGNED_TOKEN_LENGTH or not _GUESS_GAME_TOKEN_PATTERN.fullmatch(token):
        return None
    try:
        payload, issued_at = _token_serializer(settings).loads(
            token,
            max_age=GUESS_GAME_TOKEN_MAX_AGE_SECONDS,
            return_timestamp=True,
        )
        claim = GuessGameTokenClaim.model_validate(payload)
    except (BadData, ValidationError):
        return None

    now = int(time.time())
    age = now - int(issued_at.timestamp())
    entry = next((item for item in manifest.entries if item.giver_id == claim.giver_id), None)
    giftee = next(
        (item for item in manifest.entries if item.giver_id == claim.giftee_giver_id),
        None,
    )
    if (
        age < 0
        or now > claim.expires_at
        or entry is None
        or giftee is None
        or not hmac.compare_digest(claim.draw_id, manifest.draw_id)
        or not hmac.compare_digest(claim.commitment, entry.match_commitment_hash)
    ):
        return None
    return claim


def _game_state_aad(draw_id: str) -> bytes:
    """Bind guessing-game state to its draw and storage purpose."""
    return b":".join((GUESS_GAME_STATE_AAD, draw_id.encode("utf-8")))


def encrypt_game_state(
    plaintext: str,
    *,
    master_key: str,
    draw_id: str,
    iterations: int = PBKDF2_ITERATIONS,
) -> str:
    """Encrypt guessing-game state into one self-contained hexadecimal value."""
    blob = _encrypt_bytes_blob(
        plaintext.encode("utf-8"),
        master_key,
        iterations=iterations,
        associated_data=_game_state_aad(draw_id),
    )
    return sealed_blob(blob).hex()


def decrypt_game_state(
    ciphertext: str,
    *,
    master_key: str,
    draw_id: str,
    iterations: int = PBKDF2_ITERATIONS,
) -> str:
    """Authenticate and decrypt one draw-bound guessing-game state value."""
    try:
        blob = open_blob(bytes.fromhex(ciphertext))
        if blob is None:
            raise CryptoDecryptionError("Guessing-game ciphertext is missing.")
        return _decrypt_bytes_blob(
            blob,
            master_key,
            iterations=iterations,
            associated_data=_game_state_aad(draw_id),
        ).decode("utf-8")
    except (UnicodeDecodeError, ValueError, CryptoDecryptionError) as exc:
        raise CryptoDecryptionError(
            "Failed to authenticate or decrypt guessing-game state."
        ) from exc
