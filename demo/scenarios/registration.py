"""Registration and setup starting points for the local demo."""

from __future__ import annotations

from demo.scenarios.contract import ScenarioAction, ScenarioSpec, SeedContext, seed_registrations

_GROUP = "Registration and setup"


async def _empty(_context: SeedContext) -> None:
    """Leave registrations and draw state empty."""


async def _open(context: SeedContext) -> None:
    """Open registration with the shared fictional roster present."""
    await seed_registrations(context, registration_open=True)


async def _closed(context: SeedContext) -> None:
    """Close registration after persisting the shared roster."""
    await seed_registrations(context, registration_open=False)


SCENARIOS = (
    ScenarioSpec(
        "start-empty",
        "Start empty",
        _GROUP,
        "No signups or active draw.",
        "Register the first participant from scratch.",
        ScenarioAction("Open participant registration", "/register"),
        _empty,
    ),
    ScenarioSpec(
        "registration-open",
        "Registration open",
        _GROUP,
        "Six fictional signups are ready.",
        "Add a late participant, then preview or export the roster.",
        ScenarioAction("Open participant registration", "/register"),
        _open,
    ),
    ScenarioSpec(
        "registration-closed",
        "Registration closed",
        _GROUP,
        "Six signups are locked before the draw.",
        "Open registration again or initialize the draw.",
        ScenarioAction("Open organizer setup", "/"),
        _closed,
    ),
    ScenarioSpec(
        "spreadsheet-import",
        "Spreadsheet import",
        _GROUP,
        "The setup page starts with no signups.",
        "Download the sample workbook, upload it, and retry one invalid row.",
        ScenarioAction("Open organizer setup", "/"),
        _empty,
        sample_workbook=True,
    ),
)
