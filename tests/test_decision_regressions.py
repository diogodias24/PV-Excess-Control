"""Regression tests for control decisions that used to switch the wrong thing.

R1 a stopped car starts at the current that instant AND average excess support.
R2 one import reading is not "sustained import", and one gap does not end it.
R3 a battery SoC dropout keeps the protection on and starts nothing.
R4 PREEMPT only gives up a load that frees power now, for a start that can happen now.
R5 without an excess reading running loads stay as they are.
R6 an unavailable load sensor means unknown excess, not 0 W.
R7 a battery hovering at the start threshold does not cycle the appliance.
R8 a load does not start on average excess the starting car cannot find now.
R9 the history covers the longest averaging window at every interval.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pv_excess_control import async_remove_entry
from custom_components.pv_excess_control.binary_sensor import ExcessAvailableBinarySensor
from custom_components.pv_excess_control.config_flow import ApplianceSubentryFlowHandler
from custom_components.pv_excess_control.const import DOMAIN
from custom_components.pv_excess_control.models import Action
from custom_components.pv_excess_control.sensor import TRIP_SENSOR_SUFFIXES, async_setup_entry
from tests.test_init import MockState, _make_config_entry, _make_coordinator
from tests.test_optimizer import (
    _empty_plan,
    _make_appliance,
    _make_state,
    _make_tariff,
    _optimizer_for_tests,
)
from tests.test_start_gates import _history, _ps, _run

NOW = datetime(2026, 1, 8, 12, 0)


def _car(**kw):
    return _make_appliance(
        id="car", name="Car", nominal_power=7360.0, dynamic_current=True, min_current=6.0, max_current=32.0,
        current_entity="number.car_current", **kw,
    )


def _load(id: str, priority: int, power: float, **kw):
    return _make_appliance(id=id, name=id, priority=priority, nominal_power=power, **kw)


def _on(id: str, power: float, **kw):
    return _make_state(id=id, is_on=True, current_power=power, **kw)


class TestCarStartCurrent:
    @pytest.mark.parametrize("instant", [3000.0, 4000.0, 4600.0, 4900.0, 8000.0])
    def test_starts_within_both_views(self, instant):
        history = _history([5000.0] * 59 + [instant])
        d = _run(_optimizer_for_tests(), history[-1], history, [_car()], [_make_state(id="car")])["car"]
        assert d.action == Action.SET_CURRENT
        assert 6.0 * 230 <= d.target_current * 230 <= min(instant, 5000.0 + 60)

    def test_preempted_heater_is_not_given_up_for_a_cancelled_start(self):
        history = _history([1000.0] * 59 + [0.0])
        d = _run(_optimizer_for_tests(), history[-1], history,
                 [_car(priority=10), _load("heater", 50, 2000.0)], [_make_state(id="car"), _on("heater", 2000.0)])
        assert d["heater"].action == Action.OFF
        assert d["car"].action == Action.SET_CURRENT
        assert d["car"].target_current * 230 <= 2000.0


class TestSustainedImport:
    def _shed(self, tail, interval=30, **kw):
        app = replace(_load("heater", 100, 1000.0), **kw)
        history = _history([100.0] * (60 - len(tail)) + tail)
        return _run(_optimizer_for_tests(), history[-1], history, [app], [_on("heater", 1000.0)],
                    controller_interval=interval)["heater"]

    @pytest.mark.parametrize("window", [None, 30, 60, 120, 600])
    def test_one_large_reading_waits_for_the_switch_interval(self, window):
        d = self._shed([-1900.0], averaging_window=window)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is False

    @pytest.mark.parametrize(("interval", "readings"), [(15, 16), (30, 8), (60, 4)])
    def test_import_in_most_of_five_minutes_bypasses(self, interval, readings):
        assert self._shed([-300.0] * 2 * readings, interval).bypasses_cooldown is True
        assert self._shed([-900.0] * readings, interval).bypasses_cooldown is True
        assert self._shed([-900.0] * (readings - 1), interval).bypasses_cooldown is False

    @pytest.mark.parametrize("gap", [None, -100.0])
    def test_one_gap_does_not_start_the_count_again(self, gap):
        for at in range(9):
            tail = [-2000.0] * 10
            tail[at] = gap
            assert self._shed(tail).bypasses_cooldown is True, at

    def test_too_few_readings_prove_nothing(self):
        assert self._shed([None] * 6 + [-2000.0] * 4).bypasses_cooldown is False
        assert self._shed([None] * 5 + [-2000.0] * 5).bypasses_cooldown is True

    def test_a_sunny_reading_outweighs_small_import(self):
        assert self._shed([4000.0, -300.0, -300.0, -300.0, -300.0], 60).bypasses_cooldown is False


class TestSocDropout:
    def _cycle(self, is_on=False, active=False, configured=True, **kw):
        current = _ps(2500.0, soc=None)
        return _optimizer_for_tests().optimize(
            power_state=current, appliances=[_load("heater", 100, 1000.0, **kw)],
            appliance_states=[_make_state(id="heater", is_on=is_on, current_power=1000.0 if is_on else 0.0)],
            plan=_empty_plan(), power_history=[current], tariff=_make_tariff(), min_battery_soc=20.0,
            min_battery_soc_hysteresis=5.0, battery_protection_active=active, battery_soc_configured=configured,
        )

    def test_nothing_starts(self):
        d = self._cycle().decisions[0]
        assert d.action == Action.IDLE
        assert d.reason == "Waiting for battery SoC (sensor unavailable)"

    def test_active_protection_stays_on(self):
        action = self._cycle(active=True).battery_discharge_action
        assert (action.should_limit, action.max_discharge_watts, action.soc_protection_active) == (True, 0, True)

    def test_a_running_load_is_not_stopped_without_active_protection(self):
        result = self._cycle(is_on=True)
        assert result.decisions[0].action == Action.ON
        assert result.battery_discharge_action.should_limit is False

    def test_override_still_starts(self):
        assert self._cycle(override_active=True).decisions[0].action == Action.ON

    def test_no_sensor_configured_changes_nothing(self):
        assert self._cycle(configured=False).decisions[0].action == Action.ON


class TestPreemptFreesRealPower:
    def _cycle(self, heater, heater_state, pump_state=None, excess=100.0, **pump):
        current = _ps(excess)
        return _run(
            _optimizer_for_tests(now_provider=lambda tz=None: NOW), current, [current],
            [replace(_load("pump", 10, 1000.0), **pump), heater], [pump_state or _make_state(id="pump"), heater_state],
        )

    def test_running_load_inside_its_switch_interval_is_kept(self):
        heater = replace(_load("heater", 50, 2000.0), switch_interval=900)
        for minutes, expected in ((2, Action.IDLE), (20, Action.ON)):
            state = _on("heater", 2000.0, last_state_change=NOW - timedelta(minutes=minutes))
            assert self._cycle(heater, state)["pump"].action == expected

    def test_nothing_is_shed_for_a_start_inside_its_restart_interval(self):
        stopped = _make_state(id="pump", last_state_change=NOW - timedelta(minutes=2))
        d = self._cycle(_load("heater", 50, 2000.0), _on("heater", 2000.0), stopped, restart_interval=600)
        assert d["pump"].action == Action.IDLE
        assert d["heater"].action == Action.ON

    def test_a_load_measured_at_zero_frees_nothing(self):
        heater = _load("heater", 50, 2000.0)
        measured = replace(heater, actual_power_entity="sensor.heater_power")
        assert self._cycle(measured, _on("heater", 0.0))["pump"].action == Action.IDLE
        assert self._cycle(heater, _on("heater", 0.0))["pump"].action == Action.ON


class TestRunningLoadsWithoutReading:
    def _blind(self, average, **kw):
        history = _history([average] * 59 + [None])
        return _run(_optimizer_for_tests(), history[-1], history, [_car(**kw)], [_on("car", 1840.0)])["car"]

    @pytest.mark.parametrize("average", [2000.0, 0.0, -400.0, -3000.0])
    def test_current_is_held_in_both_directions(self, average):
        d = self._blind(average)
        assert (d.action, d.target_current) == (Action.ON, None)
        assert "excess sensor unavailable" in d.reason

    def test_a_standard_load_is_not_stopped_on_the_old_average(self):
        history = _history([-400.0] * 59 + [None])
        d = _run(_optimizer_for_tests(), history[-1], history, [_load("heater", 50, 1000.0)], [_on("heater", 1000.0)])
        assert d["heater"].action == Action.ON

    def test_battery_protection_still_stops_them(self):
        history = _history([2000.0] * 59 + [None], soc=10.0)
        d = _run(_optimizer_for_tests(), history[-1], history, [_car()], [_on("car", 1840.0)], min_battery_soc=20.0)
        assert d["car"].action == Action.OFF

    @pytest.mark.parametrize("average", [2000.0, 3000.0, 6000.0])
    def test_the_cheap_window_target_still_applies(self, average):
        history = _history([average] * 59 + [None])
        car = replace(_car(allow_grid_supplement=True), cheap_grid_target_current=16.0)
        d = _optimizer_for_tests().optimize(
            power_state=history[-1], appliances=[car], appliance_states=[_on("car", 1380.0)], plan=_empty_plan(),
            power_history=history, tariff=_make_tariff(current_price=0.01, cheap_threshold=0.10),
        ).decisions[0]
        assert (d.action, d.target_current) == (Action.SET_CURRENT, 16.0)


class TestAssistWithoutReading:
    @pytest.mark.parametrize("share", [30.0, 50.0])
    def test_one_missing_reading_changes_nothing(self, share):
        """Excess = pv - load: the negative average is the battery's share of the car, not a deficit."""
        history = _history([-1800.0] * 59 + [None], soc=90.0)
        car = replace(_car(priority=1), battery_assist_enabled=True, battery_assist_max_share=share,
                      battery_assist_min_soc=60.0)
        d = _run(_optimizer_for_tests(), history[-1], history, [car, _load("heater", 500, 1000.0)],
                 [_on("car", 7300.0), _on("heater", 1000.0)])
        assert (d["car"].action, d["car"].target_current) == (Action.ON, None)
        assert d["heater"].action == Action.ON


