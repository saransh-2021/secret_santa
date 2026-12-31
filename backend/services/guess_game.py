"""Encrypted storage, pairing lookup and projections for the guessing game."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import partial

from pydantic import ValidationError

from backend.constants import (
    GUESS_GAME_CAS_RETRIES,
    GUESS_GAME_STATE_CACHE_SECONDS,
    PBKDF2_ITERATIONS,
    GuessTurnStatus,
)
from backend.database import ManifestRepository, ManifestStorageError
from backend.models.domain import (
    DrawManifest,
    EncryptedEntry,
    EncryptedGameRecord,
    GameTurn,
    GuessGameState,
)
from backend.security.guess_game import decrypt_game_state, encrypt_game_state
from backend.services.campaigns import decrypt_verified_fallback_payload_sync
from backend.services.guess_game_rules import (
    GuessGameRuleError,
    current_group_turns,
    end_game,
    group_finished,
    max_group_size,
    start_game,
    turn_status,
    valid_guesses,
    valid_hints,
    valid_shown_santa,
)
from backend.services.guess_game_rules import add_chance as apply_add_chance
from backend.services.guess_game_rules import guess as apply_guess
from backend.services.guess_game_rules import hint as apply_hint
from backend.services.guess_game_rules import pick_next_group as apply_pick_next_group
from backend.services.guess_game_rules import set_settings as apply_settings
from backend.services.guess_game_rules import show_santa as apply_show_santa
from backend.services.guess_game_rules import skip as apply_skip
from backend.services.recipient_match import match_recipient_entry
from backend.settings import AppSettings

GuessGameView = dict[str, object]
StateMutation = Callable[[GuessGameState], Awaitable[GuessGameState]]


@dataclass(frozen=True, slots=True)
class _LoadedState:
    state: GuessGameState
    revision: int | None


@dataclass(frozen=True, slots=True)
class _CachedState:
    revision: int | None
    ciphertext: str | None
    state: GuessGameState
    expires_at: float


def _entry_by_id(manifest: DrawManifest) -> dict[str, EncryptedEntry]:
    return {entry.giver_id: entry for entry in manifest.entries}


def _commitments(manifest: DrawManifest) -> frozenset[str]:
    return frozenset(entry.match_commitment_hash for entry in manifest.entries)


def _latest_turn(state: GuessGameState, player: str) -> GameTurn | None:
    matches = [turn for turn in state.turns if turn.player_giver_id == player]
    current = [turn for turn in matches if turn.group == state.group]
    if current:
        return current[-1]
    if matches:
        return matches[-1]
    return None


def _chances_left(turn: GameTurn, commitments: frozenset[str]) -> int:
    return max(0, turn.chances - len(valid_guesses(turn, commitments)))


def _turn_marks(turn: GameTurn, commitments: frozenset[str]) -> list[bool]:
    return [attempt.correct for attempt in valid_guesses(turn, commitments)]


def _resolve_giftee_sync(
    manifest: DrawManifest,
    entry: EncryptedEntry,
    *,
    master_key: str,
    pbkdf2_iterations: int,
) -> str:
    """Decrypt one Santa's lock and return the recipient's participant id."""
    payload = decrypt_verified_fallback_payload_sync(
        manifest,
        entry,
        master_key=master_key,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    recipient = match_recipient_entry(manifest, payload)
    if recipient is None:
        raise ManifestStorageError(
            "Guessing-game pairing data does not match the active manifest.",
            retryable=False,
        )
    return recipient.giver_id


class _LazyGifteeLookup(Mapping[str, str]):
    """Decrypt only the Santa locks requested by the pure group-selection rules."""

    def __init__(self, manifest: DrawManifest, resolve: Callable[[EncryptedEntry], str]) -> None:
        self._resolve = resolve
        self._entries = _entry_by_id(manifest)
        self._resolved: dict[str, str] = {}

    def __getitem__(self, giver_id: str) -> str:
        if giver_id not in self._resolved:
            self._resolved[giver_id] = self._resolve(self._entries[giver_id])
        return self._resolved[giver_id]

    def __iter__(self) -> Iterator[str]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)


class GuessGameService:
    """Coordinate encrypted game state, pure rules and privacy-safe projections."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        repository: ManifestRepository,
        pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        """Bind one service to app cryptography and committed game storage."""
        self._settings = settings
        self._repository = repository
        self._pbkdf2_iterations = pbkdf2_iterations
        self._state_cache: dict[str, _CachedState] = {}
        self._giftee_cache: dict[str, str] = {}
        self._giftee_cache_fingerprint: tuple[str, str] | None = None
        self._mutation_lock = asyncio.Lock()
        self._giftee_lock = asyncio.Lock()

    async def _load(self, manifest: DrawManifest, *, use_cache: bool = True) -> _LoadedState:
        cached = self._state_cache.get(manifest.draw_id)
        if use_cache and cached is not None and time.monotonic() < cached.expires_at:
            return _LoadedState(cached.state, cached.revision)

        record = await self._repository.fetch_guess_game(manifest.draw_id)
        if record is None:
            state = GuessGameState()
            self._cache_state(manifest.draw_id, None, None, state)
            return _LoadedState(state, None)

        if (
            cached is not None
            and cached.revision == record.revision
            and cached.ciphertext == record.state_ciphertext
        ):
            self._cache_state(
                manifest.draw_id,
                cached.revision,
                cached.ciphertext,
                cached.state,
            )
            return _LoadedState(cached.state, record.revision)
        plaintext = await asyncio.to_thread(
            decrypt_game_state,
            record.state_ciphertext,
            master_key=self._settings.master_encryption_key.get_secret_value(),
            draw_id=manifest.draw_id,
            iterations=self._pbkdf2_iterations,
        )
        try:
            state = GuessGameState.model_validate_json(plaintext)
        except ValidationError:
            raise ManifestStorageError(
                "Stored guessing-game state is invalid.", retryable=False
            ) from None
        self._cache_state(
            manifest.draw_id,
            record.revision,
            record.state_ciphertext,
            state,
        )
        return _LoadedState(state, record.revision)

    def _cache_state(
        self,
        draw_id: str,
        revision: int | None,
        ciphertext: str | None,
        state: GuessGameState,
    ) -> None:
        self._state_cache[draw_id] = _CachedState(
            revision=revision,
            ciphertext=ciphertext,
            state=state,
            expires_at=time.monotonic() + GUESS_GAME_STATE_CACHE_SECONDS,
        )

    async def _mutate(
        self,
        manifest: DrawManifest,
        mutation: StateMutation,
    ) -> GuessGameState:
        async with self._mutation_lock:
            for _ in range(GUESS_GAME_CAS_RETRIES):
                loaded = await self._load(manifest, use_cache=False)
                updated = await mutation(loaded.state)
                if updated == loaded.state:
                    return updated
                ciphertext = await asyncio.to_thread(
                    encrypt_game_state,
                    updated.model_dump_json(),
                    master_key=self._settings.master_encryption_key.get_secret_value(),
                    draw_id=manifest.draw_id,
                    iterations=self._pbkdf2_iterations,
                )
                revision = (loaded.revision or 0) + 1
                record = EncryptedGameRecord(
                    draw_id=manifest.draw_id,
                    revision=revision,
                    state_ciphertext=ciphertext,
                )
                saved = await self._repository.save_guess_game(
                    record,
                    expected_revision=loaded.revision,
                )
                if saved:
                    self._cache_state(
                        manifest.draw_id,
                        revision,
                        ciphertext,
                        updated,
                    )
                    return updated
        raise ManifestStorageError("Guessing-game state changed too frequently.")

    def _project_turn(
        self,
        manifest: DrawManifest,
        turn: GameTurn,
        commitments: frozenset[str],
        *,
        include_names: bool,
    ) -> GuessGameView:
        entries = _entry_by_id(manifest)
        guesses: list[dict[str, object]] = []
        if include_names:
            for attempt in turn.guesses:
                entry = entries.get(attempt.guessed_giver_id)
                if attempt.guessed_commitment in commitments and entry is not None:
                    guesses.append({"name": entry.giver_name, "correct": attempt.correct})
        return {
            "status": turn_status(turn, commitments).value,
            "chances_left": _chances_left(turn, commitments),
            "guesses": guesses,
            "hints": [item.text for item in valid_hints(turn, commitments)],
            "hints_left": max(0, turn.chances - len(valid_hints(turn, commitments))),
        }

    def _board(
        self,
        manifest: DrawManifest,
        state: GuessGameState,
        commitments: frozenset[str],
    ) -> list[dict[str, object]]:
        entries = _entry_by_id(manifest)
        result: list[dict[str, object]] = []
        for turn in current_group_turns(state):
            entry = entries.get(turn.player_giver_id)
            if entry is None:
                continue
            result.append(
                {
                    "name": entry.giver_name,
                    "status": turn_status(turn, commitments).value,
                    "chances_left": _chances_left(turn, commitments),
                    "marks": _turn_marks(turn, commitments),
                }
            )
        return result

    def _shown_santa_name(
        self,
        manifest: DrawManifest,
        state: GuessGameState,
        viewer: str,
        commitments: frozenset[str],
    ) -> str | None:
        entries = _entry_by_id(manifest)
        turns = [turn for turn in state.turns if turn.player_giver_id == viewer]
        for turn in reversed(turns):
            santa_id = valid_shown_santa(turn, commitments)
            if santa_id is not None:
                entry = entries.get(santa_id)
                return entry.giver_name if entry is not None else None
        return None

    async def _giftee_id(self, manifest: DrawManifest, santa: str) -> str:
        entry = _entry_by_id(manifest).get(santa)
        if entry is None:
            raise GuessGameRuleError("Choose a participant from the active draw.")
        fingerprint = (manifest.draw_id, manifest.manifest_hash)
        if self._giftee_cache_fingerprint == fingerprint:
            cached = self._giftee_cache.get(santa)
            if cached is not None:
                return cached
        async with self._giftee_lock:
            if self._giftee_cache_fingerprint != fingerprint:
                self._giftee_cache.clear()
                self._giftee_cache_fingerprint = fingerprint
            cached = self._giftee_cache.get(santa)
            if cached is not None:
                return cached
            giftee = await asyncio.to_thread(self._giftee_resolver(manifest), entry)
            self._giftee_cache[santa] = giftee
            return giftee

    def _giftee_resolver(self, manifest: DrawManifest) -> Callable[[EncryptedEntry], str]:
        return partial(
            _resolve_giftee_sync,
            manifest,
            master_key=self._settings.master_encryption_key.get_secret_value(),
            pbkdf2_iterations=self._pbkdf2_iterations,
        )

    async def view(self, manifest: DrawManifest, viewer: str) -> GuessGameView:
        """Return the privacy-filtered participant view for one giver."""
        entries = _entry_by_id(manifest)
        if viewer not in entries:
            raise GuessGameRuleError("Choose a participant from the active draw.")
        loaded = await self._load(manifest)
        state = loaded.state
        commitments = _commitments(manifest)
        shown_santa = self._shown_santa_name(manifest, state, viewer, commitments)
        if not state.is_open:
            return {
                "is_open": False,
                "shown_santa": shown_santa,
                "player": None,
                "santa": None,
                "board": None,
            }

        player_turn = _latest_turn(state, viewer)
        if player_turn is not None and (player_turn.group != state.group or player_turn.skipped):
            player_turn = None
        finished = group_finished(state, commitments)
        giftee_id = None
        if player_turn is None:
            giftee_id = await self._giftee_id(manifest, viewer)
        santa_turn = _latest_turn(state, giftee_id) if giftee_id is not None else None
        if santa_turn is not None and (santa_turn.group != state.group or santa_turn.skipped):
            santa_turn = None
        player_view = (
            self._project_turn(
                manifest,
                player_turn,
                commitments,
                include_names=True,
            )
            if player_turn is not None
            else None
        )
        if player_view is not None:
            player_view.pop("hints_left")
        santa_view: GuessGameView | None = None
        if santa_turn is not None and giftee_id is not None:
            santa_view = self._project_turn(
                manifest,
                santa_turn,
                commitments,
                include_names=True,
            )
            santa_view = {
                "giftee_name": entries[giftee_id].giver_name,
                **santa_view,
            }
        board = (
            self._board(manifest, state, commitments)
            if (player_turn is None and santa_turn is None) or finished
            else None
        )
        return {
            "is_open": True,
            "shown_santa": shown_santa,
            "player": player_view,
            "santa": santa_view,
            "board": board,
        }

    async def guess(self, manifest: DrawManifest, viewer: str, guessed_id: str) -> GuessGameView:
        """Record one participant guess, decrypting only the guessed Santa lock."""
        entries = _entry_by_id(manifest)
        viewer_entry = entries.get(viewer)
        guessed_entry = entries.get(guessed_id)
        if viewer_entry is None or guessed_entry is None or viewer == guessed_id:
            raise GuessGameRuleError("Choose another participant from the active draw.")
        commitments = _commitments(manifest)

        async def mutation(state: GuessGameState) -> GuessGameState:
            apply_guess(
                state,
                viewer,
                guessed_id,
                guessed_entry.match_commitment_hash,
                False,
                commitments,
            )
            correct = await self._giftee_id(manifest, guessed_id) == viewer
            return apply_guess(
                state,
                viewer,
                guessed_id,
                guessed_entry.match_commitment_hash,
                correct,
                commitments,
            )

        await self._mutate(manifest, mutation)
        return await self.view(manifest, viewer)

    async def hint(self, manifest: DrawManifest, viewer: str, text: str) -> GuessGameView:
        """Add a hint to the viewer's giftee turn using the viewer's commitment."""
        entries = _entry_by_id(manifest)
        viewer_entry = entries.get(viewer)
        if viewer_entry is None:
            raise GuessGameRuleError("Choose a participant from the active draw.")
        commitments = _commitments(manifest)

        async def mutation(state: GuessGameState) -> GuessGameState:
            giftee_id = await self._giftee_id(manifest, viewer)
            return apply_hint(
                state,
                giftee_id,
                text,
                viewer_entry.match_commitment_hash,
                commitments,
            )

        await self._mutate(manifest, mutation)
        return await self.view(manifest, viewer)

    async def organiser_view(self, manifest: DrawManifest) -> GuessGameView:
        """Return fresh organizer settings and metadata without hints or guessed names."""
        loaded = await self._load(manifest, use_cache=False)
        state = loaded.state
        commitments = _commitments(manifest)
        entries = _entry_by_id(manifest)
        turns: list[dict[str, object]] = []
        for turn in state.turns:
            entry = entries.get(turn.player_giver_id)
            if entry is None:
                continue
            shown_id = valid_shown_santa(turn, commitments)
            shown_entry = entries.get(shown_id) if shown_id is not None else None
            turns.append(
                {
                    "player_giver_id": turn.player_giver_id,
                    "name": entry.giver_name,
                    "group": turn.group,
                    "status": turn_status(turn, commitments).value,
                    "chances_left": _chances_left(turn, commitments),
                    "marks": _turn_marks(turn, commitments),
                    "hint_count": len(valid_hints(turn, commitments)),
                    "hints_left": max(0, turn.chances - len(valid_hints(turn, commitments))),
                    "shown_santa_giver_id": shown_id,
                    "shown_santa_name": (
                        shown_entry.giver_name if shown_entry is not None else None
                    ),
                }
            )
        return {
            "is_open": state.is_open,
            "group_size": state.group_size,
            "chances": state.chances,
            "group": state.group,
            "max_group": max_group_size(len(manifest.entries)),
            "turns": turns,
        }

    async def start(self, manifest: DrawManifest) -> GuessGameView:
        """Open the game and return the committed organizer view."""

        async def mutation(state: GuessGameState) -> GuessGameState:
            return start_game(state)

        await self._mutate(manifest, mutation)
        return await self.organiser_view(manifest)

    async def end(self, manifest: DrawManifest) -> GuessGameView:
        """Close the game and return the committed organizer view."""

        async def mutation(state: GuessGameState) -> GuessGameState:
            return end_game(state)

        await self._mutate(manifest, mutation)
        return await self.organiser_view(manifest)

    async def set_settings(
        self,
        manifest: DrawManifest,
        group_size: int,
        chances: int,
    ) -> GuessGameView:
        """Update bounded settings and the current group's chances."""

        async def mutation(state: GuessGameState) -> GuessGameState:
            return apply_settings(state, len(manifest.entries), group_size, chances)

        await self._mutate(manifest, mutation)
        return await self.organiser_view(manifest)

    async def pick_next(self, manifest: DrawManifest) -> GuessGameView:
        """Pick the next group while decrypting only locks consulted by the rules."""
        participants = tuple(entry.giver_id for entry in manifest.entries)
        commitments = _commitments(manifest)

        async def mutation(state: GuessGameState) -> GuessGameState:
            lookup = _LazyGifteeLookup(manifest, self._giftee_resolver(manifest))
            return await asyncio.to_thread(
                apply_pick_next_group,
                state,
                participants,
                lookup,
                commitments,
            )

        await self._mutate(manifest, mutation)
        return await self.organiser_view(manifest)

    async def add_chance(self, manifest: DrawManifest, player: str) -> GuessGameView:
        """Add a chance and conditionally move an older turn into the current group."""
        commitments = _commitments(manifest)

        async def mutation(state: GuessGameState) -> GuessGameState:
            lookup = _LazyGifteeLookup(manifest, self._giftee_resolver(manifest))
            return await asyncio.to_thread(
                apply_add_chance,
                state,
                player,
                lookup,
                commitments,
            )

        await self._mutate(manifest, mutation)
        return await self.organiser_view(manifest)

    async def skip(self, manifest: DrawManifest, player: str) -> GuessGameView:
        """Skip one active current-group turn."""
        commitments = _commitments(manifest)

        async def mutation(state: GuessGameState) -> GuessGameState:
            return apply_skip(state, player, commitments)

        await self._mutate(manifest, mutation)
        return await self.organiser_view(manifest)

    async def show_santa(self, manifest: DrawManifest, player: str) -> GuessGameView:
        """Find and reveal the Santa for one missed turn."""
        loaded = await self._load(manifest, use_cache=False)
        commitments = _commitments(manifest)
        turn = _latest_turn(loaded.state, player)
        if turn is None or turn_status(turn, commitments) != GuessTurnStatus.MISSED:
            raise GuessGameRuleError("A Santa can be shown only after a missed turn.")
        santa = await asyncio.to_thread(
            self._find_santa_sync,
            manifest,
            player,
        )
        if santa is None:
            raise ManifestStorageError(
                "Guessing-game Santa lookup could not be resolved.",
                retryable=False,
            )

        async def mutation(state: GuessGameState) -> GuessGameState:
            return apply_show_santa(
                state,
                player,
                santa.giver_id,
                santa.match_commitment_hash,
                commitments,
            )

        await self._mutate(manifest, mutation)
        return await self.organiser_view(manifest)

    async def show_all_santas(self, manifest: DrawManifest) -> GuessGameView:
        """Reveal Santas for every missed turn from an earlier group."""
        loaded = await self._load(manifest, use_cache=False)
        commitments = _commitments(manifest)
        missed_players = {
            turn.player_giver_id
            for turn in loaded.state.turns
            if turn.group != loaded.state.group
            and turn_status(turn, commitments) == GuessTurnStatus.MISSED
        }
        if not missed_players:
            return await self.organiser_view(manifest)
        santas = await asyncio.to_thread(
            self._find_santas_sync,
            manifest,
            missed_players,
        )
        if not missed_players.issubset(santas):
            raise ManifestStorageError(
                "Guessing-game Santa lookup could not be resolved.",
                retryable=False,
            )

        async def mutation(state: GuessGameState) -> GuessGameState:
            updated = state
            for player in missed_players:
                santa = santas[player]
                updated = apply_show_santa(
                    updated,
                    player,
                    santa.giver_id,
                    santa.match_commitment_hash,
                    commitments,
                )
            return updated

        await self._mutate(manifest, mutation)
        return await self.organiser_view(manifest)

    def _find_santa_sync(self, manifest: DrawManifest, player: str) -> EncryptedEntry | None:
        return self._find_santas_sync(manifest, {player}).get(player)

    def _find_santas_sync(
        self,
        manifest: DrawManifest,
        players: set[str],
    ) -> dict[str, EncryptedEntry]:
        found: dict[str, EncryptedEntry] = {}
        unresolved = set(players)
        resolve = self._giftee_resolver(manifest)
        for santa in manifest.entries:
            giftee = resolve(santa)
            if giftee in unresolved:
                found[giftee] = santa
                unresolved.remove(giftee)
                if not unresolved:
                    break
        return found
