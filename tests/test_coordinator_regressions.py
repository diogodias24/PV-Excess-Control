"""Coordinator cycles in a small house: what is written to the devices, and when.

The mock services change the mock states, so a decision shows in the next reading.
"""
from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import custom_components.pv_excess_control.coordinator as coordinator_module
from custom_components.pv_excess_control import _async_update_listener
from custom_components.pv_excess_control.const import DOMAIN
from custom_components.pv_excess_control.forecast import (
    ForecastSolarProvider,
    GenericForecastProvider,
    SolcastProvider,
)
from custom_components.pv_excess_control.models import Action, BatteryDischargeAction, ControlDecision, TariffInfo
from tests.test_init import MockHass, MockState, _make_config_entry, _make_coordinator

CAR = {
    "appliance_name": "car", "appliance_entity": "switch.car", "nominal_power": 7360,
    "dynamic_current": True, "current_entity": "number.car", "min_current": 6,
    "max_current": 32, "current_step": 1, "appliance_priority": 10,
}
PUMP = {"appliance_name": "pump", "appliance_entity": "switch.pump", "nominal_power": 1000}


class _House:
    """One managed appliance, 230 V, a controller cycle every 30 s."""

    def __init__(self, monkeypatch, appliance: dict, states: dict, data: dict | None = None):
        self.now = datetime(2026, 6, 1, 12)
        house = self

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return house.now if tz is None else house.now.replace(tzinfo=tz)

        monkeypatch.setattr(coordinator_module, "datetime", _Clock)
        sub = MagicMock()
        sub.data = appliance
        self.hass = MockHass({k: MockState(str(v)) for k, v in states.items()})
        self.coord = _make_coordinator(self.hass, _make_config_entry({
            "pv_power": "sensor.pv", "import_export_power": "sensor.grid", "grid_voltage": 230,
            "controller_interval": 30, "planner_interval": 900, "tariff_provider": "none",
            "forecast_provider": "none", **(data or {}),
        }, subentries={"a": sub}))
        self.coord.optimizer._now = lambda tz=None: house.now
        self.coord._startup_time = self.now - timedelta(hours=1)
        self.hass.services.async_call = self._call

    async def _call(self, domain, service, data=None, **kwargs):
        self.hass.services.calls.append((domain, service, data))
        entity_id = data["entity_id"]
        old = self.hass.states._states[entity_id]
        if old.state == "unavailable":
            return  # Home Assistant skips unavailable entities silently
        self.set(entity_id, {"turn_on": "on", "turn_off": "off"}.get(service) or data["value"])

    def set(self, entity_id: str, value) -> None:
        old = self.hass.states.get(entity_id)
        self.hass.states._states[entity_id] = MockState(str(value), old.attributes if old else {})

    def value(self, entity_id: str) -> float:
        return float(self.hass.states.get(entity_id).state)

    def cycle(self, **sensors) -> list[tuple[str, float | None]]:
        """Run one cycle; returns the writes as (service, value)."""
        self.now += timedelta(seconds=30)
        for name, value in sensors.items():
            self.set(f"sensor.{name}", value)
        before = len(self.hass.services.calls)
        asyncio.get_event_loop().run_until_complete(self.coord._async_update_data())
        return [(c[1], c[2].get("value")) for c in self.hass.services.calls[before:]]

    def car_cycle(self, pv: float, load: float) -> tuple[float, list]:
        car = self.value("number.car") * 230 if self.hass.states.get("switch.car").state == "on" else 0
        grid = pv - load - car
        return grid, self.cycle(pv=pv, grid=grid)


def _car_house(monkeypatch, data=None, **appliance) -> _House:
    return _House(
        monkeypatch, {**CAR, **appliance},
        {"sensor.pv": 0, "sensor.grid": 0, "switch.car": "off", "number.car": 6}, data,
    )


class TestGridImportCap:
    """The cap limits the current and holds it, instead of going to minimum and back."""

    def _assert_settles(self, house: _House) -> None:
        cycles = [house.car_cycle(0, 300) for _ in range(14)]
        assert house.hass.states.get("switch.car").state == "on"
        assert min(grid for grid, _ in cycles) >= -5000, "the import went over the cap"
        assert all(not writes for _, writes in cycles[-8:]), f"still writing: {cycles}"
        # 300 W house load: 19 A uses the cap up to its margin
        assert house.value("number.car") == 19

    def test_manual_override(self, monkeypatch):
        house = _car_house(monkeypatch)
        house.coord.appliance_overrides = {"a": True}
        self._assert_settles(house)

    def test_cheap_window_target(self, monkeypatch):
        house = _car_house(monkeypatch, allow_grid_supplement=True, cheap_grid_target_current=32)
        house.coord._get_tariff_info = lambda: TariffInfo(0.05, 0.0, 0.1, 0.0)
        self._assert_settles(house)
        assert "grid import cap" in house.coord.control_decisions[0].reason

    def test_house_load_rises_lowers_at_once_and_small_changes_do_not_write(self, monkeypatch):
        house = _car_house(monkeypatch)
        house.coord.appliance_overrides = {"a": True}
        for _ in range(4):
            house.car_cycle(0, 300)
        assert all(not house.car_cycle(0, 300 + w)[1] for w in (80, -60, 100, 0, 150))
        assert house.car_cycle(0, 2300)[1] == [("set_value", 11)]
        assert "grid cap exceeded" in house.coord.control_decisions[0].reason

    def test_raise_after_a_limit_waits_for_the_current_interval(self, monkeypatch):
        house = _car_house(monkeypatch, dynamic_current_interval=300)
        house.coord.appliance_overrides = {"a": True}
        for _ in range(4):
            house.car_cycle(0, 300)
        house.car_cycle(0, 2300)
        writes = [house.car_cycle(0, 300)[1] for _ in range(12)]
        assert all(not w for w in writes[:9])
        assert ("set_value", 19) in [w for cycle in writes for w in cycle]

    def test_the_throttle_does_not_hold_a_reduction_back_over_the_cap(self, monkeypatch):
        """The optimizer lowers the car by itself, far enough: that still has to reach the charger."""
        house = _car_house(monkeypatch, dynamic_current_interval=600, dynamic_current_decrease_bypass=False)
        for _ in range(6):
            house.car_cycle(8000, 300)
        assert house.value("number.car") >= 30
        house.car_cycle(2500, 300)
        assert house.value("number.car") <= 10

    def test_a_stop_over_the_cap_does_not_wait_for_the_switch_interval(self, monkeypatch):
        house = _car_house(monkeypatch, switch_interval=3600)
        for _ in range(6):
            house.car_cycle(8000, 300)
        house.car_cycle(0, 300)
        assert house.hass.states.get("switch.car").state == "off"

    def test_solar_raise_is_not_limited(self, monkeypatch):
        house = _car_house(monkeypatch)
        for _ in range(12):
            house.car_cycle(8000, 300)
        assert house.value("number.car") == 32