class TestNothingTakesTheStartingCarsPower:
    """Average 5050 W, now 3000 W: the car starts on 3000 W, the rest of the average is not there."""

    def _cycle(self, apps, states):
        history = _history([5050.0] * 59 + [3000.0])
        return _run(_optimizer_for_tests(), history[-1], history, [_car(priority=10), *apps],
                    [_make_state(id="car"), *states])

    @pytest.mark.parametrize("kw", [{}, {"on_only": True}, {"min_daily_runtime": timedelta(hours=1)},
                                    {"averaging_window": 600}])
    def test_lower_priority_start_waits(self, kw):
        heater = replace(_load("heater", 500, 1500.0), **kw)
        d = self._cycle([heater], [_make_state(id="heater")])
        assert d["car"].action == Action.SET_CURRENT
        assert d["heater"].action == Action.IDLE

    def test_a_running_load_is_not_given_up_for_nothing(self):
        d = self._cycle([_load("pump", 20, 1500.0), _load("heater", 500, 1000.0)],
                        [_make_state(id="pump"), _on("heater", 1000.0)])
        assert d["car"].action == Action.SET_CURRENT
        assert (d["pump"].action, d["heater"].action) == (Action.IDLE, Action.ON)


class TestSocHoveringAtTheStartThreshold:
    @pytest.mark.parametrize(("soc", "bypass"), [(80.0, False), (79.0, False), (78.0, False), (77.0, True)])
    def test_bypass_needs_a_margin(self, soc, bypass):
        history = _history([500.0] * 59 + [-60.0], soc=soc)
        d = _run(_optimizer_for_tests(), history[-1], history,
                 [_load("heater", 100, 1000.0, min_battery_soc_start=80.0)], [_on("heater", 1000.0)])["heater"]
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is bypass


