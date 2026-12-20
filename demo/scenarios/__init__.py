"""Ordered, additive registry for local demo starting points."""

from __future__ import annotations

import importlib
from typing import Final

from demo.scenarios.contract import ScenarioSpec

SCENARIO_MODULES: Final[tuple[str, ...]] = (
    "demo.scenarios.registration",
    "demo.scenarios.draw_setup",
    "demo.scenarios.invitations",
    "demo.scenarios.unwrap",
    "demo.scenarios.follow_up",
    "demo.scenarios.dispatch",
    "demo.scenarios.receipt",
    "demo.scenarios.email_queue",
    "demo.scenarios.event_close",
)
DEFAULT_SCENARIO = "ready-to-unwrap"
_RUNTIME_SCENARIOS: dict[str, ScenarioSpec] = {}


def _module_scenarios() -> tuple[ScenarioSpec, ...]:
    """Load each scenario module in its approved workflow order."""
    found: list[ScenarioSpec] = []
    for module_name in SCENARIO_MODULES:
        module = importlib.import_module(module_name)
        scenarios = getattr(module, "SCENARIOS", ())
        if not isinstance(scenarios, tuple) or not all(
            isinstance(scenario, ScenarioSpec) for scenario in scenarios
        ):
            raise TypeError(f"{module_name}.SCENARIOS must be a tuple[ScenarioSpec, ...].")
        found.extend(scenarios)
    return tuple(found)


SCENARIOS = _module_scenarios()


def list_scenarios() -> tuple[ScenarioSpec, ...]:
    """Return built-in scenarios followed by dynamically registered feature specs."""
    built_in = {scenario.scenario_id for scenario in SCENARIOS}
    return SCENARIOS + tuple(
        scenario
        for scenario_id, scenario in _RUNTIME_SCENARIOS.items()
        if scenario_id not in built_in
    )


def get_scenario(scenario_id: str) -> ScenarioSpec:
    """Return one built-in or registered scenario, refusing unknown ids."""
    for scenario in list_scenarios():
        if scenario.scenario_id == scenario_id:
            return scenario
    raise KeyError(f"Unknown demo scenario '{scenario_id}'.")


def register_scenario(scenario: ScenarioSpec) -> None:
    """Register one feature-branch spec without rewriting core demo modules."""
    if any(existing.scenario_id == scenario.scenario_id for existing in list_scenarios()):
        raise ValueError(f"Demo scenario '{scenario.scenario_id}' is already registered.")
    _RUNTIME_SCENARIOS[scenario.scenario_id] = scenario


def unregister_scenario(scenario_id: str) -> None:
    """Remove a runtime-only spec; used by optional plug-in teardown and tests."""
    _RUNTIME_SCENARIOS.pop(scenario_id, None)
