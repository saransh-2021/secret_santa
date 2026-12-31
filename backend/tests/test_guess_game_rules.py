"""Pure guessing-game rule contract tests."""

from __future__ import annotations

import pytest

from backend.constants import GuessTurnStatus
from backend.models.domain import (
    GameHint,
    GameTurn,
    GuessAttempt,
    GuessGameState,
)
from backend.services.guess_game_rules import (
    GuessGameRuleError,
    add_chance,
    end_game,
    guess,
    hint,
    pick_next_group,
    set_settings,
    show_santa,
    skip,
    start_game,
    turn_status,
)

VALID_COMMITMENT = "commitment-a"
SECOND_COMMITMENT = "commitment-b"
COMMITMENTS = frozenset({VALID_COMMITMENT, SECOND_COMMITMENT})


class _DeterministicRandom:
    """Reverse the candidate order without using a cryptographic random source."""

    @staticmethod
    def shuffle(values: list[str]) -> None:
        """Reverse values for deterministic greedy-selection coverage."""
        values.reverse()


def _turn(
    player: str,
    *,
    group: int = 1,
    chances: int = 3,
    guesses: tuple[GuessAttempt, ...] = (),
    hints: tuple[GameHint, ...] = (),
    skipped: bool = False,
    shown_santa_giver_id: str | None = None,
    shown_santa_commitment: str | None = None,
) -> GameTurn:
    """Build one turn without relying on storage or HTTP behavior."""
    return GameTurn(
        player_giver_id=player,
        group=group,
        chances=chances,
        skipped=skipped,
        guesses=guesses,
        hints=hints,
        shown_santa_giver_id=shown_santa_giver_id,
        shown_santa_commitment=shown_santa_commitment,
    )


def test_turn_status_chance_limit_repeated_guess_and_self_guess() -> None:
    """A turn is missed at its chance limit and rejects repeated or self guesses."""
    missed = GuessGameState(
        is_open=True,
        group_size=3,
        chances=1,
        group=1,
        turns=(_turn("p_001", chances=1),),
    )

    updated = guess(
        missed,
        "p_001",
        "p_002",
        SECOND_COMMITMENT,
        False,
        COMMITMENTS,
    )
    assert turn_status(updated.turns[0], COMMITMENTS) == GuessTurnStatus.MISSED

    with pytest.raises(GuessGameRuleError):
        guess(updated, "p_001", "p_003", VALID_COMMITMENT, False, COMMITMENTS)
    with pytest.raises(GuessGameRuleError):
        guess(updated, "p_001", "p_002", SECOND_COMMITMENT, False, COMMITMENTS)
    with pytest.raises(GuessGameRuleError):
        guess(updated, "p_001", "p_001", VALID_COMMITMENT, False, COMMITMENTS)


def test_solved_guess_is_valid_only_with_a_current_commitment() -> None:
    """A correct guess solves a turn, while a swapped commitment invalidates it."""
    state = GuessGameState(
        is_open=True,
        group=1,
        turns=(_turn("p_001", chances=3),),
    )
    solved = guess(state, "p_001", "p_002", SECOND_COMMITMENT, True, COMMITMENTS)
    assert turn_status(solved.turns[0], COMMITMENTS) == GuessTurnStatus.SOLVED

    swapped_commitments = frozenset({VALID_COMMITMENT})
    assert turn_status(solved.turns[0], swapped_commitments) == GuessTurnStatus.ACTIVE


def test_bonus_chance_limit_move_and_one_role_guard() -> None:
    """Bonus chances stop at ten and only move an older turn into a valid role set."""
    current = GuessGameState(
        is_open=True,
        group=2,
        chances=3,
        turns=(
            _turn("p_001", group=1, chances=3),
            _turn("p_002", group=2, chances=3),
        ),
    )
    giftees = {"p_001": "p_003", "p_002": "p_004", "p_003": "p_001", "p_004": "p_002"}

    moved = add_chance(current, "p_001", giftees, COMMITMENTS)
    assert moved.turns[0].group == 2
    assert moved.turns[0].chances == 4

    full = moved.model_copy(
        update={"turns": tuple(turn.model_copy(update={"chances": 10}) for turn in moved.turns)}
    )
    with pytest.raises(GuessGameRuleError):
        add_chance(full, "p_001", giftees, COMMITMENTS)

    mutual = GuessGameState(
        is_open=True,
        group=2,
        chances=3,
        turns=(
            _turn("p_001", group=1, chances=3),
            _turn("p_002", group=2, chances=3),
        ),
    )
    mutual_giftees = {"p_001": "p_002", "p_002": "p_001"}
    with pytest.raises(GuessGameRuleError):
        add_chance(mutual, "p_001", mutual_giftees, COMMITMENTS)


