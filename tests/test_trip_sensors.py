"""Tests for the three trip planner sensors: entity ids, states, attributes, unavailable-not-0 and recorder size."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import slugify

from custom_components.pv_excess_control.sensor import (
    TripNightTargetSensor,
    TripPlannedGridKwhSensor,
    TripPlannedSolarKwhSensor,
)
from tests.test_trip_coordinator import NOW, Fakes, _make, _set_states, _no_waze_unload  # noqa: F401

RECORDER_ATTRIBUTE_LIMIT = 16384
DAYS_FIELDS = [
    "date", "weekday", "grid_kwh", "grid_start", "grid_end", "grid_to_pct", "solar_kwh", "solar_start", "solar_end",
    "solar_to_pct", "trips_km", "trips_kwh", "soc_morning", "soc_evening", "forecast_kwh", "home_hours", "note",
]


class TestEntityIds:
    @pytest.mark.parametrize("cls, entity_id", [
        (TripNightTargetSensor, "sensor.pv_excess_control_trip_night_target"),
        (TripPlannedGridKwhSensor, "sensor.pv_excess_control_trip_planned_grid_kwh_tonight"),
        (TripPlannedSolarKwhSensor, "sensor.pv_excess_control_trip_planned_solar_kwh_tomorrow"),
    ])
    async def test_entity_id_is_the_agreed_one(self, hass: HomeAssistant, cls, entity_id):
        coord, _ = await _make(hass)
        sensor = cls(coord)
        assert f"sensor.{slugify('PV Excess Control ' + sensor._attr_name)}" == entity_id
        assert sensor.unique_id.startswith(coord.config_entry.entry_id)

    async def test_unique_ids_differ(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        ids = {c(coord).unique_id for c in (TripNightTargetSensor, TripPlannedGridKwhSensor, TripPlannedSolarKwhSensor)}
        assert len(ids) == 3


class TestWithAPlan:
    async def _sensors(self, hass):
        coord, fakes = await _make(hass)
        coord.data = await coord._async_compute(NOW)
        return coord, TripNightTargetSensor(coord), TripPlannedGridKwhSensor(coord), TripPlannedSolarKwhSensor(coord)

    async def test_state_is_the_target(self, hass: HomeAssistant):
        coord, target, _, _ = await self._sensors(hass)
        assert target.native_value == coord.data.target
        assert target.native_unit_of_measurement == "%"

    async def test_attributes(self, hass: HomeAssistant):
        coord, target, _, _ = await self._sensors(hass)
        attrs = target.extra_state_attributes
        assert attrs["km"] == 80.0
        assert attrs["kwh"] == pytest.approx(13.6)
        assert attrs["solar_credit_kwh"] > 0 and attrs["solar_credit_pct"] > 0
        assert attrs["floor_pct"] >= 30
        assert attrs["status"].startswith("Trips Tue: 1 stop(s), 80 km")
        assert attrs["computed_at"] == NOW.isoformat()
        assert attrs["plan_date"] == "2026-01-05"
        assert attrs["wh_source"] in ("override", "learned", "default")
        assert isinstance(attrs["warnings"], list)
        assert attrs["per_day"][0] == "Tue 80 km 13.6 kWh"

    async def test_days_rows_have_the_agreed_fields(self, hass: HomeAssistant):
        _, target, _, _ = await self._sensors(hass)
        days = target.extra_state_attributes["days"]
        assert 2 <= len(days) <= 7
        assert all(list(row) == DAYS_FIELDS for row in days)

    async def test_planned_sensors_follow_the_first_day(self, hass: HomeAssistant):
        coord, _, grid, solar = await self._sensors(hass)
        first = coord.data.result.per_day[0]
        assert grid.native_value == round(first.grid_kwh, 2)
        assert solar.native_value == round(first.solar_kwh, 2)
        assert grid.available and solar.available
        for sensor in (grid, solar):
            assert sensor.native_unit_of_measurement == "kWh"
            assert sensor.state_class == "measurement"
            assert sensor.device_class is None

    async def test_planned_zero_is_a_real_zero(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        _set_states(hass, **{"binary_sensor.k10_storm_active": "on", "sensor.tesla_ble_charge_level": "90"})
        coord.data = await coord._async_compute(NOW)
        solar = TripPlannedSolarKwhSensor(coord)
        assert solar.native_value == 0.0 and solar.available


class TestWithoutAPlan:
    async def _cases(self, hass):
        coord, fakes = await _make(hass)
        out = {}
        fakes.calendar_fails = True
        coord.data = await coord._async_compute(NOW)
        out["calendar"] = coord.data
        fakes.calendar_fails = False
        _set_states(hass, **{"input_select.tesla_charge_mode_helper": "Solar Only"})
        coord.data = await coord._async_compute(NOW)
        out["mode"] = coord.data
        return coord, out

    async def test_state_is_unknown_and_days_empty(self, hass: HomeAssistant):
        coord, cases = await self._cases(hass)
        for snapshot in cases.values():
            coord.data = snapshot
            sensor = TripNightTargetSensor(coord)
            assert sensor.native_value is None
            attrs = sensor.extra_state_attributes
            assert attrs["days"] == [] and attrs["per_day"] == []
            assert attrs["km"] is None and attrs["solar_credit_kwh"] is None
            assert attrs["status"] and attrs["computed_at"] == NOW.isoformat()

    async def test_planned_sensors_are_unavailable_not_zero(self, hass: HomeAssistant):
        coord, cases = await self._cases(hass)
        for snapshot in cases.values():
            coord.data = snapshot
            for sensor in (TripPlannedGridKwhSensor(coord), TripPlannedSolarKwhSensor(coord)):
                assert sensor.available is False
                assert sensor.native_value is None

    async def test_before_the_first_computation(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        target = TripNightTargetSensor(coord)
        attrs = target.extra_state_attributes
        assert target.native_value is None and attrs["days"] == [] and attrs["computed_at"] is None
        assert TripPlannedGridKwhSensor(coord).available is False


class TestEstimateAttributes:
    async def test_estimate_and_car_limit_are_exposed_rounded(self, hass: HomeAssistant):
        from dataclasses import replace

        coord, _ = await _make(hass)
        snap = _snapshot([_summary()])
        coord.data = replace(snap, result=replace(snap.result, estimate_pct=87.94, car_limit_pct=80.0))
        attrs = TripNightTargetSensor(coord).extra_state_attributes
        assert (attrs["estimate_0800_pct"], attrs["car_limit_pct"]) == (87.9, 80.0)

    async def test_unknown_estimate_and_limit_are_none(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary()])
        attrs = TripNightTargetSensor(coord).extra_state_attributes
        assert (attrs["estimate_0800_pct"], attrs["car_limit_pct"]) == (None, None)

    async def test_no_plan_means_no_estimate_or_limit(self, hass: HomeAssistant):
        from dataclasses import replace

        coord, _ = await _make(hass)
        snap = _snapshot([_summary()], status="error")
        coord.data = replace(snap, result=replace(snap.result, estimate_pct=50.0, car_limit_pct=80.0))
        attrs = TripNightTargetSensor(coord).extra_state_attributes
        assert (attrs["estimate_0800_pct"], attrs["car_limit_pct"]) == (None, None)

    def test_estimate_attributes_are_recorded(self):
        assert not {"estimate_0800_pct", "car_limit_pct"} & TripNightTargetSensor._unrecorded_attributes


class TestRecorderSize:
    async def test_attribute_payload_is_far_below_the_recorder_limit(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10, day=d) for d in range(6, 12)]
        _set_states(hass, **{"input_number.trip_planner_horizon_min_days": "7"})
        coord.data = await coord._async_compute(NOW)
        attrs = TripNightTargetSensor(coord).extra_state_attributes
        assert len(attrs["days"]) >= 5
        size = len(json.dumps(attrs, default=str))
        assert size < RECORDER_ATTRIBUTE_LIMIT / 2

    async def test_worst_case_rows_still_fit(self):
        row = {
            "date": "2026-01-06", "weekday": "Tue", "grid_kwh": 123.45, "grid_start": "2026-01-05T22:00",
            "grid_end": "2026-01-06T08:00", "grid_to_pct": 100.0, "solar_kwh": 123.45,
            "solar_start": "2026-01-06T10:00",
            "solar_end": "2026-01-06T16:00", "solar_to_pct": 100.0, "trips_km": 1234.5, "trips_kwh": 123.45,
            "soc_morning": 100.0, "soc_evening": -100.0, "forecast_kwh": 123.45, "home_hours": 24.0,
            "note": "trips_exceed_battery",
        }
        attrs = {"days": [row] * 7, "per_day": ["Tue 1234 km 123.4 kWh"] * 7, "warnings": ["x" * 80] * 12}
        assert len(json.dumps(attrs)) < RECORDER_ATTRIBUTE_LIMIT / 2


class TestRecorderExclusion:
    def test_bulky_attributes_are_not_recorded(self):
        assert {"days", "per_day", "warnings"} <= TripNightTargetSensor._unrecorded_attributes
        assert "computed_at" not in TripNightTargetSensor._unrecorded_attributes


class TestHorizonHelper:
    PAYLOAD = Path(__file__).parent.parent / "trip-planner-helpers.json"

    def test_entity_id_default_and_range_match_the_component(self):
        from custom_components.pv_excess_control.trip_coordinator import DEFAULTS, E_HORIZON

        payload = json.loads(self.PAYLOAD.read_text())
        spec = payload["create"][0]
        assert spec["type"] == "input_number/create"
        assert f"input_number.{slugify(spec['name'])}" == E_HORIZON
        assert payload["set_after_create"][0]["entity_id"] == E_HORIZON
        assert payload["set_after_create"][0]["value"] == DEFAULTS[E_HORIZON]
        assert (spec["min"], spec["max"]) == (1, 7)
        assert "initial" not in spec

    async def test_home_assistant_accepts_the_definition(self, hass: HomeAssistant):
        from homeassistant.setup import async_setup_component

        spec = json.loads(self.PAYLOAD.read_text())["create"][0]
        config = {"input_number": {"trip_planner_horizon_min_days": {
            k: spec[k] for k in ("name", "min", "max", "step", "mode", "icon")}}}
        assert await async_setup_component(hass, "input_number", config)
        await hass.async_block_till_done()
        await hass.services.async_call("input_number", "set_value", {
            "entity_id": "input_number.trip_planner_horizon_min_days", "value": 2}, blocking=True)
        assert hass.states.get("input_number.trip_planner_horizon_min_days").state == "2.0"


def _snapshot(per_day, *, status="ok", target=60.0, **kw):
    from custom_components.pv_excess_control.trip_coordinator import TripSnapshot
    from custom_components.pv_excess_control.trip_planner import PlanResult

    result = PlanResult(target=target, floor=kw.pop("floor", 40.0), credit=kw.pop("credit", 12.345),
                        credit_kwh=kw.pop("credit_kwh", 3.14159), per_day=tuple(per_day), status=status)
    return TripSnapshot(result=result, **kw)


def _summary(grid=1.0, solar=2.0):
    from custom_components.pv_excess_control.trip_planner import DaySummary

    return DaySummary(
        date="2026-01-06", weekday="Tue", grid_kwh=grid, grid_start=None, grid_end=None, grid_to_pct=50.0,
        solar_kwh=solar, solar_start=None, solar_end=None, solar_to_pct=60.0, trips_km=1.0, trips_kwh=1.0,
        soc_morning=30.0, soc_evening=20.0, forecast_kwh=None, home_hours=10.0, note="")


class TestIdsAndRounding:
    async def test_unique_ids_are_entry_id_plus_the_agreed_suffix(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        entry_id = coord.config_entry.entry_id
        assert TripNightTargetSensor(coord).unique_id == f"{entry_id}_trip_night_target"
        assert TripPlannedGridKwhSensor(coord).unique_id == f"{entry_id}_trip_planned_grid_kwh_tonight"
        assert TripPlannedSolarKwhSensor(coord).unique_id == f"{entry_id}_trip_planned_solar_kwh_tomorrow"

    async def test_names_are_the_agreed_ones(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        assert TripNightTargetSensor(coord).name == "Trip night target"
        assert TripPlannedGridKwhSensor(coord).name == "Trip planned grid kWh tonight"
        assert TripPlannedSolarKwhSensor(coord).name == "Trip planned solar kWh tomorrow"

    async def test_device_belongs_to_the_integration_entry(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        info = TripNightTargetSensor(coord).device_info
        assert info["identifiers"] == {("pv_excess_control", coord.config_entry.entry_id)}
        assert info["name"] == "PV Excess Control"

    async def test_attributes_are_rounded_as_documented(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary()], km=12.3456, kwh=2.34567, inputs={"wh_source": "learned"})
        attrs = TripNightTargetSensor(coord).extra_state_attributes
        assert (attrs["km"], attrs["kwh"], attrs["solar_credit_kwh"], attrs["solar_credit_pct"]) == (
            12.3, 2.35, 3.14, 12.3)
        assert attrs["floor_pct"] == 40.0 and attrs["wh_source"] == "learned"

    async def test_a_missing_km_is_zero_in_the_attributes_of_a_plan(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary()])
        attrs = TripNightTargetSensor(coord).extra_state_attributes
        assert attrs["km"] == 0.0 and attrs["kwh"] == 0.0

    async def test_attributes_stay_empty_for_a_result_that_is_not_ok(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary()], status="error", km=5.0, kwh=1.0)
        sensor = TripNightTargetSensor(coord)
        attrs = sensor.extra_state_attributes
        assert sensor.native_value is None
        assert all(attrs[k] is None for k in ("km", "kwh", "solar_credit_kwh", "solar_credit_pct", "floor_pct"))

    async def test_a_target_of_none_is_no_value(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary()], target=None)
        assert TripNightTargetSensor(coord).native_value is None

    async def test_kwh_values_are_rounded_to_two_decimals(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary(grid=1.23456, solar=7.65432)])
        assert TripPlannedGridKwhSensor(coord).native_value == 1.23
        assert TripPlannedSolarKwhSensor(coord).native_value == 7.65

    async def test_each_kwh_sensor_reads_its_own_field(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary(grid=1.0, solar=2.0), _summary(grid=8.0, solar=9.0)])
        assert TripPlannedGridKwhSensor(coord).native_value == 1.0
        assert TripPlannedSolarKwhSensor(coord).native_value == 2.0

    async def test_a_result_that_is_not_ok_has_no_kwh_value(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary(grid=1.0, solar=2.0)], status="error")
        for cls in (TripPlannedGridKwhSensor, TripPlannedSolarKwhSensor):
            assert cls(coord).native_value is None
        coord.data = _snapshot([_summary(grid=1.0, solar=2.0)], target=None)
        for cls in (TripPlannedGridKwhSensor, TripPlannedSolarKwhSensor):
            assert cls(coord).native_value is None

    async def test_an_empty_plan_has_no_kwh_value(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([])
        for cls in (TripPlannedGridKwhSensor, TripPlannedSolarKwhSensor):
            assert cls(coord).native_value is None

    async def test_availability_needs_the_coordinator_and_a_plan(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary()])
        sensor = TripPlannedGridKwhSensor(coord)
        assert sensor.available is True
        coord.last_update_success = False
        assert sensor.available is False
        coord.last_update_success = True
        coord.data = _snapshot([_summary()], status="error")
        assert sensor.available is False

    async def test_a_kwh_sensor_with_a_unit_and_state_class_gets_no_device_class_warning(
        self, hass: HomeAssistant, caplog
    ):
        from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

        coord, _ = await _make(hass)
        coord.data = _snapshot([_summary()])
        for cls in (TripPlannedGridKwhSensor, TripPlannedSolarKwhSensor):
            sensor = cls(coord)
            sensor.hass = hass
            sensor.entity_id = f"sensor.test_{cls.__name__.lower()}"
            sensor.async_write_ha_state()
            assert sensor.device_class is None and sensor.state_class is SensorStateClass.MEASUREMENT
            assert sensor.native_unit_of_measurement == "kWh"
            assert SensorDeviceClass.ENERGY != sensor.device_class
        assert not [r for r in caplog.records if r.levelname == "WARNING" and "state class" in r.getMessage()]