def test_unavailable_pv_is_not_a_drop_to_zero(monkeypatch):
    house = _car_house(monkeypatch)
    for _ in range(6):
        house.car_cycle(6000, 1500)
    amps = house.value("number.car")
    house.cycle(pv="unavailable", grid=-20)
    assert "PV drop" not in house.coord.control_decisions[0].reason
    assert house.value("number.car") > 6 and amps > 6


class TestDischargeLimit:
    def _house(self, monkeypatch, state="5000") -> _House:
        house = _House(
            monkeypatch, PUMP,
            {"sensor.pv": 0, "sensor.grid": -100, "sensor.soc": 10, "switch.pump": "off"},
            {"battery_soc": "sensor.soc", "min_battery_soc": 20,
             "battery_max_discharge_entity": "number.limit"},
        )
        house.hass.states._states["number.limit"] = MockState(
            state, {"unit_of_measurement": "W", "max": 5000, "step": 1},
        )
        return house

    def test_set_once_the_entity_is_back(self, monkeypatch):
        house = self._house(monkeypatch, "unavailable")
        assert house.cycle() == [] and house.cycle() == []
        house.set("number.limit", 5000)
        assert house.cycle() == [("set_value", 0.0)]
        assert house.cycle() == []

    def test_inverter_that_lost_the_limit_gets_it_again(self, monkeypatch):
        house = self._house(monkeypatch)
        assert house.cycle() == [("set_value", 0.0)]
        house.set("number.limit", 5000)
        writes = [w for _ in range(30) for w in house.cycle()]
        assert writes == [("set_value", 0.0)]

    def test_entity_that_refuses_the_limit_is_asked_every_five_minutes_only(self, monkeypatch):
        house = self._house(monkeypatch)
        writes = []
        for _ in range(60):
            writes += house.cycle()
            house.set("number.limit", 500)
        assert len(writes) <= 7

    def test_without_protection_a_manual_setting_stays(self, monkeypatch):
        house = self._house(monkeypatch)
        house.cycle(soc=90)
        house.set("number.limit", 3000)
        assert [w for _ in range(30) for w in house.cycle(soc=90)] == []
        assert house.coord.battery_discharge_action == BatteryDischargeAction(should_limit=False)


class TestChargerCurrent:
    def _charging(self, monkeypatch) -> _House:
        house = _car_house(monkeypatch, {"grid_import_cap_w": 0})
        for _ in range(8):
            house.car_cycle(2800, 400)
        assert house.value("number.car") == 10
        return house

    def test_charger_that_resets_itself_is_corrected(self, monkeypatch):
        house = self._charging(monkeypatch)
        house.set("number.car", 32)
        writes = [w for _ in range(100) for w in house.car_cycle(2800, 400)[1]]
        # Lower for a while after it: the import counts in the averages
        assert writes[0] == ("set_value", 10) and len(writes) <= 8
        assert house.value("number.car") == 10

    def test_charger_that_keeps_another_value_is_not_written_for_ever(self, monkeypatch):
        house = self._charging(monkeypatch)
        writes = []
        for _ in range(60):
            house.set("number.car", 12)  # rounds or refuses
            writes += house.cycle(pv=2800, grid=100)
        assert len(writes) <= 3

    def test_an_entity_that_shows_the_measured_current_is_not_written_for_ever(self, monkeypatch):
        house = _car_house(
            monkeypatch, {"grid_import_cap_w": 0}, allow_grid_supplement=True, cheap_grid_target_current=32)
        house.coord._get_tariff_info = lambda: TariffInfo(0.05, 0.0, 0.1, 0.0)
        writes = []
        for i in range(400):
            house.set("number.car", 9.4 + i % 5 * 0.8)
            writes += house.cycle(pv=0, grid=-2600)
        assert len([w for w in writes if w[0] == "set_value"]) <= 2

    def test_late_reading_is_not_written_again(self, monkeypatch):
        house = self._charging(monkeypatch)
        coord = house.coord
        coord._last_applied_current["a"] = 14
        coord._last_current_change_ts["a"] = house.now
        assert coord._device_value("a", "number.car", 14, house.now, 1.0) == 14


def test_start_with_control_disabled_turns_nothing_off():
    """The real __init__: starting disabled is not the switch being turned off."""
    from custom_components.pv_excess_control.coordinator import PvExcessCoordinator

    def base_init(self, hass, *args, **kwargs):
        self.hass = hass
        self.config_entry = kwargs.get("config_entry") or self.__dict__.get("config_entry")
        self.update_interval = kwargs.get("update_interval")

    entry = _make_config_entry()
    for enabled in (False, True):
        entry.data = {**entry.data, "control_enabled": enabled}
        with patch.object(coordinator_module.DataUpdateCoordinator, "__init__", base_init):
            assert PvExcessCoordinator(MockHass(), entry)._was_enabled is enabled


class TestExportOnlySensor:
    def _house(self, monkeypatch, **data) -> _House:
        return _House(
            monkeypatch, PUMP, {"sensor.pv": 3000, "sensor.export": 0, "switch.pump": "on"},
            {"import_export_power": None, "grid_export": "sensor.export", **data},
        )

    def test_load_stops_after_sunset(self, monkeypatch):
        house = self._house(monkeypatch)
        for _ in range(20):
            house.cycle(pv=3000, export=1000)
        for _ in range(20):
            house.cycle(pv=0, export=0)
        assert house.hass.states.get("switch.pump").state == "off"

    def test_no_export_while_the_sun_covers_the_load_keeps_it_running(self, monkeypatch):
        house = self._house(monkeypatch)
        for _ in range(40):
            house.cycle(pv=3000, export=0)  # the rest charges the battery
        assert house.hass.states.get("switch.pump").state == "on"

    def test_less_sun_lowers_the_car_once(self, monkeypatch):
        """The estimate must use the current that was just set, not last cycle's."""
        house = _House(
            monkeypatch, CAR, {"sensor.pv": 5000, "sensor.export": 0, "switch.car": "off", "number.car": 6},
            {"import_export_power": None, "grid_export": "sensor.export"},
        )

        def cycle(pv):
            on = house.hass.states.get("switch.car").state == "on"
            return house.cycle(pv=pv, export=max(pv - 200 - on * house.value("number.car") * 230, 0))

        for _ in range(20):
            cycle(5000)
        assert house.value("number.car") >= 19
        writes = [w for _ in range(10) for w in cycle(2600)]
        assert writes == [("set_value", 11)]
        assert house.hass.states.get("switch.car").state == "on"

    def test_missing_load_sensor_value_stays_unknown(self, monkeypatch):
        house = self._house(monkeypatch, load_power="sensor.load")
        house.cycle(pv=0, export=0, load="unavailable")
        assert house.coord.power_history[-1].excess_power is None