def test_settings_bounds_group_size_and_chances() -> None:
    """Group size follows participant count and chances stay below ten."""
    state = GuessGameState()

    small = set_settings(state, 3, 0, 11)
    assert (small.group_size, small.chances) == (1, 10)

    medium = set_settings(state, 6, 9, 2)
    assert (medium.group_size, medium.chances) == (2, 2)


def test_pick_next_group_enforces_one_role_and_participant_cap() -> None:
    """Greedy selection respects the one-role rule and participant-count cap."""
    state = GuessGameState(
        is_open=True,
        group=1,
        group_size=2,
        chances=3,
        turns=(_turn("p_001", skipped=True),),
    )
    giftees = {
        "p_001": "p_002",
        "p_002": "p_001",
        "p_003": "p_004",
        "p_004": "p_003",
    }

    picked = pick_next_group(
        state,
        ("p_001", "p_002", "p_003", "p_004"),
        giftees,
        COMMITMENTS,
        _DeterministicRandom(),
    )
    assert picked.group == 2
    players = {turn.player_giver_id for turn in picked.turns if turn.group == 2}
    assert players == {"p_004"}


def test_skip_only_active_current_turn_and_start_end_keep_turns() -> None:
    """Skip has a strict active/current-group scope and lifecycle does not erase turns."""
    active = GuessGameState(is_open=True, group=1, turns=(_turn("p_001"),))
    skipped = skip(active, "p_001", COMMITMENTS)
    assert skipped.turns[0].skipped is True
    assert turn_status(skipped.turns[0], COMMITMENTS) == GuessTurnStatus.SKIPPED

    with pytest.raises(GuessGameRuleError):
        skip(skipped, "p_001", COMMITMENTS)

    missed = GuessGameState(
        is_open=True,
        group=1,
        turns=(
            _turn(
                "p_001",
                chances=1,
                guesses=(GuessAttempt("p_002", SECOND_COMMITMENT, False),),
            ),
        ),
    )
    solved = GuessGameState(
        is_open=True,
        group=1,
        turns=(
            _turn(
                "p_001",
                guesses=(GuessAttempt("p_002", SECOND_COMMITMENT, True),),
            ),
        ),
    )
    with pytest.raises(GuessGameRuleError):
        skip(missed, "p_001", COMMITMENTS)
    with pytest.raises(GuessGameRuleError):
        skip(solved, "p_001", COMMITMENTS)

    started = start_game(skipped)
    ended = end_game(started)
    assert ended.is_open is False
    assert ended.turns == skipped.turns


def test_show_santa_is_missed_only_and_commitment_bound() -> None:
    """Only missed turns reveal a Santa with a commitment still in the manifest."""
    missed_turn = _turn(
        "p_001",
        chances=1,
        guesses=(GuessAttempt("p_002", SECOND_COMMITMENT, False),),
    )
    missed = GuessGameState(is_open=True, group=1, turns=(missed_turn,))

    shown = show_santa(missed, "p_001", "p_003", VALID_COMMITMENT, COMMITMENTS)
    assert shown.turns[0].shown_santa_giver_id == "p_003"
    assert shown.turns[0].shown_santa_commitment == VALID_COMMITMENT

    unchanged = show_santa(shown, "p_001", "p_004", "swapped", COMMITMENTS)
    assert unchanged == shown

    with pytest.raises(GuessGameRuleError):
        show_santa(
            GuessGameState(is_open=True, group=1, turns=(_turn("p_001"),)),
            "p_001",
            "p_003",
            VALID_COMMITMENT,
            COMMITMENTS,
        )


def test_hint_cleaning_limit_and_commitment_invalidation() -> None:
    """Hints are cleaned, bounded, chance-limited, and ignored after a swap."""
    state = GuessGameState(
        is_open=True,
        group=1,
        chances=2,
        turns=(_turn("p_001", chances=2),),
    )

    cleaned = hint(state, "p_001", "  A\n clue\tfor\x00johndoe  ", VALID_COMMITMENT, COMMITMENTS)
    assert cleaned.turns[0].hints == (GameHint("A clue forjohndoe", VALID_COMMITMENT),)
    format_controls = hint(
        state,
        "p_001",
        "A\u200b clue\u202e",
        VALID_COMMITMENT,
        COMMITMENTS,
    )
    assert format_controls.turns[0].hints == (GameHint("A clue", VALID_COMMITMENT),)

    cleaned_again = hint(cleaned, "p_001", "second clue", VALID_COMMITMENT, COMMITMENTS)
    assert len(cleaned_again.turns[0].hints) == 2
    with pytest.raises(GuessGameRuleError):
        hint(cleaned_again, "p_001", "third clue", VALID_COMMITMENT, COMMITMENTS)

    swapped = hint(cleaned, "p_001", "old clue", "swapped", COMMITMENTS)
    assert swapped == cleaned

    with pytest.raises(GuessGameRuleError):
        hint(state, "p_001", "\n\t ", VALID_COMMITMENT, COMMITMENTS)
