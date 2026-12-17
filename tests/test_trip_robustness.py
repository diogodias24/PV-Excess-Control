"""Trip planner against real-life calendars and flaky services: late inputs, long events, events at home, bad data.

Synthetic data only, see test_trip_coordinator.
"""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from homeassistant.core import CoreState, HomeAssistant, ServiceCall, SupportsResponse

from custom_components.pv_excess_control import trip_coordinator as trip_module
from custom_components.pv_excess_control.trip_coordinator import MAX_NEW_ROUTES, MSG_NOT_NIGHT
from custom_components.pv_excess_control.trip_places import (
    HOME,
    KIND_ONLINE,
    KIND_TRIP,
    KIND_UNLOCATED,
    Lane,
    Located,
    PlaceBook,
    RawEvent,
    lane_legs,
    parse_alias_table,
    resolve,
    with_home_stops,
)
from tests.test_trip_coordinator import (  # noqa: F401 - the autouse fixture must be visible here
    FORECAST,
    NOW,
    Fakes,
    _make,
    _no_waze_unload,
    _set_states,
)
from tests.test_trip_retry import _at, _start, _unload_like_ha  # noqa: F401

MODE = "input_select.tesla_charge_mode_helper"
FAR = "Place F 10.0000, 10.9000"


def _span(start: str, end: str, location: str = "Place A 10.0000, 10.3000") -> dict:
    return {"start": start, "end": end, "summary": "x", "location": location, "description": ""}