def _coordinator(states, interval=30):
    sub = MagicMock()
    sub.data = {"appliance_name": "Heater", "appliance_entity": "switch.heater", "nominal_power": 1000.0,
                "on_only": True}
    entry = _make_config_entry(subentries={"heater": sub})
    entry.data = {k: v for k, v in entry.data.items() if k != "grid_export"}
    coord = _make_coordinator(states=states, entry=entry)
    coord._startup_time = datetime.now() - timedelta(hours=1)
    coord.update_interval = timedelta(seconds=interval)
    return coord


class TestCoordinatorReadings:
    @pytest.mark.parametrize(("load", "excess"), [("unavailable", None), ("1000", -700.0), ("0", 0.0)])
    def test_excess_without_a_grid_sensor(self, load, excess):
        coord = _coordinator({"sensor.pv_power": MockState("300"), "sensor.load_power": MockState(load)})
        assert coord._collect_power_state().excess_power == excess

    async def test_load_dropout_does_not_start_an_on_only_appliance(self):
        coord = _coordinator({"switch.heater": MockState("off"), "sensor.pv_power": MockState("300"),
                              "sensor.load_power": MockState("unavailable")})
        coord.power_history = _history([2500.0] * 59)
        await coord._async_update_data()
        assert not [c for c in coord.hass.services.calls if c[1] == "turn_on"]

    @pytest.mark.parametrize(("interval", "size"), [(15, 120), (30, 60), (60, 60)])
    async def test_history_covers_the_longest_window(self, interval, size):
        coord = _coordinator({"sensor.pv_power": MockState("300"), "sensor.load_power": MockState("200")}, interval)
        coord.power_history = _history([1.0] * 200)
        await coord._async_update_data()
        assert len(coord.power_history) == size

    def test_longer_history_leaves_the_global_average_alone(self):
        opt = _optimizer_for_tests()
        history = _history([0.0] * 60 + [3000.0] * 60)
        _run(opt, history[-1], history, [_load("a", 1, 100.0), replace(_load("b", 2, 100.0), averaging_window=1800)],
             [_make_state(id="a"), _make_state(id="b")], controller_interval=15)
        assert opt._avg_excess == 3000.0
        assert opt._appliance_avg_excess["b"] == 1500.0


