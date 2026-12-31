"""Authenticated encryption for persisted guessing-game state."""

from __future__ import annotations

from backend.constants import PBKDF2_ITERATIONS
from backend.database.relational import open_blob, sealed_blob
from backend.security.crypto import CryptoDecryptionError, _decrypt_bytes_blob, _encrypt_bytes_blob

_GUESS_GAME_STATE_AAD = b"secret-santa-guess-game-state-v1"


def _game_state_aad(draw_id: str) -> bytes:
    """Bind guessing-game state to its draw and storage purpose."""
    return b":".join((_GUESS_GAME_STATE_AAD, draw_id.encode("utf-8")))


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
