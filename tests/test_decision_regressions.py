"""Regression tests for control decisions that used to switch the wrong thing.

R1 a stopped car starts at the current that instant AND average excess support.
R2 one import reading is not "sustained import", and one gap does not end it.
R3 a battery SoC dropout keeps the protection on and starts nothing.
R4 PREEMPT only gives up a load that frees power now, for a start that can happen now.
R5 without an excess reading the last one counts, once; tariff, floor and override still act.
R6 an unavailable load sensor means unknown excess, not 0 W.
R7 a battery hovering at the start threshold does not cycle the appliance.
R8 a load does not start on average excess the starting car cannot find now.
R9 the history covers the longest averaging window at every interval.
"""
from __future__ import annotations

import statistics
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

    @pytest.mark.parametrize("newest", [-100.0, -60.0, None])
    def test_import_that_has_ended_is_not_sustained(self, newest):
        assert self._shed([-900.0] * 9 + [newest]).bypasses_cooldown is False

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


class _House:
    """Closed loop around one Optimizer: switches, setpoints and draws follow the decisions."""

    def __init__(self, apps, on, excess=0.0, interval=30, soc=80.0, opt=None):
        self.opt = opt or _optimizer_for_tests(min_good_samples=3)
        self.apps, self.on, self.interval, self.soc = apps, dict(on), interval, soc
        self.history, self.kw, self.result = [], {}, None
        self.connected = None
        self.measured = {}  # what a power sensor shows instead of the real draw
        if excess is not None:
            for _ in range(5):
                self.step(excess, act=False)

    def step(self, excess, act=True, run=True):
        """One cycle. ``excess`` is what the sensor shows, None for a dropout."""
        ts = NOW + timedelta(seconds=self.interval * len(self.history))
        self.history.append(replace(_ps(excess, self.soc), timestamp=ts))
        if not run:
            return {}
        states = []
        for a in self.apps:
            w = self.on.get(a.id, 0.0)
            st = _on(a.id, self.measured.get(a.id, w)) if w else _make_state(id=a.id)
            st = replace(st, ev_connected=self.connected)
            states.append(replace(st, current_amperage=w / 230 if w and a.dynamic_current else None))
        self.result = self.opt.optimize(
            power_state=self.history[-1], appliances=self.apps, appliance_states=states, plan=_empty_plan(),
            power_history=self.history[-60:], controller_interval=self.interval, battery_soc_configured=True,
            **{"tariff": _make_tariff(), "min_battery_soc": 20.0, **self.kw})
        decisions = {d.appliance_id: d for d in self.result.decisions}
        for i, d in decisions.items() if act else ():
            if d.action == Action.OFF:
                self.on[i] = 0.0
            elif d.action == Action.SET_CURRENT:
                self.on[i] = d.target_current * 230
        return decisions

    def blind(self, cycles):
        return [(self.step(None), dict(self.on))[1] for _ in range(cycles)]