class TestActivations:
    def _house(self, monkeypatch, state: str) -> _House:
        return _House(
            monkeypatch, {**PUMP, "max_daily_activations": 3},
            {"sensor.pv": 5000, "sensor.grid": 2000, "switch.pump": state},
        )

    def test_unavailable_blip_is_no_activation(self, monkeypatch):
        house = self._house(monkeypatch, "on")
        for state in ("on", "unavailable", "on", "unavailable", "on"):
            house.set("switch.pump", state)
            house.cycle()
        assert house.coord._activations_today == {}

    def test_unavailable_at_startup_is_no_activation(self, monkeypatch):
        house = self._house(monkeypatch, "unavailable")
        house.cycle()
        house.set("switch.pump", "on")
        house.cycle()
        assert house.coord._activations_today == {}

    def test_real_start_counts(self, monkeypatch):
        house = self._house(monkeypatch, "off")
        house.coord._enabled = True
        house.coord._get_appliance_states(house.coord._get_appliance_configs())
        house.set("switch.pump", "on")
        house.coord._get_appliance_states(house.coord._get_appliance_configs())
        assert house.coord._activations_today == {"a": 1}


def test_interval_counts_elapsed_time_when_the_clock_goes_back(monkeypatch):
    monkeypatch.setitem(os.environ, "TZ", "Europe/Berlin")
    time.tzset()
    try:
        house = _House(monkeypatch, {**PUMP, "switch_interval": 300},
                       {"sensor.pv": 0, "sensor.grid": -150, "switch.pump": "on"})
        # Switched on at 02:50 summer time; now it is 02:05 winter time, 15 min later
        house.coord._last_state_change["a"] = datetime(2026, 10, 25, 2, 50)
        house.now = datetime(2026, 10, 25, 2, 5, fold=1)
        house.coord._startup_time = datetime(2026, 10, 25, 1, 0)
        decision = coordinator_module.ControlDecision("a", coordinator_module.Action.OFF, None, "Shed", False)
        result = MagicMock(decisions=[decision], battery_discharge_action=BatteryDischargeAction(False))
        asyncio.get_event_loop().run_until_complete(house.coord._apply_decisions(result))
        assert house.hass.states.get("switch.pump").state == "off"
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize("dynamic, reloads", [(True, 1), (False, 0)])
def test_turning_dynamic_current_on_reloads(dynamic, reloads):
    sub = MagicMock()
    sub.data = {**PUMP, "dynamic_current": False}
    entry = _make_config_entry(subentries={"a": sub})
    hass = MagicMock()
    hass.config_entries.async_reload = AsyncMock()
    hass.data = {DOMAIN: {
        f"{entry.entry_id}_config_snapshot": dict(entry.data),
        f"{entry.entry_id}_subentry_count": 1,
        f"{entry.entry_id}_dynamic_ids": frozenset(),
    }}
    sub.data = {**PUMP, "nominal_power": 1200, "dynamic_current": dynamic}
    asyncio.get_event_loop().run_until_complete(_async_update_listener(hass, entry))
    assert hass.config_entries.async_reload.await_count == reloads


def test_number_entity_saves_without_an_error(caplog):
    """async_update_subentry is no coroutine: awaiting its result raised after every save."""
    from custom_components.pv_excess_control.number import AppliancePriorityNumber

    sub = MagicMock()
    sub.data = {**PUMP}
    coord = _make_coordinator(entry=_make_config_entry(subentries={"a": sub}))
    number = AppliancePriorityNumber(coord, "a", "pump")
    number.hass = MagicMock()
    number.hass.config_entries.async_update_subentry = MagicMock(return_value=True)
    number.async_write_ha_state = MagicMock()
    with caplog.at_level("DEBUG"):
        asyncio.get_event_loop().run_until_complete(number.async_set_native_value(5))
    number.hass.config_entries.async_update_subentry.assert_called_once()
    assert "Could not persist" not in caplog.text


@pytest.mark.parametrize("bad", ["nan", "inf", "-5"])
def test_unusable_forecast_numbers_are_left_out(bad):
    def state(attributes=None):
        return {"sensor.f": {"state": bad, "attributes": attributes or {}}}

    assert GenericForecastProvider("sensor.f").get_forecast(state()).remaining_today_kwh == 0.0
    solcast = SolcastProvider("sensor.f").get_forecast(state({
        "forecast_tomorrow": bad,
        "forecasts": [
            {"period_start": "2026-06-01T10:00:00+00:00", "pv_estimate": float(bad)},
            {"period_start": "2026-06-01T10:30:00+00:00", "pv_estimate": None},
            {"period_start": "2026-06-01T11:00:00+00:00", "pv_estimate": 2.0},
        ],
    }))
    assert solcast.tomorrow_total_kwh is None
    assert [h.expected_watts for h in solcast.hourly_breakdown] == [2000.0]
    watts = {"2026-06-01T10:00:00+00:00": bad, "2026-06-01T11:00:00+00:00": 500}
    solar = ForecastSolarProvider("sensor.f").get_forecast(state({"watts": watts}))
    assert [h.expected_watts for h in solar.hourly_breakdown] == [500.0]


def test_daily_counters_are_saved_from_the_cycle(monkeypatch):
    """A crash must not lose the whole day: every cycle asks for a save."""
    house = _House(monkeypatch, PUMP, {"sensor.pv": 5000, "sensor.grid": 2000, "switch.pump": "on"})
    house.coord._schedule_daily_save = MagicMock()
    house.cycle()
    house.cycle()
    assert house.coord._schedule_daily_save.call_count == 2


class TestCheapGridUnderTheCap:
    """A cheap window does not lift the import cap."""

    def _run(self, monkeypatch, appliance, states, house_load, cycles=120):
        house = _House(monkeypatch, {**appliance, "allow_grid_supplement": True},
                       {"sensor.pv": 0, "sensor.grid": 0, **states})
        house.coord._get_tariff_info = lambda: TariffInfo(0.05, 0.0, 0.1, 0.0)
        switch, grids, writes = appliance["appliance_entity"], [], []
        for i in range(cycles):
            on = house.hass.states.get(switch).state == "on"
            watts = 1000 if switch == "switch.pump" else (on and house.value("number.car") * 690)
            grids.append(-house_load(i) - (watts if on else 0))
            writes += house.cycle(pv=0, grid=grids[-1])
        return house, grids, writes

    def test_an_appliance_that_does_not_fit_waits(self, monkeypatch):
        house, grids, writes = self._run(monkeypatch, PUMP, {"switch.pump": "off"}, lambda i: 4500)
        assert writes == [] and min(grids) == -4500
        assert "import cap" in house.coord.control_decisions[0].reason

    def test_it_stops_when_the_house_needs_the_room_and_comes_back_later(self, monkeypatch):
        house, grids, writes = self._run(
            monkeypatch, PUMP, {"switch.pump": "off"}, lambda i: 4500 if 40 <= i < 80 else 500)
        assert [w[0] for w in writes] == ["turn_on", "turn_off", "turn_on"]
        assert sum(g < -5000 for g in grids) == 1

    def test_a_car_at_its_minimum_stops(self, monkeypatch):
        car = {**CAR, "phases": 3, "max_current": 16}
        _, grids, writes = self._run(
            monkeypatch, car, {"switch.car": "off", "number.car": 6}, lambda i: 500 if i < 20 else 1500)
        assert writes[-1][0] == "turn_off"
        assert sum(g < -5000 for g in grids) == 1


