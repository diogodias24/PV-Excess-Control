"""Tests for the trip planner glue: calendar, route service, forecast, km cache, fail-safes and privacy.

A real Home Assistant test instance with fake calendar, Waze and weather services. Synthetic data only: places are
"Place A" style texts or made-up coordinates, distances are plain km.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pv_excess_control.const import (
    CONF_BATTERY_CAPACITY,
    CONF_BATTERY_STRATEGY,
    CONF_FORECAST_PROVIDER,
    CONF_FORECAST_SENSOR,
    CONF_TRIP_CALENDAR,
    CONF_TRIP_WAZE_ENTRY,
    DOMAIN,
)
from custom_components.pv_excess_control.trip_coordinator import (
    MSG_NO_BATTERY,
    MSG_NO_CALENDAR,
    MSG_NO_ORIGIN,
    MSG_NO_ROUTES,
    MSG_NOT_CONFIGURED,
    MSG_NOT_NIGHT,
    TripCoordinator,
)

CALENDAR = "calendar.test_trips"
FORECAST = "sensor.test_forecast"
NOW = datetime(2026, 1, 5, 20, 55, tzinfo=timezone.utc)  # a Monday, 20:55
TITLE = "Secret Title Alpha"
LOCATION = "Place A Street 1 10.0000, 10.3000"
DESCRIPTION = "Secret Notes Beta"


class Fakes:
    """Fake calendar, route and weather services that record what they were asked."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.events: list[dict[str, Any]] = [self.event(9, 10)]
        self.calendar_fails = False
        self.waze_fails = False
        self.waze_km = 40.0
        self.waze_km_for = None  # optional callable(call data) -> km
        self.waze_fail_first = 0  # the first N route calls fail
        self.waze_calls: list[dict[str, Any]] = []
        self.calendar_calls: list[dict[str, Any]] = []
        self.conditions = [{"datetime": "2026-01-08T00:00:00+00:00", "condition": "rainy"}]

    @staticmethod
    def event(start_h: int, end_h: int, location: str = LOCATION, day: int = 6) -> dict[str, Any]:
        return {
            "start": f"2026-01-{day:02d}T{start_h:02d}:00:00+00:00",
            "end": f"2026-01-{day:02d}T{end_h:02d}:00:00+00:00",
            "summary": TITLE, "location": location, "description": DESCRIPTION,
        }

    def register(self, waze: bool = True) -> None:
        async def get_events(call: ServiceCall) -> dict:
            self.calendar_calls.append(dict(call.data))
            if self.calendar_fails:
                raise RuntimeError("calendar down")
            return {CALENDAR: {"events": self.events}}

        async def travel(call: ServiceCall) -> dict:
            self.waze_calls.append(dict(call.data))
            if self.waze_fails or len(self.waze_calls) <= self.waze_fail_first:
                raise RuntimeError("no route")
            km = self.waze_km_for(dict(call.data)) if self.waze_km_for else self.waze_km
            return {"routes": [{"distance": km, "duration": 45.0}]}

        async def forecasts(call: ServiceCall) -> dict:
            return {"weather.forecast_home": {"forecast": self.conditions}}

        self.hass.services.async_register("calendar", "get_events", get_events, supports_response=SupportsResponse.ONLY)
        self.hass.services.async_register(
            "weather", "get_forecasts", forecasts, supports_response=SupportsResponse.ONLY)
        if waze:
            self.hass.services.async_register(
                "waze_travel_time", "get_travel_times", travel, supports_response=SupportsResponse.ONLY
            )


@pytest.fixture(autouse=True)
async def _no_waze_unload(hass: HomeAssistant):
    """The Waze entry is only a marker: keep teardown from importing the real integration to unload it."""
    yield
    for waze in hass.config_entries.async_entries("waze_travel_time"):
        waze.mock_state(hass, ConfigEntryState.NOT_LOADED)


