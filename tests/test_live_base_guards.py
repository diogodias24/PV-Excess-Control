"""Regression guards for the fixes that are live on the owner's HA (live base 0.3.0).

The trip-planner payload must carry these byte for byte:
- a stopped dynamic-current appliance needs the instant AND the averaged
  excess to clear the minimum before it starts, and shed never starts it.
- the battery discharge write is clamped into the entity's own range.
- ``helpers.clamp_to_entity_range``.
If any of these is reverted (for example by building on a stale base), a test here fails.
"""
from __future__ import annotations

import asyncio

import pytest

from custom_components.pv_excess_control.const import (
    CONF_BATTERY_MAX_DISCHARGE_DEFAULT,
    CONF_BATTERY_MAX_DISCHARGE_ENTITY,
    CONF_CONTROLLER_INTERVAL,
    CONF_FORECAST_PROVIDER,
    CONF_GRID_EXPORT,
    CONF_GRID_VOLTAGE,
    CONF_LOAD_POWER,
    CONF_PLANNER_INTERVAL,
    CONF_PV_POWER,
    CONF_TARIFF_PROVIDER,
    DEFAULT_CONTROLLER_INTERVAL,
    DEFAULT_GRID_VOLTAGE,
    DEFAULT_PLANNER_INTERVAL,
    ForecastProvider as ForecastProviderEnum,
    TariffProvider as TariffProviderEnum,
)
from custom_components.pv_excess_control.helpers import (
    DISCHARGE_FALLBACK_MAX,
    DISCHARGE_FALLBACK_MIN,
    clamp_to_entity_range,
)
from custom_components.pv_excess_control.models import (
    Action,
    BatteryDischargeAction,
    ControlDecision,
)
from tests.test_init import MockState, _make_config_entry, _make_coordinator
from tests.test_optimizer import (
    _empty_plan,
    _make_appliance,
    _make_power,
    _make_state,
    _make_tariff,
    _optimizer_for_tests,
)


# ---------------------------------------------------------------------------
# helpers.clamp_to_entity_range
# ---------------------------------------------------------------------------

class TestClampToEntityRange:
    def test_inside_range_is_unchanged(self):
        assert clamp_to_entity_range(5.0, 0, 10) == 5.0

    def test_above_max_is_clamped_to_max(self):
        assert clamp_to_entity_range(12.0, 0, 10) == 10.0

    def test_below_min_is_clamped_to_min(self):
        assert clamp_to_entity_range(-3.0, 1, 10) == 1.0

    def test_string_attributes_are_parsed(self):
        assert clamp_to_entity_range(12.0, "0", "6.5") == 6.5

    def test_missing_bounds_use_default_fallback(self):
        assert (DISCHARGE_FALLBACK_MIN, DISCHARGE_FALLBACK_MAX) == (0.0, 10.0)
        assert clamp_to_entity_range(12.0, None, None) == 10.0
        assert clamp_to_entity_range(-1.0, None, None) == 0.0

    def test_non_numeric_bound_falls_back_per_side(self):
        assert clamp_to_entity_range(12.0, "unknown", 8) == 8.0
        assert clamp_to_entity_range(-2.0, "unknown", 8) == 0.0
        assert clamp_to_entity_range(12.0, 2, "n/a") == 10.0

    def test_fallback_none_leaves_missing_side_unclamped(self):
        assert clamp_to_entity_range(12000.0, None, None, None) == 12000.0
        assert clamp_to_entity_range(12000.0, 0, None, None) == 12000.0
        assert clamp_to_entity_range(12000.0, None, 5000, None) == 5000.0

    def test_inverted_range_is_ignored(self):
        assert clamp_to_entity_range(7.0, 10, 2, None) == 7.0
        assert clamp_to_entity_range(12.0, 10, 2) == 10.0  # falls back to 0-10


# ---------------------------------------------------------------------------
# discharge target is clamped into the entity's range on write
# ---------------------------------------------------------------------------

_DISCHARGE = "number.battery_max_discharge"


def _discharge_coordinator(attrs: dict, default_watts: float | None = None):
    data = {
        CONF_PV_POWER: "sensor.pv_power",
        CONF_GRID_EXPORT: "sensor.grid_export",
        CONF_LOAD_POWER: "sensor.load_power",
        CONF_GRID_VOLTAGE: DEFAULT_GRID_VOLTAGE,
        CONF_CONTROLLER_INTERVAL: DEFAULT_CONTROLLER_INTERVAL,
        CONF_PLANNER_INTERVAL: DEFAULT_PLANNER_INTERVAL,
        CONF_TARIFF_PROVIDER: TariffProviderEnum.NONE,
        CONF_FORECAST_PROVIDER: ForecastProviderEnum.NONE,
        CONF_BATTERY_MAX_DISCHARGE_ENTITY: _DISCHARGE,
    }
    if default_watts is not None:
        data[CONF_BATTERY_MAX_DISCHARGE_DEFAULT] = default_watts
    return _make_coordinator(
        states={_DISCHARGE: MockState("5.0", attrs)}, entry=_make_config_entry(data=data),
    )


def _write(coord, action: BatteryDischargeAction) -> list[dict]:
    asyncio.get_event_loop().run_until_complete(coord._apply_battery_discharge_limit(action))
    return [c[2] for c in coord.hass.services.calls if c[1] == "set_value"]


