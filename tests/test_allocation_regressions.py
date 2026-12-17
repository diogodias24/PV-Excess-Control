"""Loads that flapped on cheap grid power, and starts that stopped another load for nothing."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from custom_components.pv_excess_control.const import MAX_DROPOUT_S
from custom_components.pv_excess_control.models import Action, ControlDecision
from tests.test_decision_regressions import NOW, _car, _House, _load, _on
from tests.test_optimizer import _make_state, _make_tariff, _optimizer_for_tests
from tests.test_start_gates import _history, _ps, _run

CHEAP = _make_tariff(current_price=0.05, feed_in=0.0)
BELOW_FEED_IN = _make_tariff(current_price=0.20, feed_in=0.30)
EXPENSIVE = _make_tariff(current_price=0.30, feed_in=0.0)
BOILER = replace(_load("boiler", 100, 2000.0), allow_grid_supplement=True)


def _grid_house(app, watts, tariff, base=-300.0, cycles=40):
    """Closed loop on the grid: the excess is the base load plus what runs."""
    house = _House([app], {app.id: watts}, excess=None)
    house.kw["tariff"] = tariff
    seen = []
    for _ in range(cycles):
        house.step(base - house.on[app.id])
        seen.append(house.on[app.id])
    return house, seen


class TestRunningOnCheapGrid:
    @pytest.mark.parametrize("tariff", [CHEAP, BELOW_FEED_IN])
    def test_a_boiler_runs_through_the_cheap_window(self, tariff):
        house, seen = _grid_house(BOILER, 2000.0, tariff)
        assert set(seen) == {2000.0}
        assert "Grid supplement" in house.result.decisions[0].reason
        assert house.result.battery_discharge_action.max_discharge_watts == 0

    @pytest.mark.parametrize("target", [None, 6.0, 16.0])
    def test_a_car_runs_through_the_cheap_window(self, target):
        car = replace(_car(allow_grid_supplement=True), cheap_grid_target_current=target)
        _, seen = _grid_house(car, 1380.0, CHEAP)
        assert set(seen[3:]) == {(target or 6.0) * 230}

    def test_a_car_without_sun_goes_down_to_its_minimum(self):
        _, seen = _grid_house(_car(allow_grid_supplement=True), 3680.0, CHEAP)
        assert seen[-1] == 1380.0

    def test_sun_still_raises_the_car_by_what_the_sun_gives(self):
        """2300 W of sun and no base load: 10 A, not 10 A plus the grid's 6 A."""
        _, seen = _grid_house(_car(allow_grid_supplement=True), 1380.0, CHEAP, base=2300.0, cycles=70)
        assert seen[-1] == pytest.approx(2300.0, abs=30)

    @pytest.mark.parametrize("app", [BOILER, _car(allow_grid_supplement=True)])
    def test_it_stops_when_the_price_rises(self, app):
        house, _ = _grid_house(app, 1380.0 if app.dynamic_current else 2000.0, CHEAP)
        house.kw["tariff"] = EXPENSIVE
        house.step(-300.0 - house.on[app.id])
        assert house.on[app.id] == 0.0
        assert house.result.decisions[0].bypasses_cooldown

    def test_the_limit_on_grid_power_holds_while_running(self):
        _, seen = _grid_house(replace(BOILER, max_grid_power=1000.0), 2000.0, CHEAP)
        assert seen[-1] == 0.0

    def test_a_load_measured_just_above_nominal_is_within_the_limit(self):
        _, seen = _grid_house(replace(BOILER, max_grid_power=2000.0), 2050.0, CHEAP)
        assert set(seen) == {2050.0}

    @pytest.mark.parametrize("app", [BOILER, _car(allow_grid_supplement=True)])
    def test_force_charge_stops_it_and_does_not_start_it_again(self, app):
        """The coordinator passes a deficit of 10 kW then, so that appliances stop for the battery."""
        house = _House([app], {app.id: 2000.0}, excess=-10000.0)
        house.kw.update(tariff=CHEAP, force_charge=True)
        for _ in range(5):
            house.step(-10000.0)
            assert house.on == {app.id: 0.0}

    def test_a_full_car_does_not_cover_for_a_load_that_may_not_use_the_grid(self):
        car = replace(_car(allow_grid_supplement=True, priority=10), ev_charging_entity="sensor.charging")
        full = replace(_make_state(id="car", is_on=True), current_amperage=16.0, ev_charging=False)
        d = _cycle(-1300.0, -1300.0, [car, _load("heater", 50, 1000.0)], [full, _on("heater", 1000.0)], tariff=CHEAP)
        assert d["heater"].action == Action.OFF
        assert d["car"].action == Action.ON  # left alone: it would be started again at once

    @pytest.mark.parametrize("share", [None, 50.0])
    def test_a_cars_grid_share_is_not_power_for_another_load(self, share):
        """1150 W of sun for a car at 2300 W: nothing is left over."""
        car = _car(allow_grid_supplement=True, priority=10)
        if share:
            car = replace(car, battery_assist_enabled=True, battery_assist_max_share=share, battery_assist_min_soc=20.0)
        state = replace(_on("car", 2300.0), current_amperage=10.0)
        for excess in (-1150.0, -500.0):
            d = _cycle(excess, excess, [car, _load("fan", 100, 200.0, on_threshold=50)],
                       [state, _make_state(id="fan")], tariff=CHEAP)
            assert d["fan"].action == Action.IDLE or d["car"].target_current * 230 + 200 <= 2300 + excess

    def test_the_limit_on_grid_power_holds_for_a_car_below_its_minimum(self):
        """6 A needs 1380 W; with 1000 W allowed it neither runs nor keeps starting."""
        car = replace(_car(allow_grid_supplement=True), cheap_grid_target_current=10.0, max_grid_power=1000.0)
        _, seen = _grid_house(car, 1380.0, CHEAP)
        assert set(seen[3:]) == {0.0}

    def test_a_car_never_starts_below_its_minimum(self):
        """Grid 500 W and sun 958 W together cover 6 A."""
        car = replace(_car(allow_grid_supplement=True), cheap_grid_target_current=16.0, max_grid_power=500.0)
        d = _cycle(958.0, 958.0, [car], [_make_state(id="car")], tariff=CHEAP)["car"]
        assert d.target_current == 6.0

    def test_its_own_averaging_window_counts_for_its_grid_share(self):
        """The sun is back for longer than the window: no grid share is left in it."""
        car = replace(_car(allow_grid_supplement=True), averaging_window=120)
        history = _history([-1800.0] * 48 + [3000.0] * 12)
        d = _run(_optimizer_for_tests(), history[-1], history, [car], [_on("car", 1380.0)], tariff=CHEAP)["car"]
        assert d.target_current * 230 == pytest.approx(4380.0, abs=30)

    def test_the_discharge_limit_does_not_follow_every_cloud(self):
        house = _House([BOILER], {"boiler": 2000.0}, excess=-500.0)
        house.kw["tariff"] = CHEAP
        limits = []
        for i in range(20):
            house.step(60.0 if i % 2 else -60.0)
            limits.append(house.result.battery_discharge_action.should_limit)
        assert all(limits)
        house.step(800.0)
        assert not house.result.battery_discharge_action.should_limit

    def test_the_limit_also_holds_below_the_feed_in_price(self):
        _, seen = _grid_house(replace(BOILER, max_grid_power=1000.0), 2000.0, BELOW_FEED_IN)
        assert set(seen[3:]) == {0.0}

    def test_other_loads_are_not_shed_for_its_import(self):
        pump = _load("pump", 200, 500.0)
        house = _House([BOILER, pump], {"boiler": 2000.0, "pump": 500.0}, excess=None)
        house.kw["tariff"] = CHEAP
        for _ in range(20):
            house.step(600.0 - sum(house.on.values()))
        assert house.on == {"boiler": 2000.0, "pump": 500.0}

    def test_other_loads_do_not_start_on_its_import(self):
        pump = _load("pump", 10, 500.0)
        house = _House([BOILER, pump], {"boiler": 2000.0, "pump": 0.0}, excess=None)
        house.kw["tariff"] = CHEAP
        for _ in range(20):
            house.step(-2300.0)
            assert house.result.decisions == [] or house.on["pump"] == 0.0
        assert [d.action for d in house.result.decisions] == [Action.IDLE, Action.ON]