def _set_states(hass: HomeAssistant, **over: Any) -> None:
    states: dict[str, Any] = {
        "input_select.tesla_charge_mode_helper": "Charge at Night",
        "input_number.solar_advice_car_battery_kwh": "75",
        "input_number.tesla_solar_limit_pct": "80",
        "input_text.solar_advice_baseline_kw": ",".join(["0.5"] * 24),
        "input_select.tesla_pool_policy": "Car Priority",
        "input_text.trip_planner_routine_km": "0;0;0;0;0;0;0",
        "input_number.trip_planner_surplus": "15",
        "input_number.trip_planner_min_target": "30",
        "input_number.trip_planner_charge_kw": "4.2",
        "input_number.trip_planner_night_gain": "40",
        "input_number.trip_planner_horizon_min_days": "2",
        "input_number.trip_planner_night_cap_pct": "80.0",
        "binary_sensor.k10_storm_active": "off",
        "sensor.weather_warning_level": "none",
        "input_select.k10_top_up_concurrent": "off",
        "sensor.tesla_ble_charge_level": "40",
        "sensor.solar_forecast_today": "25",
        "sensor.solar_forecast_tomorrow": "25",
        "weather.forecast_home": "sunny",
    }
    states.update(over)
    for entity_id, value in states.items():
        if value is None:
            hass.states.async_remove(entity_id)
        else:
            hass.states.async_set(entity_id, str(value))
    if "zone.home" not in over:
        hass.states.async_set("zone.home", "0", {"latitude": 10.0, "longitude": 10.0, "radius": 100})
    watts = {f"2026-01-{day:02d}T{hour:02d}:00:00+00:00": 6000 for day in range(6, 12) for hour in range(10, 16)}
    hass.states.async_set(FORECAST, "5", {"watts": watts})


async def _make(hass: HomeAssistant, waze: bool = True, **entry_over: Any) -> tuple[TripCoordinator, Fakes]:
    await hass.config.async_set_time_zone("UTC")
    fakes = Fakes(hass)
    fakes.register(waze)
    waze_entry = MockConfigEntry(domain="waze_travel_time", data={"region": "eu"})
    waze_entry.add_to_hass(hass)
    waze_entry.mock_state(hass, ConfigEntryState.LOADED)
    data = {
        CONF_TRIP_CALENDAR: CALENDAR, CONF_TRIP_WAZE_ENTRY: waze_entry.entry_id, CONF_BATTERY_CAPACITY: 20.0,
        CONF_BATTERY_STRATEGY: "balanced", CONF_FORECAST_PROVIDER: "forecast_solar", CONF_FORECAST_SENSOR: FORECAST,
    }
    data.update(entry_over)
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    _set_states(hass)
    return TripCoordinator(hass, entry), fakes