class TestDischargeTargetClamp:
    def test_override_above_entity_max_is_clamped_to_entity_max(self):
        coord = _discharge_coordinator({"unit_of_measurement": "kW", "min": 0, "max": 10})
        writes = _write(coord, BatteryDischargeAction(should_limit=True, max_discharge_watts=12000.0))
        assert writes == [{"entity_id": _DISCHARGE, "value": 10.0}]

    def test_restore_default_above_entity_max_is_clamped(self):
        coord = _discharge_coordinator(
            {"unit_of_measurement": "kW", "min": 0, "max": 8}, default_watts=12000.0,
        )
        writes = _write(coord, BatteryDischargeAction(should_limit=False))
        assert writes == [{"entity_id": _DISCHARGE, "value": 8.0}]

    def test_kw_entity_without_range_falls_back_to_zero_ten(self):
        coord = _discharge_coordinator({"unit_of_measurement": "kW"})
        writes = _write(coord, BatteryDischargeAction(should_limit=True, max_discharge_watts=15000.0))
        assert writes == [{"entity_id": _DISCHARGE, "value": 10.0}]

    def test_value_inside_range_is_written_unchanged(self):
        coord = _discharge_coordinator({"unit_of_measurement": "kW", "min": 0, "max": 10})
        writes = _write(coord, BatteryDischargeAction(should_limit=True, max_discharge_watts=3000.0))
        assert writes == [{"entity_id": _DISCHARGE, "value": 3.0}]

    def test_watt_entity_without_range_is_not_clamped(self):
        coord = _discharge_coordinator({"unit_of_measurement": "W"})
        writes = _write(coord, BatteryDischargeAction(should_limit=True, max_discharge_watts=12000.0))
        assert writes == [{"entity_id": _DISCHARGE, "value": 12000.0}]

    def test_amp_entity_is_clamped_to_its_own_max(self):
        coord = _discharge_coordinator({"unit_of_measurement": "A", "min": 0, "max": 50})
        writes = _write(coord, BatteryDischargeAction(should_limit=True, max_discharge_watts=20000.0))
        assert writes == [{"entity_id": _DISCHARGE, "value": 50.0}]


# ---------------------------------------------------------------------------
# start gate on instant AND averaged excess, shed never starts a stopped car
# ---------------------------------------------------------------------------

def _charger():
    return _make_appliance(
        id="car", dynamic_current=True, min_current=6.0, max_current=16.0,
        current_entity="number.car_current", phases=1, nominal_power=3680.0,
    )


def _run(instant: float, averaged: float, is_on: bool = False):
    optimizer = _optimizer_for_tests()
    history = [_make_power(excess=averaged)] * 3
    result = optimizer.optimize(
        power_state=_make_power(excess=instant),
        appliances=[_charger()],
        appliance_states=[_make_state(id="car", is_on=is_on)],
        plan=_empty_plan(),
        power_history=history + [_make_power(excess=instant)],
        tariff=_make_tariff(),
    )
    return result.decisions[0]


class TestDynamicCurrentStartGate:
    def test_sunny_average_with_dark_instant_does_not_start(self):
        decision = _run(instant=300.0, averaged=2300.0)
        assert decision.action == Action.IDLE
        assert decision.target_current is None
        assert "Waiting for instant excess" in decision.reason
        assert "insufficient excess" not in decision.reason.lower()

    def test_both_views_clear_the_minimum_starts(self):
        decision = _run(instant=2300.0, averaged=2300.0)
        assert decision.action == Action.SET_CURRENT
        assert decision.target_current is not None and decision.target_current >= 6.0

    def test_instant_clears_minimum_but_not_the_averaged_start_current_is_cancelled_by_shed(self):
        decision = _run(instant=1500.0, averaged=2300.0)
        assert decision.action == Action.IDLE
        assert decision.target_current is None
        assert decision.reason.startswith("Shed: start cancelled")

    def test_neither_view_clears_the_minimum_is_plain_insufficient(self):
        decision = _run(instant=200.0, averaged=300.0)
        assert decision.action == Action.IDLE
        assert "Waiting for instant excess" not in decision.reason


class TestShedNeverStartsStoppedDynamicAppliance:
    def _shed(self, is_on: bool, instant_budget: float):
        optimizer = _optimizer_for_tests()
        optimizer._reverse_deps = {}
        appliance = _charger()
        decision = ControlDecision(
            appliance_id="car", action=Action.SET_CURRENT, target_current=10.0,
            reason="Excess available", overrides_plan=False,
        )
        decisions = [decision]
        budget = optimizer._shed(
            decisions, [appliance], {"car": _make_state(id="car", is_on=is_on)}, instant_budget,
        )
        return decisions[0], budget

    def test_stopped_car_start_is_cancelled_and_budget_refunded(self):
        decision, budget = self._shed(is_on=False, instant_budget=-500.0)
        assert decision.action == Action.IDLE
        assert decision.target_current is None
        assert decision.reason.startswith("Shed: start cancelled")
        assert budget == pytest.approx(-500.0 + 10.0 * DEFAULT_GRID_VOLTAGE)

    def test_running_car_is_reduced_not_cancelled(self):
        decision, _ = self._shed(is_on=True, instant_budget=-500.0)
        assert "start cancelled" not in decision.reason
        assert decision.action in (Action.SET_CURRENT, Action.OFF)
