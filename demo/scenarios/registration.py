"""Registration and setup starting points for the local demo."""

from __future__ import annotations

from demo.scenarios.contract import ScenarioAction, ScenarioSpec, SeedContext, seed_registrations

_GROUP = "1. Registration & import"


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
        "Start with an empty event",
        _GROUP,
        "No signups exist and no draw is active. Registration is open.",
        "Register the first fictional participant from scratch.",
        ScenarioAction("Open participant registration", "/register"),
        _empty,
    ),
    ScenarioSpec(
        "registration-open",
        "Registration still open",
        _GROUP,
        "Registration is open with six fictional signups and no draw yet.",
        (
            "Register a fictional participant, copy the registration PIN to edit details, "
            "then inspect Setup."
        ),
        ScenarioAction("Open participant registration", "/register"),
        _open,
    ),
    ScenarioSpec(
        "registration-closed",
        "Registration locked",
        _GROUP,
        "Registration is closed with six fictional signups and no draw yet.",
        (
            "Rename or remove a signup in Setup before initializing the first draw from the "
            "locked roster."
        ),
        ScenarioAction("Open organizer setup", "/setup"),
        _closed,
    ),
    ScenarioSpec(
        "spreadsheet-import",
        "Spreadsheet setup ready",
        _GROUP,
        "No signups or draw exist; a production-format sample workbook is available.",
        "Download the sample workbook, upload it in Setup, and verify the validation feedback.",
        ScenarioAction("Open organizer setup", "/setup"),
        _empty,
        sample_workbook=True,
    ),
)