class TestPlanning:
    async def test_one_trip_gives_a_plan(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        snap = await coord._async_compute(NOW)
        assert snap.has_plan
        assert snap.km == pytest.approx(80.0)
        assert snap.kwh == pytest.approx(80 * 0.17, abs=0.01)
        assert snap.target is not None and 30 <= snap.target <= 90
        assert snap.target % 5 == 0
        assert snap.status.startswith("Trips Tue: 1 stop(s), 80 km")
        assert len(snap.days) >= 2
        assert snap.days[0]["date"] == "2026-01-06"
        assert snap.days[0]["trips_km"] == 80.0
        assert snap.plan_date.isoformat() == "2026-01-05"

    async def test_calendar_asked_for_the_horizon_start(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        await coord._async_compute(NOW)
        call = fakes.calendar_calls[0]
        assert call["entity_id"] == CALENDAR
        assert call["start_date_time"].date().isoformat() == "2026-01-06"
        assert (call["end_date_time"] - call["start_date_time"]).days == 7

    async def test_only_coordinates_go_to_the_route_service(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        await coord._async_compute(NOW)
        assert len(fakes.waze_calls) == 1  # the leg is symmetric: home->A and A->home share one answer
        for call in fakes.waze_calls:
            for value in (call["origin"], call["destination"]):
                assert TITLE not in value and "Place" not in value
                float(value.split(",")[0]), float(value.split(",")[1])
            assert call["region"] == "eu" and call["units"] == "metric"

    async def test_morning_run_plans_today(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10, day=5)]
        snap = await coord._async_compute(datetime(2026, 1, 5, 7, 0, tzinfo=timezone.utc))
        assert snap.plan_date.isoformat() == "2026-01-04"
        assert snap.days[0]["date"] == "2026-01-05"

    async def test_two_stops_chain_and_count(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10), Fakes.event(12, 13, "Place B 10.0000, 10.5000")]
        snap = await coord._async_compute(NOW)
        assert snap.status.startswith("Trips Tue: 2 stop(s)")
        assert snap.km == pytest.approx(120.0)  # home->A 40, A->B 40, B->home 40

    async def test_routine_km_added_to_a_day(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = []
        _set_states(hass, **{"input_text.trip_planner_routine_km": "0;12;0;0;0;0;0"})
        snap = await coord._async_compute(NOW)
        assert snap.km == pytest.approx(12.0)

    async def test_calendar_trips_in_tomorrows_row_only(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10, day=8)]
        snap = await coord._async_compute(NOW)
        by_date = {row["date"]: row for row in snap.days}
        assert by_date["2026-01-06"]["trips_km"] == 0.0
        assert by_date["2026-01-08"]["trips_km"] == 80.0

    async def test_solar_credit_lowers_the_target(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        sunny = await coord._async_compute(NOW)
        _set_states(hass, **{"binary_sensor.k10_storm_active": "on"})
        stormy = await coord._async_compute(NOW)
        assert sunny.result.credit_kwh > 0
        assert stormy.result.credit_kwh == 0
        assert sunny.target < stormy.target


class TestKmCache:
    async def test_second_run_does_not_call_the_route_service(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        await coord._async_compute(NOW)
        calls = len(fakes.waze_calls)
        again = await coord._async_compute(NOW)
        assert len(fakes.waze_calls) == calls
        assert again.km == pytest.approx(80.0)

    async def test_cache_survives_a_new_coordinator(self, hass: HomeAssistant, hass_storage):
        coord, fakes = await _make(hass)
        await coord._async_compute(NOW)
        calls = len(fakes.waze_calls)
        other = TripCoordinator(hass, coord.config_entry)
        again = await other._async_compute(NOW)
        assert len(fakes.waze_calls) == calls
        assert again.km == pytest.approx(80.0)

    async def test_store_holds_hashes_and_numbers_only(self, hass: HomeAssistant, hass_storage):
        coord, _ = await _make(hass)
        await coord._async_compute(NOW)
        stored = json.dumps(hass_storage)
        for secret in (TITLE, DESCRIPTION, "Place", "10.3000", "10.0000"):
            assert secret not in stored
        legs = hass_storage[f"{DOMAIN}.trip_km_cache.{coord.config_entry.entry_id}"]["data"]["legs"]
        assert len(legs) == 1
        assert all(len(key) == 8 and len(value) == 2 for key, value in legs.items())

    async def test_cache_is_bounded(self, hass: HomeAssistant, hass_storage):
        coord, _ = await _make(hass)
        coord._legs = {f"{i:08x}": [1.0, 1.0] for i in range(450)}
        await coord._async_save_legs()
        assert len(coord._legs) == 400

    async def test_corrupt_cache_entries_are_dropped(self, hass: HomeAssistant, hass_storage):
        coord, fakes = await _make(hass)
        hass_storage[f"{DOMAIN}.trip_km_cache.{coord.config_entry.entry_id}"] = {
            "version": 1, "key": f"{DOMAIN}.trip_km_cache.{coord.config_entry.entry_id}",
            "data": {"legs": {"aaaaaaaa": "x", "bbbbbbbb": [1], "cccccccc": ["a", "b"], "dddddddd": [3.0, 4.0]}},
        }
        assert await coord._async_load_legs() == {"dddddddd": [3.0, 4.0]}

    @pytest.mark.parametrize("data", [{"legs": [1, 2]}, {"legs": None}, {}, [1]])
    async def test_a_cache_of_the_wrong_shape_starts_empty(self, hass: HomeAssistant, hass_storage, data):
        coord, _ = await _make(hass)
        key = f"{DOMAIN}.trip_km_cache.{coord.config_entry.entry_id}"
        hass_storage[key] = {"version": 1, "key": key, "data": data}
        assert await coord._async_load_legs() == {}


class TestFailSafes:
    async def test_calendar_failure_means_no_plan(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.calendar_fails = True
        snap = await coord._async_compute(NOW)
        assert not snap.has_plan and snap.target is None
        assert snap.status == MSG_NO_CALENDAR
        assert snap.days == ()

    async def test_calendar_not_configured(self, hass: HomeAssistant):
        coord, _ = await _make(hass, **{CONF_TRIP_CALENDAR: None})
        snap = await coord._async_compute(NOW)
        assert snap.status == MSG_NOT_CONFIGURED and snap.target is None and snap.days == ()

    async def test_mode_not_night_gives_no_target(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_select.tesla_charge_mode_helper": "Solar Only"})
        snap = await coord._async_compute(NOW)
        assert snap.status == MSG_NOT_NIGHT and snap.target is None

    @pytest.mark.parametrize("mode", ["unavailable", "unknown"])
    async def test_mode_unavailable_gives_no_target(self, hass: HomeAssistant, mode):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_select.tesla_charge_mode_helper": mode})
        snap = await coord._async_compute(NOW)
        assert snap.target is None and not snap.has_plan

    @pytest.mark.parametrize("value", ["0", "unknown", "-5", "abc"])
    async def test_bad_battery_size_gives_no_target(self, hass: HomeAssistant, value):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_number.solar_advice_car_battery_kwh": value})
        snap = await coord._async_compute(NOW)
        assert snap.status == MSG_NO_BATTERY and snap.target is None

    async def test_home_origin_missing(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_set("zone.home", "0", {})
        snap = await coord._async_compute(NOW)
        assert snap.status == MSG_NO_ORIGIN and snap.target is None

    async def test_route_service_missing_estimates_never_too_low(self, hass: HomeAssistant):
        coord, fakes = await _make(hass, waze=False)
        snap = await coord._async_compute(NOW)
        assert snap.has_plan
        assert MSG_NO_ROUTES in snap.warnings
        straight = 2 * 33.4  # 0.3 degrees of longitude at the synthetic latitude, both ways
        assert snap.km > straight
        assert snap.km == pytest.approx(2 * 33.4 * 1.4, rel=0.05)

    async def test_route_service_error_estimates_and_is_not_cached(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.waze_fails = True
        snap = await coord._async_compute(NOW)
        assert snap.has_plan and any("estimated" in w for w in snap.warnings)
        fakes.waze_fails = False
        again = await coord._async_compute(NOW)
        assert again.km == pytest.approx(80.0)

    async def test_waze_entry_not_loaded_counts_as_unavailable(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        waze = hass.config_entries.async_get_entry(coord.config_entry.data[CONF_TRIP_WAZE_ENTRY])
        waze.mock_state(hass, ConfigEntryState.SETUP_RETRY)
        snap = await coord._async_compute(NOW)
        assert MSG_NO_ROUTES in snap.warnings

    @pytest.mark.parametrize("entity, text", [
        ("input_text.solar_advice_baseline_kw", "Baseline"),
        ("input_select.tesla_pool_policy", "Pool"),
        ("input_number.tesla_solar_limit_pct", "Solar limit"),
        ("binary_sensor.k10_storm_active", "Storm"),
        ("sensor.weather_warning_level", "Weather warning"),
    ])
    async def test_missing_credit_input_gives_no_credit_and_a_warning(self, hass: HomeAssistant, entity, text):
        coord, _ = await _make(hass)
        base = await coord._async_compute(NOW)
        _set_states(hass, **{entity: None})
        snap = await coord._async_compute(NOW)
        assert snap.has_plan
        assert snap.result.credit_kwh == 0
        assert snap.target >= base.target
        assert snap.target >= snap.result.floor
        assert any(text in w for w in snap.warnings)

    async def test_no_forecast_sensor_gives_no_credit(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_remove(FORECAST)
        snap = await coord._async_compute(NOW)
        assert snap.has_plan and snap.result.credit_kwh == 0
        assert any("No hourly solar forecast" in w for w in snap.warnings)

    async def test_orange_warning_tomorrow_gives_no_credit(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        warning = {"level": "orange", "type": "wind", "onset": "2026-01-06T02:00:00+00:00",
                   "expires": "2026-01-06T22:00:00+00:00"}
        hass.states.async_set("sensor.weather_warning_level", "orange", {"warnings": [warning]})
        snap = await coord._async_compute(NOW)
        assert snap.result.credit_kwh == 0
        assert any("Weather warning (orange)" in w for w in snap.warnings)

    async def test_unavailable_tuning_helpers_use_defaults_with_a_warning(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_number.trip_planner_surplus": "unavailable",
                             "input_number.trip_planner_min_target": None})
        snap = await coord._async_compute(NOW)
        assert snap.has_plan and snap.target >= 30
        assert sum("default" in w for w in snap.warnings) == 2

    async def test_unknown_battery_level_assumed_empty(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"sensor.tesla_ble_charge_level": None})
        snap = await coord._async_compute(NOW)
        assert snap.has_plan and "Battery level unknown: assumed empty." in snap.warnings

    async def test_target_never_below_the_floor(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        for events in ([], [Fakes.event(9, 10)], [Fakes.event(9, 10), Fakes.event(11, 12, "Place B 10.0000, 10.9000")]):
            fakes.events = events
            snap = await coord._async_compute(NOW)
            assert snap.target >= snap.result.floor >= 30


class TestWarnings:
    async def test_unlocated_events_are_named_by_time_only(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10), Fakes.event(14, 15, "Place Nowhere Street 9")]
        snap = await coord._async_compute(NOW)
        assert "Not located: Tue 06 Jan 14:00" in snap.warnings
        assert not any("Nowhere" in w for w in snap.warnings)

    async def test_more_than_five_unlocated_are_counted(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(h, h + 1, "Place Nowhere") for h in range(6, 13)]
        snap = await coord._async_compute(NOW)
        assert sum(w.startswith("Not located: ") for w in snap.warnings) == 6
        assert "Not located: 2 more" in snap.warnings

    async def test_all_day_events_ignored_and_counted(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [{"start": "2026-01-06", "end": "2026-01-07", "summary": TITLE, "location": LOCATION}]
        snap = await coord._async_compute(NOW)
        assert "1 all-day event(s) ignored." in snap.warnings
        assert snap.km == 0

    async def test_invalid_routine_table_warns(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_text.trip_planner_routine_km": "garbage"})
        snap = await coord._async_compute(NOW)
        assert "Routine km not available: none added." in snap.warnings

    async def test_weather_forecast_unavailable_warns(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_remove("weather.forecast_home")
        snap = await coord._async_compute(NOW)
        assert "Weather forecast unavailable: no conditions." in snap.warnings

    async def test_approximate_place_counted(self, hass: HomeAssistant):
        from custom_components.pv_excess_control.trip_places import address_hash

        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10, "Place M Street 3")]
        key = address_hash("place m street 3")
        _set_states(hass, **{"input_text.trip_planner_geo_1": f"{key}=10.0000,10.3000a"})
        snap = await coord._async_compute(NOW)
        assert "1 approximate place(s) used (town only)." in snap.warnings


class TestPrivacy:
    async def test_no_title_place_or_note_anywhere(self, hass: HomeAssistant, caplog, hass_storage):
        caplog.set_level(logging.DEBUG)
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10), Fakes.event(14, 15, "Place Nowhere Street 9")]
        snap = await coord._async_compute(NOW)
        fakes.calendar_fails = True
        await coord._async_compute(NOW)
        everything = json.dumps(
            [snap.status, list(snap.warnings), list(snap.summary), list(snap.days), snap.inputs], default=str
        ) + caplog.text + json.dumps(hass_storage, default=str)
        for secret in (TITLE, DESCRIPTION, "Place A", "Nowhere", "Street", "10.3000"):
            assert secret not in everything


class TestWhenItRuns:
    async def test_refresh_service_handler_refreshes_every_coordinator(self, hass: HomeAssistant):
        from custom_components.pv_excess_control import _async_trip_plan_refresh

        coord, _ = await _make(hass)
        hass.data[DOMAIN] = {"entry_trip": coord, "entry": object()}
        await _async_trip_plan_refresh(hass, ServiceCall(hass, DOMAIN, "trip_plan_refresh", {}))
        assert coord.data.computed_at is not None
        assert coord.data.plan_date is not None

    async def test_empty_before_first_computation(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        assert coord.data.computed_at is None and coord.data.target is None and coord.data.days == ()