def test_a_car_waiting_to_start_is_no_room_for_another_load(monkeypatch):
    """It draws nothing yet, so nothing can be freed: the pump must not start and stop in turns."""
    house = _House(
        monkeypatch, {**PUMP, "allow_grid_supplement": True, "switch_interval": 0},
        {"sensor.pv": 0, "sensor.grid": 0, "switch.pump": "off", "switch.car": "off", "number.car": 6},
    )
    car = MagicMock()
    car.data = {**CAR, "allow_grid_supplement": True, "cheap_grid_target_current": 32, "appliance_priority": 900}
    house.coord.config_entry.subentries["b"] = car
    house.coord._get_tariff_info = lambda: TariffInfo(0.05, 0.0, 0.1, 0.0)
    assert [w for _ in range(20) for w in house.cycle(pv=0, grid=-4500)] == []


def test_a_lost_discharge_limit_is_asked_for_until_it_holds(monkeypatch):
    house = TestDischargeLimit()._house(monkeypatch)
    action = BatteryDischargeAction(should_limit=True, max_discharge_watts=0)
    entity = house.coord.config_entry.data["battery_max_discharge_entity"]

    def protect(cycles, works):
        for _ in range(cycles):
            house.now += timedelta(seconds=30)
            asyncio.get_event_loop().run_until_complete(house.coord._apply_battery_discharge_limit(action))
            if not works:
                house.set(entity, 5000)

    protect(60, works=False)
    protect(20, works=True)
    assert house.value(entity) == 0
    assert len(house.hass.services.calls) <= 8


def test_a_sleeping_car_counts_for_nothing_with_an_export_sensor_only(monkeypatch):
    house = _House(
        monkeypatch, {**CAR, "ev_charging_entity": "sensor.charging"},
        {"sensor.pv": 2000, "sensor.export": 0, "switch.car": "on", "number.car": 16, "sensor.charging": "complete"},
        {"import_export_power": None, "grid_export": "sensor.export"},
    )
    for _ in range(3):
        house.cycle()
    assert house.coord.power_history[-1].excess_power == 0


def _load(name: str, watts: float, priority: int, **extra) -> dict:
    return {"appliance_name": name, "appliance_entity": f"switch.{name}", "nominal_power": watts,
            "appliance_priority": priority, **extra}


class _Loads(_House):
    """Several appliances; the grid reading follows from what is switched on. Cheap tariff, cap 5000 W."""

    def __init__(self, monkeypatch, *appliances: dict, on=(), states=None, data=None, price=0.05):
        self.loads = {a["appliance_name"]: a for a in appliances}
        all_states = {"sensor.pv": 0, "sensor.grid": 0, "sensor.export": 0}
        for name in self.loads:
            all_states[f"switch.{name}"] = "on" if name in on else "off"
            all_states[f"number.{name}"] = 6
        super().__init__(monkeypatch, appliances[0], {**all_states, **(states or {})}, data)
        subs = self.coord.config_entry.subentries
        subs.clear()
        for name, appliance in self.loads.items():
            subs[name] = MagicMock()
            subs[name].data = appliance
        self.coord._get_tariff_info = lambda: TariffInfo(price, 0.0, 0.1, 0.0)
        self.drawn: dict[str, float] = {}  # real draw of a car that does not follow its setting

    def is_on(self, name: str) -> bool:
        return self.hass.states.get(f"switch.{name}").state == "on"

    def watts(self, name: str) -> float:
        a = self.loads[name]
        if not self.is_on(name):
            return 0.0
        if name in self.drawn:
            return self.drawn[name]
        return self.value(f"number.{name}") * 230 * a.get("phases", 1) if a.get("dynamic_current") else a["nominal_power"]

    def run(self, cycles: int, pv: float = 0, load: float = 0) -> list[float]:
        """Net grid power (negative = import) as read in each cycle."""
        seen = []
        for _ in range(cycles):
            net = pv - load - sum(map(self.watts, self.loads))
            seen.append(net)
            self.cycle(pv=pv, grid=net, export=max(net, 0))
        return seen

    def reason(self, name: str) -> str:
        return next(d.reason for d in self.coord.control_decisions if d.appliance_id == name)

    def switches(self, name: str) -> int:
        return sum(c[2]["entity_id"] == f"switch.{name}" for c in self.hass.services.calls)


GRID = {"allow_grid_supplement": True}


def _car_load(name: str, priority: int, **extra) -> dict:
    return {**_load(name, 3680, priority), "dynamic_current": True, "current_entity": f"number.{name}",
            "min_current": 6, "max_current": 16, "current_step": 1, **extra}


