"""Pure rules for the guessing-game aggregate."""

from __future__ import annotations

import secrets
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Protocol

from backend.constants import (
    GUESS_GAME_HINT_MAX_LENGTH,
    GUESS_GAME_MAX_CHANCES,
    GUESS_GAME_MAX_GROUP_DIVISOR,
    GuessTurnStatus,
)
from backend.models.domain import GameHint, GameTurn, GuessAttempt, GuessGameState


class RandomSource(Protocol):
    """Minimal shuffle contract used for deterministic group selection."""

    def shuffle(self, values: list[str]) -> None:
        """Randomize candidate order in place."""


class GuessGameRuleError(ValueError):
    """Raised with one safe message when a game rule rejects an action."""


class InvalidGuessGameHintError(GuessGameRuleError):
    """Raised when normalized hint input is outside the accepted bounds."""


def valid_guesses(turn: GameTurn, commitments: frozenset[str]) -> tuple[GuessAttempt, ...]:
    """Return only guesses bound to commitments still present in the manifest."""
    return tuple(attempt for attempt in turn.guesses if attempt.guessed_commitment in commitments)


def valid_hints(turn: GameTurn, commitments: frozenset[str]) -> tuple[GameHint, ...]:
    """Return only hints bound to commitments still present in the manifest."""
    return tuple(item for item in turn.hints if item.santa_commitment in commitments)


def valid_shown_santa(turn: GameTurn, commitments: frozenset[str]) -> str | None:
    """Return a shown Santa only while its commitment remains valid."""
    if (
        turn.shown_santa_giver_id is not None
        and turn.shown_santa_commitment is not None
        and turn.shown_santa_commitment in commitments
    ):
        return turn.shown_santa_giver_id
    return None


def turn_status(turn: GameTurn, commitments: frozenset[str]) -> GuessTurnStatus:
    """Derive one turn's status from commitment-valid stored actions."""
    if turn.skipped:
        return GuessTurnStatus.SKIPPED
    guesses = valid_guesses(turn, commitments)
    if any(attempt.correct for attempt in guesses):
        return GuessTurnStatus.SOLVED
    if len(guesses) >= turn.chances:
        return GuessTurnStatus.MISSED
    return GuessTurnStatus.ACTIVE


def current_group_turns(state: GuessGameState) -> tuple[GameTurn, ...]:
    """Return the turns assigned to the current group."""
    return tuple(turn for turn in state.turns if turn.group == state.group)


def group_finished(state: GuessGameState, commitments: frozenset[str]) -> bool:
    """Return whether the current group has no active turns."""
    return all(
        turn_status(turn, commitments) != GuessTurnStatus.ACTIVE
        for turn in current_group_turns(state)
    )


def start_game(state: GuessGameState) -> GuessGameState:
    """Open the game without discarding historical turns."""
    return state.model_copy(update={"is_open": True})


def end_game(state: GuessGameState) -> GuessGameState:
    """Close the game without discarding historical turns."""
    return state.model_copy(update={"is_open": False})