def _cycle(avg, now, apps, states, **kw):
    history = [replace(p, timestamp=NOW) for p in _history([avg] * 59 + [now])]
    return _run(_optimizer_for_tests(now_provider=lambda tz=None: NOW), history[-1], history, apps, states, **kw)


class TestStartsNeedThePowerNow:
    def test_a_car_takes_over_from_a_heater_that_just_started(self):
        d = _cycle(2500.0, 500.0, [_car(priority=10), _load("heater", 500, 2000.0)],
                   [_make_state(id="car"), _on("heater", 2000.0)])
        assert d["car"].action == Action.SET_CURRENT
        assert d["car"].target_current * 230 <= 2500.0
        assert d["heater"].action == Action.OFF

    @pytest.mark.parametrize("now", [300.0, 1100.0])
    def test_a_load_is_not_stopped_for_one_that_cannot_start(self, now):
        d = _cycle(3000.0, now, [_load("heater", 50, 2000.0), _load("pump", 100, 1000.0)],
                   [_make_state(id="heater"), _on("pump", 1000.0)])
        assert d["pump"].action == Action.ON
        assert d["heater"].action == Action.IDLE

    def test_a_start_does_not_count_on_a_load_held_by_its_interval(self):
        pump = replace(_load("pump", 500, 1000.0), switch_interval=900)
        d = _cycle(3000.0, 1500.0, [_load("heater", 100, 2000.0), pump],
                   [_make_state(id="heater"), _on("pump", 1000.0, last_state_change=NOW - timedelta(seconds=60))])
        assert (d["heater"].action, d["pump"].action) == (Action.IDLE, Action.ON)

    def test_the_interval_counts_elapsed_time_when_the_clock_goes_back(self, monkeypatch):
        """02:50 summer time to 02:10 winter time is 20 minutes, not minus 40."""
        monkeypatch.setenv("TZ", "Europe/Berlin")
        time.tzset()
        try:
            opt = _optimizer_for_tests(now_provider=lambda tz=None: datetime(2026, 10, 25, 2, 10, fold=1))
            opt._reverse_deps = {}
            state = _on("pump", 1000.0, last_state_change=datetime(2026, 10, 25, 2, 50))
            assert not opt._held_by_interval(replace(_load("pump", 1, 1000.0), switch_interval=900), state)
            assert opt._held_by_interval(replace(_load("pump", 1, 1000.0), switch_interval=1500), state)
        finally:
            monkeypatch.undo()
            time.tzset()

    @pytest.mark.parametrize("standby", [0.0, 3.0])
    def test_standby_power_does_not_stop_another_load(self, standby):
        d = _cycle(2500.0, 300.0, [_load("pump", 10, 1000.0), _load("heater", 500, 2000.0)],
                   [_on("pump", 1000.0), _make_state(id="heater", current_power=standby)])
        assert d["pump"].action == Action.ON
        assert d["heater"].action != Action.ON

    def test_a_cancelled_start_gives_back_only_what_it_took(self):
        """The assisted car reserved its solar half only; refunding all would hide the heater's import."""
        car = replace(_car(priority=500), battery_assist_enabled=True,
                      battery_assist_max_share=50.0, battery_assist_min_soc=50.0)
        opt = _optimizer_for_tests()
        opt._reverse_deps, opt._allocated_power = {}, {"car": 1000.0}
        decisions = [ControlDecision("car", Action.SET_CURRENT, 8.7, "start", False)]
        assert opt._shed(decisions, [car], {"car": _make_state(id="car")}, -1500.0) == -500.0