class TestImportCapWithSeveralLoads:
    def test_a_pump_shared_with_a_blocked_load_still_runs(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 100, 5), _load("big", 4600, 2, requires_appliance="pump", **GRID),
            _load("small", 1500, 3, requires_appliance="pump", **GRID))
        house.run(40, load=1000)
        assert (house.is_on("pump"), house.is_on("big"), house.is_on("small")) == (True, False, True)

    def test_a_load_does_not_run_without_its_blocked_pump(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 2500, 3, **GRID), _load("heater", 800, 1, requires_appliance="pump", **GRID))
        house.run(40, load=2300)
        assert house.hass.services.calls == []
        assert "import cap" in house.reason("heater")

    def test_a_waiting_load_does_not_keep_its_pump_on(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 1400, 5), _load("heater", 1500, 1, requires_appliance="pump", **GRID),
            on=("pump",))
        assert house.run(40, load=4000)[-1] == -4000
        assert house.switches("pump") == 1

    def test_a_helper_does_not_start_for_a_waiting_load(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 100, 5, helper_only=True),
            _load("heater", 4600, 1, requires_appliance="pump", **GRID))
        house.run(20, load=1000)
        assert house.hass.services.calls == []

    @pytest.mark.parametrize("draw", [0.0, 500.0])
    def test_a_car_that_draws_little_costs_no_other_load_its_power(self, monkeypatch, draw):
        """Lowering its setting frees nothing: the car that does charge gives way by 1 A per 230 W."""
        car = {"dynamic_current": True, "min_current": 6, "max_current": 16, "current_step": 1,
               "cheap_grid_target_current": 16, **GRID}
        house = _Loads(
            monkeypatch, _load("one", 3680, 1, current_entity="number.one", **car),
            _load("heater", 1000 - draw, 3, **GRID),
            _load("two", 11040, 9, phases=3, current_entity="number.two", ev_charging_entity="sensor.two",
                  actual_power_entity="sensor.power", **car),
            on=("one", "heater", "two"),
            states={"number.one": 16, "number.two": 16, "sensor.two": "charging" if draw else "stopped",
                    "sensor.power": draw},
        )
        house.drawn["two"] = draw
        house.run(10, load=200)
        house.run(3, load=500)
        assert house.is_on("one") and house.is_on("heater")
        assert (house.value("number.one"), house.value("number.two")) == (15, 16)

    @pytest.mark.parametrize("held_by", ["interval", "unavailable"])
    def test_a_start_that_cannot_happen_reserves_nothing(self, monkeypatch, held_by):
        house = _Loads(
            monkeypatch, _load("heater", 3000, 1, restart_interval=3600, **GRID),
            {**_load("car", 3680, 5, **GRID), "dynamic_current": True, "current_entity": "number.car",
             "min_current": 6, "max_current": 16, "current_step": 1, "cheap_grid_target_current": 16},
            on=("car",), states={"number.car": 16})
        if held_by == "interval":
            house.coord._last_state_change["heater"] = house.now
        else:
            house.set("switch.heater", "unavailable")
        house.run(20, load=300)
        assert house.value("number.car") == 16 and not house.is_on("heater")

    @pytest.mark.parametrize("grid", [{}, GRID])
    def test_the_cap_beats_an_unmet_minimum_runtime(self, monkeypatch, grid):
        house = _Loads(
            monkeypatch, _load("boiler", 2000, 5, min_daily_runtime=180, schedule_deadline="13:00", **grid),
            on=("boiler",))
        house.run(10, load=500)
        assert house.is_on("boiler")
        assert house.run(60, load=3200)[-1] == -3200
        assert house.switches("boiler") == 1
        assert "import cap" in house.reason("boiler")

    def test_an_on_only_load_is_never_stopped(self, monkeypatch):
        house = _Loads(monkeypatch, _load("washer", 2000, 5, on_only=True, **GRID), on=("washer",))
        house.run(20, load=4000)
        assert house.is_on("washer")

    def test_the_lowest_priority_stops_also_when_it_runs_on_the_sun(self, monkeypatch):
        car = {"dynamic_current": True, "min_current": 6, "max_current": 16, "current_step": 1}
        house = _Loads(
            monkeypatch, _load("first", 11040, 1, phases=3, current_entity="number.first", **car, **GRID),
            _load("last", 3680, 8, current_entity="number.last", **car),
            on=("first", "last"), data={"grid_import_cap_w": 2500})
        house.run(20, pv=3000, load=200)
        assert house.is_on("first") and not house.is_on("last")

    @pytest.mark.parametrize("extra", [{}, {"load_power": "sensor.load"}])
    def test_it_holds_without_an_import_sensor(self, monkeypatch, extra):
        house = _Loads(
            monkeypatch,
            {**_load("car", 11040, 1, phases=3, **GRID), "dynamic_current": True, "current_entity": "number.car",
             "min_current": 6, "max_current": 16, "current_step": 1, "cheap_grid_target_current": 16},
            data={"import_export_power": None, "grid_export": "sensor.export", **extra})
        for _ in range(20):
            house.set("sensor.load", 500 + house.watts("car"))
            house.run(1, load=500)
        assert house.is_on("car") and house.value("number.car") == 6

    def test_a_battery_that_may_cover_the_load_is_not_import(self, monkeypatch):
        """Its power is not measured: the export sensor alone must not stop anything."""
        house = _Loads(
            monkeypatch, _load("boiler", 2000, 1, min_daily_runtime=600), on=("boiler",), states={"sensor.soc": 80},
            data={"import_export_power": None, "grid_export": "sensor.export", "load_power": "sensor.load",
                  "battery_soc": "sensor.soc"}, price=0.3)
        house.set("sensor.load", 6000)
        house.run(20)
        assert house.is_on("boiler")

    @pytest.mark.parametrize("measured", [True, False])
    def test_the_battery_stopping_counts_before_a_start(self, monkeypatch, measured):
        """A 3 kW house on the battery and a 2.5 kW load: on cheap power the battery stops, and 5.5 kW is too much."""
        house = _Loads(
            monkeypatch, _load("heater", 2500, 1, switch_interval=60, **GRID),
            states={"number.limit": 5000, "sensor.battery": 0},
            data={"battery_max_discharge_entity": "number.limit", "battery_max_discharge_default": 5000,
                  **({"battery_power": "sensor.battery"} if measured else {})})
        for _ in range(60):
            battery = min(3000 + house.watts("heater"), house.value("number.limit"))
            house.set("sensor.battery", -battery)
            house.run(1, load=3000 - battery)
        assert house.switches("heater") == (0 if measured else 2)

    def test_a_start_lowers_cars_of_lower_priority_to_make_room(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("heater", 2500, 1, **GRID), _car_load("car", 5, cheap_grid_target_current=16, **GRID),
            on=("car",), states={"number.car": 16})
        assert min(house.run(20, load=500)) >= -5000
        assert house.is_on("heater") and house.is_on("car")
        assert house.value("number.car") == 8

    def test_a_stop_held_by_its_interval_makes_no_room(self, monkeypatch):
        """The boiler stays on for now: counting it as gone would start the heater into the cap."""
        house = _Loads(
            monkeypatch, _load("boiler", 2500, 5, requires_appliance="gone"),
            _load("heater", 2500, 1, **GRID), on=("boiler",))
        house.coord._last_state_change["boiler"] = house.now
        assert min(house.run(8, load=500)) >= -5000
        assert house.is_on("boiler") and not house.is_on("heater")

    def test_a_manual_override_is_never_stopped(self, monkeypatch):
        house = _Loads(monkeypatch, _load("boiler", 2000, 9), _load("heater", 1500, 1, **GRID), on=("boiler", "heater"))
        house.coord.appliance_overrides = {"boiler": True}
        house.run(5, load=2500)
        assert house.is_on("boiler") and not house.is_on("heater")

    def test_what_draws_nothing_is_not_stopped(self, monkeypatch):
        idle = _load("idle", 2000, 9, actual_power_entity="sensor.idle", min_daily_runtime=600)
        house = _Loads(monkeypatch, idle, _load("heater", 1500, 1, **GRID), on=("idle", "heater"),
                       states={"sensor.idle": 0})
        house.drawn["idle"] = 0.0
        house.run(5, load=4000)
        assert house.is_on("idle") and not house.is_on("heater")

    def test_a_pump_stops_after_the_load_that_needs_it_and_no_other_load_does(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 1400, 9, **GRID), _load("heater", 1500, 5, requires_appliance="pump", **GRID),
            _load("boiler", 1000, 1, **GRID), on=("pump", "heater", "boiler"))
        house.run(1, load=500)
        house.run(5, load=3500)
        assert house.is_on("boiler") and not house.is_on("heater") and not house.is_on("pump")
        assert house.switches("boiler") == 0

    @pytest.mark.parametrize("cap", [0, 5000])
    def test_a_pump_does_not_start_before_the_load_that_needs_it_can(self, monkeypatch, cap):
        house = _Loads(
            monkeypatch, _load("pump", 100, 9),
            _load("heater", 1500, 5, requires_appliance="pump", restart_interval=600, **GRID),
            data={"grid_import_cap_w": cap})
        house.coord._last_state_change["heater"] = house.now
        house.run(15)
        assert not house.is_on("pump") and "cannot be switched on yet" in house.reason("heater")
        house.run(6)
        assert house.is_on("pump") and house.is_on("heater")

    def test_a_start_counts_with_everything_it_needs(self, monkeypatch):
        """Three loads of 1500 W, each needing the next one, and 1500 W for the house: one too many."""
        house = _Loads(
            monkeypatch, _load("a", 1500, 1, requires_appliance="b", **GRID),
            _load("b", 1500, 2, requires_appliance="c", **GRID), _load("c", 1500, 3, **GRID))
        assert min(house.run(20, load=1500)) == -4500
        assert (house.is_on("a"), house.is_on("b"), house.is_on("c")) == (False, True, True)

    def test_a_pump_stays_on_while_a_load_that_may_not_stop_needs_it(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 500, 9, **GRID),
            _load("washer", 1500, 5, on_only=True, requires_appliance="pump", **GRID), on=("pump", "washer"))
        house.run(10, load=4000)
        assert house.switches("pump") == house.switches("washer") == 0

    def test_a_sleeping_car_with_an_override_leaves_the_others_alone_and_wakes_under_the_cap(self, monkeypatch):
        house = _Loads(
            monkeypatch, _car_load("other", 1, cheap_grid_target_current=10, **GRID),
            _car_load("car", 9, max_current=32, ev_charging_entity="sensor.charging", nominal_power=7360),
            on=("other", "car"), states={"number.other": 10, "sensor.charging": "stopped"})
        house.coord.appliance_overrides = {"car": True}
        house.drawn["car"] = 0.0
        house.run(6, load=1500)
        assert house.value("number.other") == 10
        assert house.value("number.car") == 6  # 1500 + 2300 + 32 A would be far over the cap

    def test_a_deadline_load_stopped_by_the_cap_waits_for_its_interval(self, monkeypatch):
        """A hob switching every minute: the deadline start skips the interval, but not after such a stop."""
        house = _Loads(
            monkeypatch, _load("boiler", 2000, 5, min_daily_runtime=180, schedule_deadline="13:00"),
            on=("boiler",), price=0.3)
        for minute in range(60):
            house.run(2, load=1500 + 2000 * (minute % 2))
        assert 2 <= house.switches("boiler") <= 60 / 5 * 2

    def test_a_start_that_will_hold_the_battery_back_counts_what_it_gives(self, monkeypatch):
        """Started for its deadline, the load runs on cheap grid power one cycle later, and the battery stops."""
        house = _Loads(
            monkeypatch,
            _load("boiler", 2500, 1, min_daily_runtime=180, schedule_deadline="13:00", max_grid_power=500, **GRID),
            states={"number.limit": 5000, "sensor.battery": 0},
            data={"battery_max_discharge_entity": "number.limit", "battery_max_discharge_default": 5000,
                  "battery_power": "sensor.battery"})
        for _ in range(60):
            battery = min(3000 + house.watts("boiler"), house.value("number.limit"))
            house.set("sensor.battery", -battery)
            house.run(1, load=3000 - battery)
        assert house.switches("boiler") == 0

    @pytest.mark.parametrize("battery", [False, True])
    def test_sun_the_meter_does_not_show_is_room_for_a_start(self, monkeypatch, battery):
        """No export sensor, or a battery that takes the surplus until a load needs it."""
        house = _Loads(
            monkeypatch, _load("heater", 4900, 1), price=0.3, states={"sensor.battery": 5000 if battery else 0},
            data={"import_export_power": None, "load_power": "sensor.load",
                  **({"grid_export": "sensor.export", "battery_power": "sensor.battery"} if battery else {})})
        for _ in range(10):
            house.set("sensor.load", 500 + house.watts("heater"))
            house.cycle(pv=8000, export=0)
        assert house.is_on("heater")

    @pytest.mark.parametrize("sensors", [
        {"battery_power": "sensor.battery"},
        {"battery_soc": "sensor.soc", "battery_charge_power": "sensor.charge", "battery_discharge_power": "sensor.battery"},
        {"battery_charge_power": "sensor.charge"},
    ])
    def test_a_missing_battery_reading_is_not_import(self, monkeypatch, sensors):
        house = _Loads(
            monkeypatch, _load("boiler", 2000, 1, min_daily_runtime=600), on=("boiler",), price=0.3,
            states={"sensor.battery": "unavailable", "sensor.charge": 0, "sensor.soc": 80, "sensor.load": 6000},
            data={"import_export_power": None, "grid_export": "sensor.export", "load_power": "sensor.load", **sensors})
        for _ in range(5):
            house.cycle(pv=0, export=0)
        assert house.is_on("boiler")

    def test_a_charger_that_goes_offline_is_not_import(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("boiler", 2000, 1, **GRID), _car_load("car", 5, phases=3), on=("boiler",),
            states={"number.car": 16}, data={"import_export_power": None, "grid_export": "sensor.export"})
        house.run(5, load=300)
        house.set("switch.car", "unavailable")
        house.run(5, load=300)
        assert house.is_on("boiler")

    def test_a_pump_started_for_a_running_load_counts_too(self, monkeypatch):
        house = _Loads(monkeypatch, _load("pump", 2500, 5, **GRID), _load("heater", 1500, 1, requires_appliance="pump"),
                       on=("heater",))
        house.coord.appliance_overrides = {"heater": True}
        assert min(house.run(20, load=2500)) >= -5000

    def test_a_load_that_cannot_start_does_not_protect_its_pump(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 1500, 5, **GRID),
            _load("heater", 1000, 1, requires_appliance="pump", restart_interval=3600, **GRID), on=("pump",))
        house.coord._last_state_change["heater"] = house.now
        house.run(4, load=1000)
        assert house.run(20, load=4000)[2:] == [-4000] * 18

    def test_a_load_waits_for_a_pump_that_is_unavailable(self, monkeypatch):
        house = _Loads(monkeypatch, _load("pump", 100, 5), _load("heater", 1500, 1, requires_appliance="pump", **GRID),
                       states={"switch.pump": "unavailable"})
        house.run(30)
        assert house.switches("heater") == 0

    def test_a_switch_that_was_never_used_can_be_switched(self, monkeypatch):
        """Its state is unknown until then, and Home Assistant does switch it."""
        house = _Loads(monkeypatch, _load("heater", 3000, 1, **GRID), states={"switch.heater": "unknown"})
        house.run(5, load=3000)
        assert house.switches("heater") == 0 and "import cap" in house.reason("heater")
        house.run(5, load=500)
        assert house.is_on("heater")

    def test_a_battery_limit_that_cannot_be_set_changes_nothing(self, monkeypatch):
        house = _Loads(
            monkeypatch, _car_load("car", 1, cheap_grid_target_current=16, **GRID), on=("car",),
            states={"number.car": 16, "number.limit": "unavailable", "sensor.battery": -3000},
            data={"battery_max_discharge_entity": "number.limit", "battery_power": "sensor.battery"})
        house.run(10)
        assert house.value("number.car") == 16

    def test_a_slow_meter_stops_one_load_for_one_excess(self, monkeypatch):
        house = _Loads(monkeypatch, *(_load(f"l{i}", 1000, i, switch_interval=60, **GRID) for i in (1, 2, 3)),
                       on=("l1", "l2", "l3"))
        house.run(5, load=1000)
        for _ in range(2):
            house.cycle(pv=0, grid=-5500)
        assert [house.is_on(f"l{i}") for i in (1, 2, 3)] == [True, True, False]

    def test_the_pv_drop_brake_does_not_start_a_car(self, monkeypatch):
        house = _Loads(monkeypatch, _car_load("car", 1, restart_interval=3600, cheap_grid_target_current=10, **GRID))
        house.coord._last_state_change["car"] = house.now
        house.run(4, pv=5000, load=3000)
        house.run(4, pv=500, load=3000)
        assert house.switches("car") == 0