def test_excess_available_sensor_keeps_its_window_with_a_longer_history():
    coord = MagicMock()
    coord.data = {"power_history": _history([3000.0] * 60 + [-200.0] * 60)}
    assert ExcessAvailableBinarySensor(coord).is_on is False


async def test_form_keeps_assist_values_saved_while_it_was_open():
    flow = ApplianceSubentryFlowHandler()
    flow.hass = MagicMock()
    flow.handler = ("entry", "appliance")
    flow._data = {"appliance_name": "Car", "nominal_power": 1000.0,
                  "battery_assist_max_share": 30.0, "battery_assist_min_soc": 50.0}
    flow._get_entry = MagicMock()
    flow._get_reconfigure_subentry = MagicMock()
    flow._get_reconfigure_subentry.return_value.data = {
        "battery_assist_max_share": 10.0, "battery_assist_min_soc": 85.0}
    flow.async_update_and_abort = MagicMock()
    await flow.async_step_reconfigure_constraints(user_input={})
    saved = flow.async_update_and_abort.call_args.kwargs["data"]
    assert (saved["battery_assist_max_share"], saved["battery_assist_min_soc"]) == (10.0, 85.0)


@pytest.mark.parametrize("calendar", ["calendar.trips", None])
async def test_old_trip_sensors_are_removed_without_a_calendar(hass: HomeAssistant, calendar):
    entry = MockConfigEntry(domain=DOMAIN, entry_id="abc", data={"trip_calendar_entity": calendar})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    suffixes = (*TRIP_SENSOR_SUFFIXES, "excess_power")
    for suffix in suffixes:
        registry.async_get_or_create("sensor", DOMAIN, f"abc_{suffix}", config_entry=entry)
    hass.data[DOMAIN] = {"abc": MagicMock(), "abc_trip": MagicMock(config_entry=entry)}
    created = []
    await async_setup_entry(hass, entry, created.extend)
    left = {s for s in suffixes if registry.async_get_entity_id("sensor", DOMAIN, f"abc_{s}")}
    assert left == (set(suffixes) if calendar else {"excess_power"})
    if calendar:
        assert {f"abc_{s}" for s in TRIP_SENSOR_SUFFIXES} <= {e.unique_id for e in created}


async def test_removing_the_entry_deletes_its_files(hass: HomeAssistant, hass_storage):
    keys = [f"{DOMAIN}.abc.daily_counters", f"{DOMAIN}.trip_km_cache.abc"]
    for key in [*keys, "other"]:
        hass_storage[key] = {"version": 1, "key": key, "data": {}}
    await async_remove_entry(hass, MockConfigEntry(domain=DOMAIN, entry_id="abc"))
    assert "other" in hass_storage
    assert not [key for key in keys if key in hass_storage]
