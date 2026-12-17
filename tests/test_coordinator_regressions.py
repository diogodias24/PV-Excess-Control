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
from custom_components.pv_excess_control.models import BatteryDischargeAction, TariffInfo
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