class _HybridHouse(_Loads):
    """Export and load sensors, separate battery sensors, no import sensor. The battery takes what is left."""

    def __init__(self, monkeypatch, *appliances, **kw):
        super().__init__(monkeypatch, *appliances, states={"sensor.charge": 0, "sensor.discharge": 0, "sensor.load": 0},
                         data={"import_export_power": None, "grid_export": "sensor.export", "load_power": "sensor.load",
                               "battery_charge_power": "sensor.charge", "battery_discharge_power": "sensor.discharge"}, **kw)
        self.late = [0.0]
        self.imports: list[float] = []  # real import of each cycle

    def run_battery(self, cycles, pv, load=500, grid_charge=0.0, late=0, error=0.0, missing=()):
        """``late``: cycles the battery readings lag behind; ``error``: W the charge sensor reads too much."""
        for _ in range(cycles):
            total = load + sum(map(self.watts, self.loads))
            self.late.append(grid_charge or pv - total)
            battery = self.late[-1 - min(late, len(self.late) - 1)]
            self.set("sensor.charge", battery + error if battery > 0 else 0)
            self.set("sensor.discharge", max(-battery, 0))
            self.set("sensor.load", total)
            for name in missing:
                self.set(f"sensor.{name}", "unavailable")
            self.imports.append(total + battery - pv)
            self.cycle(pv=pv, export=0)