class TestDependencies:
    def test_a_car_starts_the_contactor_it_needs(self):
        d = _cycle(4000.0, 4000.0, [_car(priority=10, requires_appliance="contactor"), _load("contactor", 500, 100.0)],
                   [_make_state(id="car"), _make_state(id="contactor")])
        assert d["contactor"].action == Action.ON
        assert d["car"].action == Action.SET_CURRENT
        assert d["car"].target_current * 230 <= 3900.0

    def test_a_helper_stays_off_when_its_appliance_does_not_start(self):
        heat_pump = _load("heat_pump", 100, 2000.0, requires_appliance="pump")
        d = _cycle(3000.0, 300.0, [heat_pump, _load("pump", 500, 100.0, helper_only=True)],
                   [_make_state(id="heat_pump"), _make_state(id="pump")])
        assert d["heat_pump"].action == Action.IDLE
        assert d["pump"].action == Action.IDLE

    def test_it_stays_off_when_shed_cancels_the_start(self):
        """A lower-priority load that may not stop leaves less power than the start was given."""
        opt = _optimizer_for_tests()
        heater, pump = _load("heater", 100, 1000.0, requires_appliance="pump"), _load("pump", 500, 100.0)
        states = {"heater": _make_state(id="heater"), "pump": _make_state(id="pump")}
        opt._state_by_id, opt._config_by_id = states, {"heater": heater, "pump": pump}
        opt._reverse_deps, opt._allocated_power = {"pump": ["heater"]}, {"heater": 1100.0}
        opt._pending_dep_decisions = {}
        opt._start_dependency(heater)
        decisions = [ControlDecision("heater", Action.ON, None, "start", False), opt._pending_dep_decisions["pump"]]
        opt._shed(decisions, [heater, pump], states, -1000.0)
        assert [d.action for d in decisions] != [Action.OFF, Action.ON]
        assert decisions[1].action != Action.ON


