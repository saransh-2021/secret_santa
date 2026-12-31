"""Ordered, additive registry for local demo starting points."""

from __future__ import annotations

import importlib

from demo.constants import CLIENT_SCENARIO_IDS as CLIENT_SCENARIO_IDS
from demo.constants import DEFAULT_SCENARIO as DEFAULT_SCENARIO
from demo.constants import SCENARIO_MODULES as SCENARIO_MODULES
from demo.constants import ScenarioCatalog as ScenarioCatalog
from demo.scenarios.contract import ScenarioSpec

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


def list_scenarios(
    catalog: ScenarioCatalog = ScenarioCatalog.CLIENT,
) -> tuple[ScenarioSpec, ...]:
    """Return built-in scenarios available in the selected catalog plus extensions."""
    visible = set(CLIENT_SCENARIO_IDS)
    built_in = (
        SCENARIOS
        if catalog is ScenarioCatalog.DEVELOPER
        else tuple(scenario for scenario in SCENARIOS if scenario.scenario_id in visible)
    )
    known = {scenario.scenario_id for scenario in SCENARIOS}
    return built_in + tuple(
        scenario for scenario_id, scenario in _RUNTIME_SCENARIOS.items() if scenario_id not in known
    )


def get_scenario(
    scenario_id: str,
    catalog: ScenarioCatalog = ScenarioCatalog.DEVELOPER,
) -> ScenarioSpec:
    """Return one scenario only when it belongs to the selected catalog."""
    for scenario in list_scenarios(catalog):
        if scenario.scenario_id == scenario_id:
            return scenario
    raise KeyError(f"Unknown demo scenario '{scenario_id}'.")


def register_scenario(scenario: ScenarioSpec) -> None:
    """Register one extension spec without editing core demo modules."""
    if any(existing.scenario_id == scenario.scenario_id for existing in SCENARIOS):
        raise ValueError(f"Demo scenario '{scenario.scenario_id}' is already registered.")
    if scenario.scenario_id in _RUNTIME_SCENARIOS:
        raise ValueError(f"Demo scenario '{scenario.scenario_id}' is already registered.")
    _RUNTIME_SCENARIOS[scenario.scenario_id] = scenario


def unregister_scenario(scenario_id: str) -> None:
    """Remove a runtime-only spec; used by optional plug-in teardown and tests."""
    _RUNTIME_SCENARIOS.pop(scenario_id, None)