class TestKeepTheGoodPlan:
    async def test_a_calendar_failure_keeps_the_plan_and_retries_within_a_minute(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        await coord.async_first_plan()
        target, made = coord.data.target, coord.data.computed_at
        fakes.calendar_fails = True
        await coord.async_first_plan()
        assert coord.data.target == target and coord.data.computed_at == made and coord.data.inputs_pending
        assert "Inputs not available at 20:55: plan from 20:55 kept." in coord.data.warnings
        await _at(hass, freezer, 60)
        assert sum("kept" in w for w in coord.data.warnings) == 1  # replaced, not repeated
        fakes.calendar_fails = False
        await _at(hass, freezer, 180)
        assert coord.data.has_plan and not coord.data.inputs_pending and not coord._retrying
        assert not any("kept" in w for w in coord.data.warnings)

    async def test_a_plan_for_another_night_is_not_kept(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        await coord.async_first_plan()
        fakes.calendar_fails = True
        freezer.move_to(NOW + timedelta(days=1))
        await coord.async_refresh()
        assert coord.data.target is None


class TestChargeMode:
    async def test_leaving_the_night_modes_drops_the_target_and_coming_back_plans(self, hass: HomeAssistant, freezer):
        coord, _ = await _start(hass, freezer, calendar_state="off")
        await coord.async_first_plan()
        assert coord.data.has_plan
        hass.states.async_set(MODE, "unavailable")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert coord.data.has_plan
        hass.states.async_set(MODE, "Solar Only")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert coord.data.target is None and coord.data.status == MSG_NOT_NIGHT
        hass.states.async_set(MODE, "Charge at Night")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert coord.data.has_plan

    async def _modes(self, hass, *modes):
        for mode in modes:
            hass.states.async_set(MODE, mode)
            await hass.async_block_till_done(wait_background_tasks=True)

    async def test_charge_now_keeps_the_plan_for_the_night(self, hass: HomeAssistant, freezer):
        """A one-off: the battery plan at 22:00 still needs tonight's floor."""
        coord, _ = await _start(hass, freezer, calendar_state="off")
        await coord.async_first_plan()
        plan = coord.data
        await self._modes(hass, "Charge Now")
        await coord.async_first_plan()  # the 21:00 refresh
        assert coord.data is plan and plan.has_plan
        await self._modes(hass, "Charge at Night")
        assert coord.data.target == plan.target

    async def test_charge_now_from_or_to_a_solar_mode_has_no_plan(self, hass: HomeAssistant, freezer):
        coord, _ = await _start(hass, freezer, calendar_state="off")
        await coord.async_first_plan()
        await self._modes(hass, "Charge Now", "Solar Only")
        assert coord.data.target is None
        await self._modes(hass, "Charge Now")
        await coord.async_first_plan()
        assert coord.data.target is None

    async def test_charge_now_does_not_keep_last_nights_plan(self, hass: HomeAssistant, freezer):
        coord, _ = await _start(hass, freezer, calendar_state="off")
        await coord.async_first_plan()
        await self._modes(hass, "Charge Now")
        freezer.tick(timedelta(days=1))
        await coord.async_first_plan()
        assert coord.data.target is None and coord.data.status == MSG_NOT_NIGHT

    async def test_charge_now_selected_while_computing_keeps_the_result(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        gate = _gated_calendar(hass, fakes)
        hass.async_create_task(coord.async_first_plan())
        await _ticks()
        hass.states.async_set(MODE, "Charge Now")
        await _ticks()
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert coord.data.has_plan

    async def test_a_late_mode_is_waited_for(self, hass: HomeAssistant, freezer):
        coord, _ = await _start(hass, freezer, calendar_state="off")
        hass.states.async_set(MODE, "unavailable")
        await coord.async_first_plan()
        assert coord.data.inputs_pending and coord._retry_timer is not None


class TestLateInputs:
    @pytest.mark.parametrize("entity", [
        "binary_sensor.k10_storm_active", "sensor.weather_warning_level", "sensor.tesla_ble_charge_level", FORECAST])
    async def test_an_unavailable_input_is_retried(self, hass: HomeAssistant, freezer, entity):
        coord, _ = await _start(hass, freezer, calendar_state="off")
        before = hass.states.get(entity)
        hass.states.async_set(entity, "unavailable")
        await coord.async_first_plan()
        assert coord.data.has_plan and coord.data.inputs_pending
        hass.states.async_set(entity, before.state, before.attributes)
        await _at(hass, freezer, 60)
        assert not coord.data.inputs_pending and not coord._retrying

    async def test_a_missing_entity_is_late_only_while_home_assistant_starts(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"binary_sensor.k10_storm_active": None})
        assert not (await coord._async_compute(NOW)).inputs_pending
        hass.set_state(CoreState.starting)
        assert (await coord._async_compute(NOW)).inputs_pending
        hass.set_state(CoreState.running)

    async def test_an_empty_text_helper_is_a_normal_value(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_set("input_text.trip_planner_geo_2", "unknown")
        assert not (await coord._async_compute(NOW)).inputs_pending

    async def test_weather_warnings_switched_off_are_not_waited_for(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_boolean.trip_planner_weather": "off", "sensor.weather_warning_level": "unavailable"})
        assert not (await coord._async_compute(NOW)).inputs_pending


class TestLongEvents:
    async def test_a_trip_already_running_is_away_and_has_its_way_home(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_span("2026-01-05T18:00:00+00:00", "2026-01-06T17:00:00+00:00")]
        snap = await coord._async_compute(NOW)
        assert snap.km == 40.0  # one way only
        assert snap.result.credit_kwh == 0 and snap.days[0]["note"] == "away_all_day"
        assert snap.days[0]["home_hours"] == pytest.approx(6.2, abs=0.1)
        assert any("car away all night" in w for w in snap.warnings)

    async def test_a_running_trip_that_ends_after_the_planned_days_is_only_an_absence(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_span("2026-01-04T18:00:00+00:00", "2026-01-15T17:00:00+00:00")]
        snap = await coord._async_compute(NOW)
        assert all(row["trips_km"] == 0 and row["home_hours"] == 0 for row in snap.days)

    @pytest.mark.parametrize("bad", [
        ("2020-01-01T00:00:00+00:00", "9999-12-31T23:59:59-05:00", ""),
        ("2026-01-06T12:00:00+00:00", "9999-12-31T23:59:59", "10.0000, 10.5000"),
        ("0001-01-01T00:00:00+05:00", "2026-01-07T00:00:00+00:00", "10.0000, 10.5000"),
        ("2026-13-45T00:00:00+00:00", "2026-01-07T00:00:00+00:00", ""),
        ("2026-01-06T12:00:00+00:00", "2026-99-99T00:00:00+00:00", ""),
    ])
    async def test_one_impossible_event_leaves_the_rest_of_the_plan(self, hass: HomeAssistant, bad):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10), _span(*bad)]
        snap = await coord._async_compute(NOW)
        assert snap.has_plan and snap.km >= 80.0

    async def test_all_day_events_are_counted_on_planned_days_only(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)  # Monday: the plan runs to Sunday the 11th
        _set_states(hass, **{"input_number.trip_planner_horizon_min_days": "1"})
        fakes.events = [_span("2026-01-06", "2026-01-07"), _span("2026-01-12", "2026-01-13"),
                        _span("2026-01-04", "2026-01-06"), _span("9999-12-31", "9999-12-31")]
        snap = await coord._async_compute(NOW)
        assert "1 all-day event(s) ignored." in snap.warnings


class TestAtHome:
    async def test_an_event_at_home_is_no_absence(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = []
        empty = await coord._async_compute(NOW)
        fakes.events = [_span("2026-01-06T08:00:00+00:00", "2026-01-06T18:00:00+00:00", "Home")]
        at_home = await coord._async_compute(NOW)
        assert at_home.days == empty.days and at_home.target == empty.target

    async def test_an_event_at_home_does_not_split_the_chain(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10), Fakes.event(10, 11, FAR)]
        chain = await coord._async_compute(NOW)
        fakes.events.append(_span("2026-01-06T08:00:00+00:00", "2026-01-06T09:30:00+00:00", "Home"))
        assert (await coord._async_compute(NOW)).km == chain.km == 120.0


class TestGaps:
    """About 20 km from home: roughly 37 minutes each way on the estimate."""

    HOME_LL = (10.0, 10.0)

    def _lane(self, gap_h: float, token: str = "10.0000,10.2000") -> Lane:
        start = datetime(2026, 1, 6, 8)
        return Lane([
            Located(KIND_TRIP, start, start + timedelta(hours=1), token),
            Located(KIND_TRIP, start + timedelta(hours=1 + gap_h), start + timedelta(hours=2 + gap_h), token),
        ])

    @pytest.mark.parametrize("gap_h, goes_home", [(1.0, False), (2.0, False), (3.0, True), (10.0, True)])
    def test_the_car_goes_home_only_when_it_is_worth_it(self, gap_h, goes_home):
        legs = lane_legs(with_home_stops(self._lane(gap_h), [], self.HOME_LL))
        assert len(legs) == (4 if goes_home else 2)

    def test_an_event_at_home_in_the_gap_means_home(self):
        lane = self._lane(2.0)
        at = Located(KIND_TRIP, lane.events[0].end, lane.events[1].start, HOME)
        assert len(lane_legs(with_home_stops(lane, [at], self.HOME_LL))) == 4

    async def test_km_and_home_hours_agree(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(7, 8), Fakes.event(19, 20, "Place B 10.0000, 10.3100")]
        home_between = await coord._async_compute(NOW)
        assert home_between.km == 160.0  # twice there and back
        assert home_between.days[0]["home_hours"] == pytest.approx(24 - 2 - 4 * 0.75, abs=0.1)
        fakes.events = [Fakes.event(7, 8), Fakes.event(10, 11, "Place B 10.0000, 10.3100")]
        out = await coord._async_compute(NOW)
        assert out.km == 120.0
        assert out.days[0]["home_hours"] == pytest.approx(24 - 4 - 2 * 0.75, abs=0.1)


class TestRoutes:
    async def test_a_moved_home_asks_again(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        assert (await coord._async_compute(NOW)).km == 80.0
        hass.states.async_set("zone.home", "0", {"latitude": 12.0, "longitude": 10.0, "radius": 100})
        fakes.waze_km = 200.0
        assert (await coord._async_compute(NOW)).km == 400.0

    async def test_tracker_jitter_still_uses_the_cache(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        await coord._async_compute(NOW)
        hass.states.async_set("zone.home", "0", {"latitude": 10.0002, "longitude": 10.0, "radius": 100})
        await coord._async_compute(NOW)
        assert len(fakes.waze_calls) == 1

    async def test_a_cache_entry_from_before_is_ignored(self, hass: HomeAssistant):
        from custom_components.pv_excess_control.trip_places import leg_hash

        coord, _ = await _make(hass)
        coord._legs = {leg_hash(HOME, "10.0000,10.3000"): [1.0, 1.0]}
        assert (await coord._async_compute(NOW)).km == 80.0

    async def test_lookups_are_limited_and_tomorrow_comes_first(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_span(f"2026-01-07T{h:02d}:{m:02d}:00+00:00", f"2026-01-07T{h:02d}:{m:02d}:00+00:00",
                              f"10.{h:02d}{m:02d}, 10.5000") for h in range(8, 20) for m in (0, 30)]
        fakes.events.append(Fakes.event(9, 10))
        snap = await coord._async_compute(NOW)
        assert len(fakes.waze_calls) == MAX_NEW_ROUTES
        assert fakes.waze_calls[0]["destination"] == "10.0000,10.3000" and snap.km == 80.0
        assert any("route(s) estimated" in w for w in snap.warnings)
        first = len(fakes.waze_calls)
        await coord._async_compute(NOW)
        assert len(fakes.waze_calls) > first and len({c["destination"] for c in fakes.waze_calls}) > MAX_NEW_ROUTES

    @pytest.mark.parametrize("km", ["nan", "inf"])
    async def test_a_route_that_is_no_number_is_estimated(self, hass: HomeAssistant, km):
        coord, fakes = await _make(hass)
        fakes.waze_km = km
        assert math.isfinite((await coord._async_compute(NOW)).km)


class TestHangs:
    async def test_a_calendar_that_never_answers_does_not_block_the_planner(self, hass: HomeAssistant, monkeypatch):
        coord, fakes = await _make(hass)
        monkeypatch.setattr(trip_module, "SERVICE_TIMEOUT_S", 0.01, raising=False)

        async def hang(call: ServiceCall) -> dict:
            await asyncio.sleep(3600)
            return {}

        hass.services.async_register("calendar", "get_events", hang, supports_response=SupportsResponse.ONLY)
        async with asyncio.timeout(1):
            snap = await coord._async_compute(NOW)
        assert snap.inputs_pending and not snap.has_plan


class TestBadData:
    @pytest.mark.parametrize("value", [math.nan, math.inf])
    async def test_a_forecast_hour_that_is_no_number_gives_no_credit(self, hass: HomeAssistant, monkeypatch, value):
        from custom_components.pv_excess_control.models import ForecastData, HourlyForecast

        class Provider:
            def get_forecast(self, states):
                at = datetime(2026, 1, 6, 11)
                return ForecastData(1.0, [HourlyForecast(at, at + timedelta(hours=1), value, value)])

        monkeypatch.setattr(trip_module, "create_forecast_provider", lambda *_: Provider())
        coord, _ = await _make(hass)
        snap = await coord._async_compute(NOW)
        assert snap.result.credit_kwh == 0 and snap.days[0]["forecast_kwh"] == 0

    @pytest.mark.parametrize("items", [[None], None, [{"datetime": "2026-13-45T00:00:00", "condition": "x"}]])
    async def test_bad_weather_items_cost_only_the_conditions(self, hass: HomeAssistant, items):
        coord, fakes = await _make(hass)
        fakes.conditions = items
        snap = await coord._async_compute(NOW)
        assert snap.has_plan and "Weather forecast unavailable: no conditions." in snap.warnings

    @pytest.mark.parametrize("value, unit, kwh", [
        ("8000", "Wh", 8.0), ("8", "kWh", 8.0), ("0.008", "MWh", 8.0), ("8", None, 8.0), ("8", "W", None)])
    async def test_array_energy_is_read_in_its_own_unit(self, hass: HomeAssistant, value, unit, kwh):
        coord, _ = await _make(hass)
        hass.states.async_set("sensor.x", value, {"unit_of_measurement": unit} if unit else {})
        assert coord._energy_kwh("sensor.x") == (None if kwh is None else pytest.approx(kwh))


class TestPlaceText:
    T0, T1 = datetime(2026, 1, 6, 9), datetime(2026, 1, 6, 10)

    def _kind(self, text: str, **book):
        return resolve(RawEvent(self.T0, self.T1, text), PlaceBook(home=(10.0, 10.0), **book))

    @pytest.mark.parametrize("text", [
        "Place Z Street 1, https://maps.example/x", "https://maps.example/x"])
    def test_a_place_with_a_link_is_never_dropped_silently(self, text):
        assert self._kind(text).kind == KIND_UNLOCATED

    def test_a_link_does_not_hide_the_place(self):
        aliases = parse_alias_table("place a=10.4000,10.5000")
        assert self._kind("Place A, https://meet.example/x", aliases=aliases).token == "10.4000,10.5000"
        assert self._kind("https://maps.example/?q=10.2000,10.3000").token == "10.2000,10.3000"
        assert self._kind("Home https://zoom.us/j/1").token == HOME

    @pytest.mark.parametrize("text", [
        "https://zoom.us/j/1", "Zoom meeting https://zoom.us/j/1", "webex", "Microsoft Teams: teams.microsoft.com/l/x"])
    def test_a_pure_meeting_is_online(self, text):
        assert self._kind(text).kind == KIND_ONLINE

    def test_an_alias_matches_whole_words_only(self):
        aliases = parse_alias_table("gym=10.4000,10.5000")
        assert self._kind("Gymnasium Road 5", aliases=aliases).kind == KIND_UNLOCATED
        assert self._kind("The gym, hall 2", aliases=aliases).kind == KIND_TRIP

    def test_numbers_in_an_address_are_no_coordinates(self):
        assert self._kind("Building 4.2, 3.1 level").kind == KIND_UNLOCATED
        assert self._kind("10.2, 10.3").token == "10.2000,10.3000"


def _gated_calendar(hass: HomeAssistant, fakes: Fakes) -> asyncio.Event:
    """The calendar answers only once the returned event is set."""
    gate = asyncio.Event()

    async def wait(call: ServiceCall) -> dict:
        await gate.wait()
        return {"calendar.test_trips": {"events": fakes.events}}

    hass.services.async_register("calendar", "get_events", wait, supports_response=SupportsResponse.ONLY)
    return gate


async def _ticks() -> None:
    for _ in range(15):
        await asyncio.sleep(0)


class TestModeChangesDuringACompute:
    @pytest.mark.parametrize("planned_before", [True, False])
    async def test_a_mode_left_while_computing_gives_no_target(self, hass: HomeAssistant, freezer, planned_before):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        if not planned_before:
            hass.states.async_set(MODE, "Solar Only")
        await coord.async_first_plan()
        gate = _gated_calendar(hass, fakes)
        hass.states.async_set(MODE, "Charge at Night")
        if planned_before:
            hass.async_create_task(coord.async_first_plan())
        await _ticks()
        hass.states.async_set(MODE, "Solar Only")
        await _ticks()
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert coord.data.target is None and coord.data.status == MSG_NOT_NIGHT and not coord._retrying


class TestKeepWhileInputsAreLate:
    async def _gym(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        hass.states.async_set("input_text.trip_planner_places", "gym=10.0,11.0")
        fakes.waze_km = 120.0
        fakes.events = [_span("2026-01-06T09:00:00+00:00", "2026-01-06T17:00:00+00:00", "Gym")]
        await coord.async_first_plan()
        return coord, fakes

    async def test_a_missing_place_table_does_not_lower_the_target(self, hass: HomeAssistant, freezer):
        coord, _ = await self._gym(hass, freezer)
        good = coord.data
        hass.states.async_set("input_text.trip_planner_places", "unavailable")
        await coord.async_first_plan()
        assert coord.data.target == good.target and coord.data.km == 240.0 and coord.data.inputs_pending
        assert any("kept" in w for w in coord.data.warnings)
        hass.states.async_set("input_text.trip_planner_places", "gym=10.0,11.0")
        await _at(hass, freezer, 60)
        assert not coord.data.inputs_pending and not any("kept" in w for w in coord.data.warnings)

    async def test_with_all_inputs_there_a_cancelled_trip_counts_at_once(self, hass: HomeAssistant, freezer):
        coord, fakes = await self._gym(hass, freezer)
        before = coord.data.target
        fakes.events = []
        await coord.async_first_plan()
        assert coord.data.km == 0 and coord.data.target < before

    async def test_a_cancelled_trip_counts_when_the_missing_input_was_missing_before(self, hass: HomeAssistant, freezer):
        coord, fakes = await self._gym(hass, freezer)
        hass.states.async_set("binary_sensor.k10_storm_active", "unavailable")
        coord.data = replace(coord.data, late=frozenset({"binary_sensor.k10_storm_active"}))
        fakes.events = []
        await coord.async_first_plan()
        assert coord.data.km == 0 and not any("kept" in w for w in coord.data.warnings)

    async def test_a_new_trip_counts_even_while_another_input_is_gone(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        fakes.events = []
        await coord.async_first_plan()
        before = coord.data.target
        fakes.events, fakes.waze_km = [Fakes.event(9, 17)], 120.0
        hass.states.async_set("binary_sensor.k10_storm_active", "unavailable")
        await coord.async_first_plan()
        assert coord.data.km == 240.0 and coord.data.target > before


class TestOneWayHome:
    A = ("2026-01-04T10:00:00+00:00", "2026-01-06T12:00:00+00:00")
    B = ("2026-01-05T15:00:00+00:00", "2026-01-06T11:00:00+00:00", "Place B 10.0000, 10.3100")

    async def test_overlapping_running_trips_have_one_way_home(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.waze_km = 150.0
        fakes.events = [_span(*self.A), _span(*self.B)]
        assert (await coord._async_compute(NOW)).km == 150.0
        fakes.events.append(_span("2026-01-06T09:00:00+00:00", "2026-01-06T10:00:00+00:00", self.B[2]))
        assert (await coord._async_compute(NOW)).km == 150.0

    async def test_a_trip_after_the_return_adds_up(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_span(*self.A), Fakes.event(18, 19)]
        assert (await coord._async_compute(NOW)).km == 120.0

    async def test_the_way_to_the_next_stop_counts_while_away(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_span(*self.A), Fakes.event(9, 10, FAR)]
        assert (await coord._async_compute(NOW)).km == 80.0  # A to F, F to home


class TestRoutineWhileAway:
    async def test_no_routine_km_on_a_day_spent_away(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        hass.states.async_set("input_text.trip_planner_routine_km", "50;50;50;50;50;50;50")
        fakes.waze_km = 20.0
        fakes.events = [_span("2026-01-06T17:00:00+00:00", "2026-01-08T12:00:00+00:00")]
        snap = await coord._async_compute(NOW)
        assert [row["trips_km"] for row in snap.days[:4]] == [90.0, 0.0, 50.0, 50.0]


class TestStillToLeaveTonight:
    EVENT = ("2026-01-05T23:30:00+00:00", "2026-01-06T00:30:00+00:00")

    async def test_the_drive_there_is_still_ahead(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_span(*self.EVENT)]
        snap = await coord._async_compute(NOW)  # 20:55, 45 minutes each way
        assert snap.km == 80.0
        # home 22:00 to 22:45 and from 01:15
        charge = snap.result.per_day[0]
        assert charge.grid_start == "2026-01-05T22:00"
        hours = charge.grid_kwh / 75 * 100 / 40 * 10
        end = datetime.fromisoformat(charge.grid_end)
        assert (end - datetime(2026, 1, 6, 1, 15)).total_seconds() / 3600 == pytest.approx(hours - 0.75, abs=0.02)

    async def test_once_it_has_begun_only_the_way_home_is_left(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_span(*self.EVENT)]
        assert (await coord._async_compute(NOW.replace(hour=23, minute=40))).km == 40.0


class TestMeetingText:
    _kind = TestPlaceText._kind
    T0, T1 = TestPlaceText.T0, TestPlaceText.T1

    @pytest.mark.parametrize("text", [
        "https://zoom.us/j/1 Passcode: 12ab34", "Microsoft Teams-Besprechung", "Microsoft Teams Meeting",
        "Webex-Meeting 1234 567", "Zoom Meeting, Kenncode 99", "Besprechung https://teams.microsoft.com/l/x ID 12 34",
        "Teams", "Google Meet", "https://meet.example/abc beitreten"])
    def test_a_known_meeting_never_warns(self, text):
        assert self._kind(text).kind == KIND_ONLINE

    def test_a_meeting_with_a_known_place_is_that_place(self):
        aliases = parse_alias_table("place a=10.4000,10.5000")
        assert self._kind("Place A / Microsoft Teams Meeting", aliases=aliases).token == "10.4000,10.5000"
        assert self._kind("Place A https://zoom.us/j/1 Passcode 1", aliases=aliases).token == "10.4000,10.5000"

    def test_a_place_that_only_sounds_like_a_meeting_still_warns(self):
        assert self._kind("Zoom World, Place Z").kind == KIND_UNLOCATED

    @pytest.mark.parametrize("text", ["a" * 200_000, "zoom.u" * 40_000, "http" * 50_000, "1.1" * 70_000])
    def test_long_text_is_read_in_linear_time(self, text):
        began = time.perf_counter()
        self._kind(text)
        assert time.perf_counter() - began < 1.0