class TestPowerFreedByACar:
    """Without a power sensor a car draws what its current is set to, not its maximum."""

    CAR = replace(_car(priority=500), nominal_power=7360.0)

    def _preempts(self, excess, amps, car=CAR, **state):
        heater = _load("heater", 100, 1000.0)
        on = replace(_make_state(id="car", is_on=True), current_amperage=amps, **state)
        d = _cycle(excess, excess, [heater, car], [_make_state(id="heater"), on])
        return d["heater"].action == Action.ON

    def test_the_rise_already_given_to_it_is_free_again(self):
        """9 A and 900 W left over: 2970 W without the car."""
        assert self._preempts(900.0, 9.0)
        heater = _load("heater", 100, 2700.0)
        on = replace(_make_state(id="car", is_on=True), current_amperage=9.0)
        d = _cycle(900.0, 900.0, [heater, self.CAR], [_make_state(id="heater"), on])
        assert (d["heater"].action, d["car"].action) == (Action.ON, Action.OFF)

    def test_a_sleeping_car_frees_nothing(self):
        car = replace(self.CAR, ev_charging_entity="sensor.charging")
        assert not self._preempts(500.0, 16.0, car, ev_charging=False)

    def test_shed_counts_its_present_draw(self):
        opt = _optimizer_for_tests()
        opt._reverse_deps, opt._allocated_power = {}, {}
        decisions = [ControlDecision("car", Action.ON, None, "on", False)]
        left = opt._shed(decisions, [self.CAR], {"car": replace(_make_state(id="car", is_on=True), current_amperage=6.0)},
                         -1000.0)
        assert (decisions[0].action, left) == (Action.OFF, 380.0)


def test_a_sleeping_car_is_not_shed_in_place_of_the_load_that_imports():
    car = replace(_car(priority=500), ev_connected_entity="binary_sensor.plug", actual_power_entity="sensor.car")
    d = _cycle(-500.0, -500.0, [_load("heater", 100, 2000.0), car],
               [_on("heater", 2000.0),
                replace(_make_state(id="car", is_on=True), current_amperage=16.0, ev_connected=True)])
    assert d["heater"].action == Action.OFF
    assert d["car"].action == Action.ON