class TestImportWorkedOutFromTheBattery:
    def test_charging_from_the_grid_is_import(self, monkeypatch):
        """At night: 500 W house, 4400 W into the battery, and no room for 2800 W more."""
        house = _HybridHouse(monkeypatch, _load("heater", 2800, 1, **GRID))
        house.run_battery(10, pv=0, grid_charge=4400)
        assert house.switches("heater") == 0 and "import cap" in house.reason("heater")

    def test_a_running_load_stops_when_the_battery_starts_to_charge(self, monkeypatch):
        house = _HybridHouse(monkeypatch, _load("heater", 2800, 1, **GRID), on=("heater",))
        house.run_battery(5, pv=0, grid_charge=100)
        assert house.is_on("heater")
        house.run_battery(5, pv=0, grid_charge=4400)
        assert not house.is_on("heater")

    def test_a_missing_charge_reading_is_not_room(self, monkeypatch):
        house = _HybridHouse(monkeypatch, _load("heater", 2800, 1, **GRID))
        house.run_battery(5, pv=0, grid_charge=4400)
        house.set("sensor.charge", "unavailable")
        house.cycle()
        assert house.switches("heater") == 0

    @pytest.mark.parametrize("error", [0, 1, 200])
    def test_sun_into_the_battery_is_room_also_if_the_sensors_do_not_match(self, monkeypatch, error):
        house = _HybridHouse(monkeypatch, _load("heater", 5500, 1), price=0.3)
        house.run_battery(10, pv=8000, error=error)
        assert house.is_on("heater")

    @pytest.mark.parametrize("late", [1, 2])
    def test_a_late_battery_reading_stops_nothing(self, monkeypatch, late):
        """Its old charging power and the new load together look like 5500 W of import."""
        house = _HybridHouse(monkeypatch, _load("heater", 5500, 1), price=0.3)
        house.run_battery(60, pv=9500, late=late)
        assert house.is_on("heater") and house.switches("heater") == 1


class TestImportDuringADropout:
    """Battery empty (``grid_charge=1``: it neither delivers nor really charges), cheap power, cap 5000 W."""

    MISSING = [("charge",), ("discharge",), ("charge", "discharge"), ("load",), ("load", "charge", "discharge")]

    @staticmethod
    def _car(**extra):
        return _car_load("car", 3, cheap_grid_target_current=32, **{"max_current": 32, **GRID, **extra})

    @pytest.mark.parametrize("missing", MISSING)
    def test_nothing_is_added_to_a_full_connection(self, monkeypatch, missing):
        house = _HybridHouse(monkeypatch, self._car(), _load("heater", 2800, 7, **GRID))
        house.run_battery(12, pv=0, load=1000, grid_charge=1)
        assert house.is_on("car")
        house.run_battery(20, pv=0, load=1000, grid_charge=1, missing=missing)
        assert house.is_on("car") and max(house.imports) <= 5000

    @pytest.mark.parametrize("missing", MISSING)
    def test_it_holds_when_the_readings_were_never_there(self, monkeypatch, missing):
        house = _HybridHouse(monkeypatch, self._car(), _load("heater", 2800, 7, **GRID))
        house.run_battery(20, pv=0, load=1000, grid_charge=1, missing=missing)
        assert max(house.imports) <= 5000

    def test_a_stop_counts_also_when_the_next_reading_is_missing(self, monkeypatch):
        """5300 W stops the heater. The old value must not stop the pump as well."""
        house = _HybridHouse(monkeypatch, _load("pump", 1000, 5, **GRID), _load("heater", 2800, 7, **GRID),
                             on=("pump", "heater"))
        house.run_battery(8, pv=0, grid_charge=1)
        while house.is_on("heater"):
            house.run_battery(1, pv=0, load=1500, grid_charge=1)
        house.run_battery(5, pv=0, grid_charge=1, missing=("load",))
        assert house.is_on("pump") and not house.is_on("heater")

    def test_an_overload_the_other_readings_prove_is_cut_back(self, monkeypatch):
        """The battery delivers nothing, so what the sun does not cover is import."""
        house = _HybridHouse(monkeypatch, _load("heater", 2800, 7, **GRID), on=("heater",))
        house.run_battery(5, pv=0, grid_charge=1, missing=("charge",))
        assert house.is_on("heater")
        house.run_battery(5, pv=0, load=3000, grid_charge=1, missing=("charge",))
        assert not house.is_on("heater")

    def test_the_sun_still_starts_a_load_without_a_charge_reading(self, monkeypatch):
        house = _HybridHouse(monkeypatch, _load("heater", 2800, 7), price=0.3)
        house.run_battery(10, pv=8000, missing=("charge",))
        assert house.is_on("heater")


    @pytest.mark.parametrize("before, missing", [
        ({"load": 4000, "grid_charge": 1}, ("charge", "discharge")), ({"load": 500, "grid_charge": 4400}, ("charge",)),
    ])
    def test_an_old_load_or_charge_does_not_block_the_night(self, monkeypatch, before, missing):
        """An oven, or the battery charging from the grid, when the sensor fails. Both end soon after."""
        house = _HybridHouse(monkeypatch, self._car())
        house.coord._get_tariff_info = lambda: TariffInfo(0.3, 0.0, 0.1, 0.0)
        house.run_battery(8, pv=0, **before)
        house.run_battery(5, pv=0, **before, missing=missing)
        house.coord._get_tariff_info = lambda: TariffInfo(0.05, 0.0, 0.1, 0.0)
        house.run_battery(130, pv=0, grid_charge=1, missing=missing)
        assert house.is_on("car") and max(house.imports[-100:]) <= 5000

    @pytest.mark.parametrize("off", ["_startup_time", "_enabled"])
    def test_one_high_value_after_a_pause_stops_nothing(self, monkeypatch, off):
        house = _HybridHouse(monkeypatch, _load("heater", 2800, 7), on=("heater",), price=0.3)
        if off == "_enabled":
            house.coord._enabled = house.coord._was_enabled = False
        else:
            house.coord._startup_time = house.now
        house.run_battery(3, pv=8000)
        house.coord._enabled, house.coord._startup_time = True, house.now - timedelta(hours=1)
        house.set("sensor.load", 6800)
        house.set("sensor.charge", 7000)
        house.cycle(pv=8000, export=0)
        assert house.is_on("heater")

    def test_a_guess_stops_nothing(self, monkeypatch):
        """The car sleeps. Its own status and the load sensor fail together: it may draw 16 A now, or not."""
        house = _HybridHouse(
            monkeypatch, _car_load("car", 3, ev_charging_entity="sensor.status", **GRID), _load("heater", 2800, 7, **GRID),
            on=("car", "heater"))
        house.hass.states._states["sensor.status"] = MockState("stopped")
        house.set("number.car", 16)
        house.drawn["car"] = 0.0
        house.run_battery(8, pv=0, grid_charge=1)
        house.set("sensor.status", "unavailable")
        house.run_battery(8, pv=0, grid_charge=1, missing=("load",))
        assert house.is_on("heater")

    def test_an_idle_battery_reading_proves_no_import(self, monkeypatch):
        """The charge sensor shows 5 W. The battery may still cover the house: its discharge reading is missing."""
        house = _HybridHouse(monkeypatch, _load("heater", 2800, 7, **GRID), on=("heater",))
        house.run_battery(5, pv=0)
        for _ in range(5):
            house.set("sensor.load", 6000)
            house.set("sensor.charge", 5)
            house.set("sensor.discharge", "unavailable")
            house.cycle(pv=0, export=0)
        assert house.is_on("heater")


