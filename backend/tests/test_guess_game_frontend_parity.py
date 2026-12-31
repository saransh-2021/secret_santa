"""Keep participant guessing-game frontend values aligned with backend owners."""

from backend.constants import GUESS_GAME_HINT_MAX_LENGTH, GuessTurnStatus
from backend.tests.test_code_health_guards import (
    _assert_cross_runtime_set,
    _camel_case_name,
    _mapping,
    _run_node_json,
)


def test_participant_guess_game_values_match_python_owners() -> None:
    """Guard turn statuses and the hint limit across JavaScript and Python."""
    payload = _run_node_json(
        """
        const router = await import('./src/app/router.js')
        console.log(JSON.stringify({
          hintLimit: router.guessGameHintMaxLength,
          turnStatus: router.guessGameTurnStatus,
        }))
        """
    )

    assert payload["hintLimit"] == GUESS_GAME_HINT_MAX_LENGTH
    frontend_status = _mapping(payload, "turnStatus")
    _assert_cross_runtime_set(
        "guess-game turn status values",
        set(frontend_status.values()),
        {status.value for status in GuessTurnStatus},
    )
    _assert_cross_runtime_set(
        "guess-game turn status keys",
        set(frontend_status),
        {_camel_case_name(status.name) for status in GuessTurnStatus},
    )