class TestLongDropout:
    LIMIT = MAX_DROPOUT_S // 60

    @pytest.mark.parametrize("app", [_load("heater", 50, 2000.0), _car()])
    def test_running_loads_stop_after_the_limit(self, app):
        house = _House([app], {app.id: 2300.0}, excess=500.0, interval=60)
        seen = house.blind(self.LIMIT + 2)
        assert all(s[app.id] > 0 for s in seen[: self.LIMIT])
        assert seen[-1][app.id] == 0.0
        assert "excess sensor unavailable for over 1h" in house.result.decisions[0].reason

    def test_also_when_no_reading_was_ever_seen(self):
        house = _House([_load("heater", 50, 2000.0)], {"heater": 2000.0}, excess=None, interval=60)
        seen = house.blind(self.LIMIT + 2)
        assert seen[self.LIMIT]["heater"] == 2000.0
        assert seen[-1]["heater"] == 0.0

    @pytest.mark.parametrize("kw", [{"override_active": True}, {"on_only": True}])
    def test_loads_the_sun_does_not_decide_go_on(self, kw):
        house = _House([_load("heater", 50, 2000.0, **kw)], {"heater": 2000.0}, excess=500.0, interval=60)
        assert house.blind(self.LIMIT + 5)[-1]["heater"] == 2000.0

    def test_cheap_grid_goes_on(self):
        house = _House([BOILER], {"boiler": 2000.0}, excess=None, interval=60)
        house.kw["tariff"] = CHEAP
        assert house.blind(self.LIMIT + 5)[-1]["boiler"] == 2000.0

    def test_readings_start_the_clock_again(self):
        house = _House([_load("heater", 50, 2000.0)], {"heater": 2000.0}, excess=500.0, interval=60)
        house.blind(self.LIMIT - 5)
        for _ in range(5):
            house.step(500.0)
        assert house.blind(self.LIMIT - 5)[-1]["heater"] == 2000.0

    def test_a_thermostat_that_was_idle_at_the_last_reading_stops_too(self):
        heater = replace(_load("heater", 50, 2000.0), actual_power_entity="sensor.heater")
        house = _House([heater], {"heater": 2000.0}, excess=None, interval=60)
        house.measured = {"heater": 0.0}
        for _ in range(5):
            house.step(500.0)
        house.measured = {}
        assert house.blind(self.LIMIT + 2)[-1]["heater"] == 0.0


def test_a_car_without_a_power_reading_is_not_taken_for_asleep():
    car = replace(_car(priority=500), ev_connected_entity="binary_sensor.plug", actual_power_entity="sensor.car")
    state = replace(_make_state(id="car", is_on=True), current_amperage=10.0, ev_connected=True, power_unavailable=True)
    d = _cycle(-800.0, -800.0, [_load("heater", 100, 2000.0), car], [_on("heater", 2000.0), state])
    assert d["heater"].action == Action.ON
    assert d["car"].target_current == pytest.approx(6.5, abs=0.1)


@pytest.mark.parametrize("start", [1774744200, 1792888200])  # 01:30 and 02:30 in Berlin, before each clock change
def test_the_dropout_limit_is_an_hour_also_when_the_clock_changes(monkeypatch, start):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    try:
        opt, minutes = _optimizer_for_tests(), None
        heater = _load("heater", 50, 2000.0)
        history = []
        for minute in range(80):
            reading = 500.0 if minute < 5 else None
            history.append(replace(_ps(reading), timestamp=datetime.fromtimestamp(start + minute * 60)))
            d = _run(opt, history[-1], history, [heater], [_on("heater", 2000.0)], controller_interval=60)["heater"] \
                if minute >= 4 else None
            if d and d.action == Action.OFF:
                minutes = minute - 5
                break
        assert minutes == 61
    finally:
        monkeypatch.undo()
        time.tzset()


def test_running_the_same_cycle_again_changes_nothing():
    """The coordinator does so when a start does not fit under the import cap."""
    opt = _optimizer_for_tests()
    now, apps = NOW, [_load("pump", 100, 1000.0)]
    for excess in (900.0, 400.0, 100.0):
        now += timedelta(seconds=30)
        reading = replace(_ps(excess), timestamp=now)
        for _ in range(3):
            opt._set_anchor(reading, apps, {"pump": _on("pump", 1000.0)})
    assert opt._anchor.available == [1900.0, 1400.0, 1100.0]


def test_a_car_that_just_started_is_not_taken_for_asleep_when_the_clock_goes_back(monkeypatch):
    """A naive time difference would be an hour off, in the wrong direction."""
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    try:
        opt = _optimizer_for_tests()
        car = replace(_car(), ev_connected_entity="sensor.ev", actual_power_entity="sensor.power")
        started = datetime(2026, 10, 25, 2, 10)
        state = replace(_on("car", 0.0), last_state_change=started)
        opt._now = lambda tz=None: datetime(2026, 10, 25, 2, 5, fold=1)  # 55 minutes later
        assert not opt._ev_is_charging(car, state)
    finally:
        monkeypatch.undo()
        time.tzset()