def max_group_size(participant_count: int) -> int:
    """Return the largest group allowed for a draw of this size."""
    return max(1, participant_count // GUESS_GAME_MAX_GROUP_DIVISOR)


def set_settings(
    state: GuessGameState,
    participant_count: int,
    group_size: int,
    chances: int,
) -> GuessGameState:
    """Clamp game settings and update chances for the current group only."""
    bounded_group_size = min(max(1, group_size), max_group_size(participant_count))
    bounded_chances = min(max(1, chances), GUESS_GAME_MAX_CHANCES)
    turns = tuple(
        turn.model_copy(update={"chances": bounded_chances}) if turn.group == state.group else turn
        for turn in state.turns
    )
    return state.model_copy(
        update={
            "group_size": bounded_group_size,
            "chances": bounded_chances,
            "turns": turns,
        }
    )


def _roles_compatible(
    candidate: str,
    members: Sequence[str],
    giftee_by_santa: Mapping[str, str],
) -> bool:
    candidate_giftee = giftee_by_santa.get(candidate)
    if candidate_giftee is None:
        raise GuessGameRuleError("The game cannot resolve a participant pairing.")
    for member in members:
        member_giftee = giftee_by_santa.get(member)
        if member_giftee is None:
            raise GuessGameRuleError("The game cannot resolve a participant pairing.")
        if candidate_giftee == member or member_giftee == candidate:
            return False
    return True


def pick_next_group(
    state: GuessGameState,
    participant_giver_ids: Sequence[str],
    giftee_by_santa: Mapping[str, str],
    commitments: frozenset[str],
    random_source: RandomSource | None = None,
) -> GuessGameState:
    """Choose one compatible next group using randomized greedy selection."""
    if not state.is_open:
        raise GuessGameRuleError("Open the game before choosing a group.")
    if not group_finished(state, commitments):
        raise GuessGameRuleError("The current group is still active.")

    candidates = []
    for giver_id in dict.fromkeys(participant_giver_ids):
        prior = tuple(turn for turn in state.turns if turn.player_giver_id == giver_id)
        if not prior or all(turn.skipped for turn in prior):
            candidates.append(giver_id)
    randomizer = random_source or secrets.SystemRandom()
    randomizer.shuffle(candidates)

    limit = min(state.group_size, max_group_size(len(participant_giver_ids)))
    selected: list[str] = []
    for candidate in candidates:
        if len(selected) >= limit:
            break
        if _roles_compatible(candidate, selected, giftee_by_santa):
            selected.append(candidate)
    if not selected:
        raise GuessGameRuleError("There are no eligible participants left to play.")

    selected_set = set(selected)
    retained = tuple(
        turn for turn in state.turns if turn.player_giver_id not in selected_set or not turn.skipped
    )
    new_group = state.group + 1
    additions = tuple(
        GameTurn(
            player_giver_id=player,
            group=new_group,
            chances=state.chances,
        )
        for player in selected
    )
    return state.model_copy(
        update={
            "group": new_group,
            "turns": retained + additions,
        }
    )


def _selected_turn_index(state: GuessGameState, player: str) -> int | None:
    matches = [index for index, turn in enumerate(state.turns) if turn.player_giver_id == player]
    if not matches:
        return None
    current = [index for index in matches if state.turns[index].group == state.group]
    if current:
        return current[-1]
    active_history = [index for index in matches if not state.turns[index].skipped]
    return active_history[-1] if active_history else matches[-1]


def _replace_turn(state: GuessGameState, index: int, replacement: GameTurn) -> GuessGameState:
    turns = list(state.turns)
    turns[index] = replacement
    return state.model_copy(update={"turns": tuple(turns)})


def add_chance(
    state: GuessGameState,
    player: str,
    giftee_by_santa: Mapping[str, str],
    commitments: frozenset[str],
) -> GuessGameState:
    """Add one chance and move an older eligible turn into the current group."""
    index = _selected_turn_index(state, player)
    if index is None:
        raise GuessGameRuleError("That participant does not have a game turn.")
    turn = state.turns[index]
    status = turn_status(turn, commitments)
    if status in {GuessTurnStatus.SOLVED, GuessTurnStatus.SKIPPED}:
        raise GuessGameRuleError("This turn cannot receive another chance.")
    if valid_shown_santa(turn, commitments) is not None:
        raise GuessGameRuleError("This turn has already shown its Santa.")
    if turn.chances >= GUESS_GAME_MAX_CHANCES:
        raise GuessGameRuleError("This turn already has the maximum chances.")
    if turn.group != state.group:
        members = [
            current.player_giver_id for current in current_group_turns(state) if not current.skipped
        ]
        if not _roles_compatible(player, members, giftee_by_santa):
            raise GuessGameRuleError("That participant conflicts with the current group.")
    updated = turn.model_copy(update={"group": state.group, "chances": turn.chances + 1})
    return _replace_turn(state, index, updated)


def skip(
    state: GuessGameState,
    player: str,
    commitments: frozenset[str],
) -> GuessGameState:
    """Skip one active turn in the current group."""
    index = _selected_turn_index(state, player)
    if index is None:
        raise GuessGameRuleError("That participant does not have a current turn.")
    turn = state.turns[index]
    if turn.group != state.group or turn_status(turn, commitments) != GuessTurnStatus.ACTIVE:
        raise GuessGameRuleError("Only an active current turn can be skipped.")
    return _replace_turn(state, index, turn.model_copy(update={"skipped": True}))


def show_santa(
    state: GuessGameState,
    player: str,
    santa_id: str,
    santa_commitment: str,
    commitments: frozenset[str],
) -> GuessGameState:
    """Reveal one Santa after a missed turn while the commitment remains valid."""
    if santa_commitment not in commitments:
        return state
    index = _selected_turn_index(state, player)
    if index is None:
        raise GuessGameRuleError("That participant does not have a game turn.")
    turn = state.turns[index]
    if turn_status(turn, commitments) != GuessTurnStatus.MISSED:
        raise GuessGameRuleError("A Santa can be shown only after a missed turn.")
    return _replace_turn(
        state,
        index,
        turn.model_copy(
            update={
                "shown_santa_giver_id": santa_id,
                "shown_santa_commitment": santa_commitment,
            }
        ),
    )


def guess(
    state: GuessGameState,
    player: str,
    guessed: str,
    guessed_commitment: str,
    correct: bool,
    commitments: frozenset[str],
) -> GuessGameState:
    """Record one commitment-valid guess for an active current turn."""
    if guessed_commitment not in commitments:
        return state
    if not state.is_open:
        raise GuessGameRuleError("The game is closed.")
    index = _selected_turn_index(state, player)
    if index is None:
        raise GuessGameRuleError("It is not your turn.")
    turn = state.turns[index]
    if turn.group != state.group or turn_status(turn, commitments) != GuessTurnStatus.ACTIVE:
        raise GuessGameRuleError("It is not your active turn.")
    if not guessed or guessed == player:
        raise GuessGameRuleError("Choose another participant.")
    if any(attempt.guessed_giver_id == guessed for attempt in valid_guesses(turn, commitments)):
        raise GuessGameRuleError("That participant has already been guessed.")
    attempt = GuessAttempt(guessed, guessed_commitment, correct)
    return _replace_turn(
        state,
        index,
        turn.model_copy(update={"guesses": (*turn.guesses, attempt)}),
    )


def _clean_hint(text: str) -> str:
    without_controls = "".join(
        character
        for character in text
        if character.isspace() or unicodedata.category(character) not in {"Cc", "Cf"}
    )
    return " ".join(without_controls.split())


def hint(
    state: GuessGameState,
    player: str,
    text: str,
    santa_commitment: str,
    commitments: frozenset[str],
) -> GuessGameState:
    """Record one cleaned, bounded hint for an active current turn."""
    if santa_commitment not in commitments:
        return state
    if not state.is_open:
        raise GuessGameRuleError("The game is closed.")
    index = _selected_turn_index(state, player)
    if index is None:
        raise GuessGameRuleError("It is not your turn.")
    turn = state.turns[index]
    if turn.group != state.group or turn_status(turn, commitments) != GuessTurnStatus.ACTIVE:
        raise GuessGameRuleError("It is not your active turn.")
    if len(valid_hints(turn, commitments)) >= turn.chances:
        raise GuessGameRuleError("This turn has no hint slots left.")
    cleaned = _clean_hint(text)
    if not cleaned or len(cleaned) > GUESS_GAME_HINT_MAX_LENGTH:
        raise InvalidGuessGameHintError(
            f"A hint must contain 1 to {GUESS_GAME_HINT_MAX_LENGTH} characters."
        )
    game_hint = GameHint(cleaned, santa_commitment)
    return _replace_turn(
        state,
        index,
        turn.model_copy(update={"hints": (*turn.hints, game_hint)}),
    )