def test_a_pump_is_not_stopped_while_an_undecided_load_needs_it(monkeypatch):
    house = _Loads(monkeypatch, _load("pump", 1000, 5), _load("heater", 2800, 7, requires_appliance="pump"),
                   on=("pump", "heater"))
    house.run(1)  # fills the states
    result = MagicMock(decisions=[ControlDecision("pump", Action.ON, None, "", False)])
    house.coord._stop_over_cap(result, 5300, 5300, 5000)
    assert result.decisions[0].action == Action.ON


@pytest.mark.parametrize("pump, pv", [({"end_before": "12:15:00"}, 3000), ({}, 0)])
def test_the_switch_interval_does_not_keep_a_load_on_without_its_pump(monkeypatch, pump, pv):
    """The heater just started when the sun goes and the pump stops."""
    house = _Loads(monkeypatch, _load("pump", 1000, 5, **pump),
                   _load("heater", 2800, 7, requires_appliance="pump", switch_interval=900), price=0.3)
    house.run(25, pv=8000, load=500)
    assert house.is_on("heater")
    for _ in range(40):
        house.run(1, pv=pv, load=500)
        assert house.is_on("pump") or not house.is_on("heater")
    assert not house.is_on("heater")


class TestDependencyThatMayNotRun:
    """Starting it only to stop both in the next cycle, again and again, helps nobody."""

    @pytest.mark.parametrize("pump, reason", [
        ({"end_before": "11:00:00"}, "Outside operating window"),
        ({"start_after": "14:00:00"}, "Outside operating window"),
        ({"max_daily_runtime": 60}, "Max daily runtime"),
        ({"max_daily_runtime": 60, "helper_only": True}, "Max daily runtime"),
    ])
    @pytest.mark.parametrize("pv", [0, 6000])
    def test_the_load_waits(self, monkeypatch, pump, reason, pv):
        house = _Loads(
            monkeypatch, _load("pump", 1000, 5, **pump), _load("heater", 2800, 7, requires_appliance="pump", **GRID))
        house.run(1, pv=pv, load=500)
        house.coord.appliance_states["pump"].runtime_today = timedelta(hours=2)
        house.run(40, pv=pv, load=500)
        assert house.switches("heater") == house.switches("pump") == 0
        assert "dependency 'pump' may not run" in house.reason("heater") and reason in house.reason("heater")

    def test_it_starts_when_the_window_opens(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 1000, 5, start_after="12:10:00"),
            _load("heater", 2800, 7, requires_appliance="pump", **GRID))
        house.run(60)
        assert house.is_on("heater") and house.is_on("pump")
        assert house.switches("heater") == house.switches("pump") == 1

    def test_a_helper_still_starts_for_it(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 100, 5, helper_only=True, end_before="11:00:00"),
            _load("heater", 1500, 7, requires_appliance="pump", **GRID))
        house.run(10)
        assert house.is_on("heater") and house.is_on("pump")

    def test_rules_a_helper_does_not_follow_do_not_hold_its_load(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 100, 5, helper_only=True, ev_connected_entity="binary_sensor.plug"),
            _load("heater", 1500, 7, requires_appliance="pump", **GRID), states={"binary_sensor.plug": "off"})
        house.run(10)
        assert house.is_on("heater") and house.is_on("pump")

    @pytest.mark.parametrize("on", [(), ("low",)])
    def test_it_waits_also_for_what_its_dependency_needs(self, monkeypatch, on):
        """Else it takes the sun from another load, or stops it, and then does not start."""
        house = _Loads(
            monkeypatch, _load("a", 1500, 1, requires_appliance="b"), _load("b", 100, 2, requires_appliance="c"),
            _load("c", 100, 3, end_before="11:00:00"), _load("low", 1500, 9), on=on, price=0.3)
        house.run(60, pv=2300)
        assert house.is_on("low") and house.switches("low") == (0 if on else 1)
        assert house.switches("a") == house.switches("b") == house.switches("c") == 0

    def test_loads_that_need_each_other_do_not_hang_it(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("a", 500, 1, requires_appliance="b", **GRID), _load("b", 500, 2, requires_appliance="a", **GRID))
        house.run(5)

    def test_an_override_of_the_pump_lifts_its_window(self, monkeypatch):
        house = _Loads(
            monkeypatch, _load("pump", 1000, 5, end_before="11:00:00"),
            _load("heater", 1500, 7, requires_appliance="pump", **GRID))
        house.coord.appliance_overrides = {"pump": True}
        house.run(10)
        assert house.is_on("heater") and house.is_on("pump")


def test_a_car_is_not_stopped_for_a_load_its_present_current_makes_no_room_for(monkeypatch):
    """3000 W of sun, 800 W house: a 2500 W heater does not fit, whatever the car's maximum is."""
    house = _Loads(
        monkeypatch, _load("heater", 2500, 2),
        {**_load("car", 3680, 5), "dynamic_current": True, "current_entity": "number.car", "min_current": 6,
         "max_current": 16, "current_step": 1}, price=0.3)
    house.run(240, pv=3000, load=800)
    assert (house.switches("car"), house.switches("heater")) == (1, 0)