class TestRunningLoadsWithoutReading:
    """A cycle without a reading goes on with the power that was available at the last ones."""

    LOADS = [_load(i, p, 1000.0) for i, p in (("a", 10), ("b", 20), ("c", 30))]
    ALL_ON = {"a": 1000.0, "b": 1000.0, "c": 1000.0}

    @pytest.mark.parametrize("excess", [3000.0, 0.0, -700.0])
    def test_the_car_neither_climbs_nor_runs_down(self, excess):
        seen = _House([_car()], {"car": 2300.0}, excess).blind(120)
        assert all(s == seen[0] for s in seen)
        assert seen[0]["car"] == pytest.approx(2300.0 + min(excess, 0.0), abs=60)

    def test_a_car_that_reports_no_current_setting_is_not_raised(self):
        """Lowered in the last cycle with a reading, then the dropout: not back up."""
        opt = _optimizer_for_tests()
        history = _history([0.0] * 60)
        for watts in (6000.0, 5000.0):
            d = _run(opt, history[-1], history, [_car()], [_on("car", watts)])["car"]
            history = [*history, *_history([None])]
        assert d.target_current is None or d.target_current * 230 <= 5000.0

    def test_after_a_restart_the_old_deficit_counts_once(self):
        """Readings came in during the start-up grace period, the optimizer first runs in the dropout."""
        house = _House([_car(priority=1), *self.LOADS], {"car": 3220.0, **self.ALL_ON}, excess=None)
        for _ in range(4):
            house.step(-400.0, run=False)
        seen = house.blind(20)
        assert all(s == seen[0] for s in seen)
        assert seen[0] == {"car": pytest.approx(2820.0, abs=30), **self.ALL_ON}

    def test_a_deficit_stops_one_load_not_all(self):
        seen = _House(self.LOADS, self.ALL_ON, excess=-400.0).blind(20)
        assert all(s == {"a": 1000.0, "b": 1000.0, "c": 0.0} for s in seen)

    @pytest.mark.parametrize(("before", "during"), [(3.0, 0.0), (0.0, 3.0), (2300.0, 0.0)])
    def test_a_jumping_power_sensor_is_not_a_change_in_draw(self, before, during):
        """A sleeping car shows 3 W, then 0 W as its sensor fails: that is not 16 A more."""
        car = replace(_car(priority=1), actual_power_entity="sensor.car")
        house = _House([car, *self.LOADS], {"car": 3680.0, **self.ALL_ON}, excess=None)
        house.measured["car"] = before
        for _ in range(5):
            house.step(500.0, act=False)
        house.measured["car"] = during
        assert all(s == {"car": 3680.0, **self.ALL_ON} for s in house.blind(10))

    def test_a_load_sensor_that_returns_is_not_a_new_load(self):
        loads = [replace(a, actual_power_entity=f"sensor.{a.id}") for a in self.LOADS]
        house = _House(loads, self.ALL_ON, excess=None)
        house.measured["a"] = 0.0
        for _ in range(5):
            house.step(100.0, act=False)
        house.measured.clear()
        assert all(s == self.ALL_ON for s in house.blind(10))

    def test_the_current_is_not_raised_after_the_safety_brake(self):
        """The brake sets 6 A after the optimizer ran; the measured draw still follows."""
        house = _House([_car()], {"car": 3680.0}, excess=-200.0)
        house.on["car"], house.measured["car"] = 1380.0, 3680.0
        assert all(s == {"car": 1380.0} for s in house.blind(5))

    def test_power_freed_by_the_safety_brake_counts(self):
        """16 A lowered to 6 A leaves a 380 W deficit: the heater covers it, the car stays."""
        house = _House([_car(priority=1), _load("heater", 50, 1000.0)], {"car": 3680.0, "heater": 1000.0}, excess=-2680.0)
        house.on["car"] = 1380.0
        assert all(s == {"car": 1380.0, "heater": 0.0} for s in house.blind(5))

    @pytest.mark.parametrize("odd", [-2200.0, -6000.0])
    def test_one_odd_last_reading_does_not_count(self, odd):
        house = _House([_load("heater", 50, 1000.0)], {"heater": 1000.0}, excess=300.0)
        house.step(odd, act=False)
        assert all(s == {"heater": 1000.0} for s in house.blind(10))

    def test_newer_readings_replace_an_old_one(self):
        """The controller was off for a while, readings kept coming in."""
        house = _House([_load("heater", 50, 1000.0)], {"heater": 1000.0}, excess=-3000.0)
        for _ in range(5):
            house.step(3000.0, run=False)
        assert all(s == {"heater": 1000.0} for s in house.blind(10))

    def test_a_load_disabled_in_the_dropout_frees_its_power(self):
        house = _House(self.LOADS, self.ALL_ON, excess=-30.0)
        house.blind(2)
        house.apps, house.on["c"] = house.apps[:2], 0.0
        assert all((s["a"], s["b"]) == (1000.0, 1000.0) for s in house.blind(5))

    @pytest.mark.parametrize("cycles", [1, 5, 70, 110])
    def test_battery_assist_falls_back_at_its_floor(self, cycles):
        car = replace(_car(), battery_assist_enabled=True, battery_assist_max_share=50.0, battery_assist_min_soc=50.0)
        house = _House([car], {"car": 4600.0}, excess=-2300.0)
        assert all(s == {"car": 4600.0} for s in house.blind(cycles))
        house.soc = 49.0
        assert all(s["car"] == pytest.approx(2300.0, abs=30) for s in house.blind(5))

    @pytest.mark.parametrize("cycles", [1, 5, 70, 110])
    def test_cheap_charging_keeps_the_battery_blocked_until_the_window_ends(self, cycles):
        car = replace(_car(allow_grid_supplement=True), cheap_grid_target_current=16.0)
        house = _House([car], {"car": 3680.0}, excess=None)
        house.kw["tariff"] = _make_tariff(current_price=0.05, feed_in=0.0)
        for _ in range(5):
            house.step(-4180.0)
        for _ in range(cycles):
            house.step(None)
            assert house.on == {"car": 3680.0}
            assert house.result.battery_discharge_action.max_discharge_watts == 0
        house.kw["tariff"] = _make_tariff(current_price=0.30, feed_in=0.0)
        assert house.blind(1) == [{"car": 0.0}]

    @pytest.mark.parametrize("cycles", [1, 5, 70, 110])
    @pytest.mark.parametrize("started_blind", [True, False])
    def test_the_end_of_an_override_stops_the_car(self, cycles, started_blind):
        """4 kW of sun would not carry 32 A, but does carry a lower current."""
        for sun, expected in ((0.0, 0.0), (3000.0, 3000.0)):
            house = _House([_car()], {"car": 0.0}, excess=None)
            for _ in range(5):
                house.step(sun, act=False)
            house.apps = [_car(override_active=True)]
            if not started_blind:
                for _ in range(5):
                    house.step(sun - house.on["car"])
            assert house.blind(cycles)[-1] == {"car": 7360.0}
            house.apps = [_car()]
            assert all(s["car"] == pytest.approx(expected, abs=30) for s in house.blind(5))

    @pytest.mark.parametrize("first", [-5000.0, 4000.0])
    def test_the_first_readings_after_a_long_dropout_wait(self, first):
        """A rebooting inverter starts with odd values: nothing starts or stops on one or two."""
        pump, fan = _load("pump", 1, 500.0), _load("fan", 90, 300.0)
        house = _House([pump, _car(), fan], {"car": 2300.0, "fan": 300.0}, excess=0.0)
        house.blind(90)
        for _ in range(2):
            house.step(first)
            assert house.on == {"car": 2300.0, "fan": 300.0}
        d = house.step(2000.0)
        assert "unavailable" not in d["car"].reason

    def test_nothing_is_preempted_after_a_long_dropout(self):
        house = _House([_load("pump", 1, 1000.0), _load("heater", 90, 2000.0)], {"heater": 2000.0}, excess=0.0)
        house.opt.enable_preemption = False
        house.blind(90)
        house.opt.enable_preemption = True
        house.step(0.0)
        assert house.on == {"heater": 2000.0}

    @pytest.mark.parametrize("readings", [1, 2])
    def test_one_or_two_readings_after_a_restart_stop_nothing(self, readings):
        house = _House([_car(), _load("heater", 50, 1000.0)], {"car": 2300.0, "heater": 1000.0}, excess=None)
        for _ in range(readings):
            house.step(-2500.0, run=False)
        assert all(s == {"car": 2300.0, "heater": 1000.0} for s in house.blind(90))

    def test_after_a_restart_the_middle_of_three_readings_counts(self):
        house = _House([_load("heater", 50, 1000.0)], {"heater": 1000.0}, excess=None)
        for excess in (300.0, 300.0, -4000.0):
            house.step(excess, run=False)
        assert all(s == {"heater": 1000.0} for s in house.blind(10))

    def test_a_sleeping_car_switched_on_in_the_dropout_costs_nothing(self):
        car = replace(_car(priority=1), actual_power_entity="sensor.car")
        house = _House([car, _load("heater", 50, 1000.0)], {"heater": 1000.0}, excess=300.0)
        house.on["car"], house.measured["car"] = 3680.0, 2.0
        assert all(s == {"car": 3680.0, "heater": 1000.0} for s in house.blind(5))

    def test_a_car_waking_up_in_the_dropout_counts(self):
        """It slept at the last reading; now it charges without the sun for it."""
        car = replace(_car(), actual_power_entity="sensor.car", ev_connected_entity="binary_sensor.car")
        house = _House([car], {"car": 3680.0}, excess=None)
        house.connected, house.measured["car"] = True, 3.0
        for _ in range(5):
            house.step(0.0, act=False)
        house.measured.clear()
        assert house.blind(2)[-1] == {"car": 0.0}

    def test_a_car_without_a_power_sensor_counts_by_its_current(self):
        house = _House([_car()], {"car": 2300.0}, excess=None)
        house.measured["car"] = 0.0
        for _ in range(5):
            house.step(-700.0, act=False)
        seen = house.blind(10)
        assert all(s == {"car": pytest.approx(1600.0, abs=30)} for s in seen)

    def test_a_car_whose_power_sensor_fails_too_still_counts_as_charging(self):
        """0 W would read as "not drawing power" and lift the battery block."""
        car = replace(_car(allow_grid_supplement=True), cheap_grid_target_current=16.0,
                      actual_power_entity="sensor.car", ev_connected_entity="binary_sensor.car")
        house = _House([car], {"car": 3680.0}, excess=None)
        house.connected, house.kw["tariff"] = True, _make_tariff(current_price=0.05, feed_in=0.0)
        for _ in range(5):
            house.step(-4180.0)
        house.measured["car"] = 0.0
        for _ in range(5):
            house.step(None)
            assert house.result.battery_discharge_action.max_discharge_watts == 0

    def test_the_car_counts_by_its_setting_not_by_a_lagging_sensor(self):
        """Lowered at the last reading; the sensor still shows the old draw all through the dropout."""
        house = _House([_car()], {"car": 4600.0}, excess=-1150.0)
        house.measured["car"] = 4600.0
        seen = house.blind(10)
        assert all(s == seen[0] for s in seen)
        assert seen[0]["car"] == pytest.approx(3450.0, abs=30)

    def test_the_current_is_not_raised_at_a_higher_voltage(self):
        """240 V measured, 230 V configured: 25 A looks like 26 A."""
        house = _House([replace(_car(), current_step=1.0)], {"car": 25 * 230.0}, excess=0.0)
        house.measured["car"] = 25 * 240.0
        for _ in range(3):
            house.step(0.0, act=False)
        assert all(s == {"car": 25 * 230.0} for s in house.blind(5))

    @pytest.mark.parametrize("phases", [1, 3])
    def test_a_draw_above_the_setting_costs_no_other_load(self, phases):
        """16 A set, 16.6 A measured (higher voltage), a small deficit: the car's own affair."""
        car = replace(_car(), phases=phases, actual_power_entity="sensor.car")
        house = _House([car, _load("heater", 500, 1000.0)], {"car": 3680.0, "heater": 1000.0}, excess=None)
        house.measured["car"] = 16.6 * 230 * phases
        for _ in range(5):
            house.step(-60.0 * phases, act=False)
        for s in house.blind(10):
            assert s["heater"] == 1000.0
            assert s["car"] <= 3680.0

    def test_old_readings_do_not_outvote_the_first_new_one(self):
        """Night dropout, three readings of sun, the car starts, then the next dropout."""
        house = _House([_car()], {}, excess=-500.0)
        house.blind(90)
        for _ in range(3):
            house.step(4000.0)
        assert house.on["car"] == pytest.approx(4000.0, abs=30)
        assert all(s["car"] == pytest.approx(4000.0, abs=30) for s in house.blind(10))

    def test_one_reading_after_the_controller_was_off_is_enough(self):
        house = _House([_load("heater", 50, 1000.0)], {"heater": 1000.0}, excess=-3000.0)
        for _ in range(20):
            house.step(3000.0, run=False)
        house.step(3000.0, act=False)
        assert all(s == {"heater": 1000.0} for s in house.blind(10))

    def test_a_restart_in_a_dropout_without_any_reading_switches_nothing(self):
        house = _House([_car(), _load("heater", 50, 1000.0)], {"car": 7360.0, "heater": 1000.0}, excess=None)
        assert all(s == {"car": 7360.0, "heater": 1000.0} for s in house.blind(10))
        assert house.result.decisions == []

    def test_a_lasting_deficit_in_a_long_dropout_skips_the_switch_interval(self):
        house = _House([_car(override_active=True)], {"car": 7360.0}, excess=-7000.0)
        house.blind(90)
        house.apps = [_car()]
        d = house.step(None)["car"]
        assert (d.action, d.bypasses_cooldown) == (Action.OFF, True)

    def test_a_load_enabled_in_the_dropout_is_not_new_consumption(self):
        house = _House(self.LOADS[:2], {"a": 1000.0, "b": 1000.0}, excess=0.0)
        house.blind(2)
        house.apps, house.on["c"] = self.LOADS, 1000.0
        assert all(s == self.ALL_ON for s in house.blind(5))

    def test_enabling_a_load_between_readings_does_not_mix_them(self):
        """Available power of two appliances says nothing about three."""
        house = _House(self.LOADS[:1], {"a": 1000.0}, excess=0.0)
        house.apps = self.LOADS
        house.on.update(b=1000.0, c=1000.0)
        house.step(0.0, act=False)
        assert all(s == self.ALL_ON for s in house.blind(5))

    def test_a_satisfied_thermostat_is_not_filled_in_with_nominal_power(self):
        loads = [replace(_load("heater", 10, 2000.0), actual_power_entity="sensor.h"), _load("pump", 50, 1000.0)]
        house = _House(loads, {"heater": 2000.0, "pump": 1000.0}, excess=None)
        house.measured["heater"] = 0.0
        for _ in range(5):
            house.step(0.0, act=False)
        house.apps, house.on["heater"] = loads[1:], 0.0  # disabled: frees 0 W, not 2000 W
        house.blind(1)
        assert statistics.median(house.opt._anchor.available) == 1000.0

    def test_an_appliance_without_a_state_is_left_out(self):
        opt = _optimizer_for_tests()
        history = _history([0.0] * 59 + [None])
        d = _run(opt, history[-1], history, [_load("a", 1, 1000.0), _load("b", 2, 1000.0)], [_on("a", 1000.0)])
        assert (d["a"].action, d["b"].reason) == (Action.ON, "No state data available")

    def test_an_override_keeps_its_own_status(self):
        house = _House([_load("heater", 50, 1000.0, override_active=True)], {"heater": 1000.0}, excess=0.0)
        house.blind(1)
        assert house.result.decisions[0].reason == "Manual override active"

    def test_nothing_starts_in_a_long_dropout(self):
        house = _House([_car(), _load("pump", 50, 500.0)], {}, excess=None)
        for _ in range(5):
            house.step(4000.0, act=False)
        assert all(not any(s.values()) for s in house.blind(120))

    @pytest.mark.parametrize("app", [_car(), _load("car", 50, 1000.0)])
    @pytest.mark.parametrize("cycles", [1, 70])
    def test_the_status_says_that_the_sensor_is_missing(self, app, cycles):
        house = _House([app], {"car": 2300.0}, excess=0.0)
        house.blind(cycles)
        assert "excess sensor unavailable" in house.result.decisions[0].reason

    def test_force_charge_is_not_taken_for_a_reading(self):
        opt = _optimizer_for_tests()
        history = _history([500.0] * 60)
        state = [_on("car", 2300.0)]
        _run(opt, history[-1], history, [_car()], state)
        faked = _history([-10000.0] * 60)
        _run(opt, faked[-1], faked, [_car()], state, force_charge=True)
        history = [*history, *_history([None])]
        assert _run(opt, history[-1], history, [_car()], state)["car"].action != Action.OFF

    def test_status_text_of_an_on_off_load(self):
        history = _history([400.0] * 59 + [None])
        d = _run(_optimizer_for_tests(), history[-1], history, [_load("heater", 50, 1000.0)], [_on("heater", 1000.0)])
        assert d["heater"].reason == "Staying on - excess sensor unavailable"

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
