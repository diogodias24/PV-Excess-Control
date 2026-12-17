"""Trip planner glue: every input is read from its own entity, fail-safe defaults, boundaries, routes and parsing.

Each test pins one number or one wiring that would otherwise be a silent wrong plan. Synthetic data only.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.pv_excess_control import trip_coordinator
from custom_components.pv_excess_control.const import (
    CONF_BATTERY_STRATEGY,
    CONF_EV_SOC_ENTITY,
    CONF_FORECAST_PROVIDER,
    CONF_FORECAST_SENSOR,
    CONF_TRIP_ORIGIN,
    CONF_TRIP_WAZE_ENTRY,
)
from custom_components.pv_excess_control.trip_coordinator import (
    DEFAULTS,
    MSG_NO_ROUTES,
    TripSnapshot,
    _raw_event,
)
from custom_components.pv_excess_control.trip_inputs import k10_target_0800
from custom_components.pv_excess_control.trip_places import address_hash, estimate_leg, haversine_km
from custom_components.pv_excess_control.trip_planner import STATUS_OK, PlanResult
from tests.test_trip_coordinator import (  # noqa: F401 (_no_waze_unload is an autouse fixture)
    FORECAST,
    NOW,
    TITLE,
    Fakes,
    _make,
    _no_waze_unload,
    _set_states,
)

HOME_TEXT = "10.0000,10.0000"
PLACE_A = "10.0000,10.3000"
PLACE_B = "10.0000,10.9000"
JAN6 = date(2026, 1, 6)


@pytest.fixture
def seen(monkeypatch):
    """What ``plan`` was called with: (days, soc, params) per computation."""
    calls: list[tuple] = []
    real = trip_coordinator.plan

    def spy(days, soc, params):
        calls.append((days, soc, params))
        return real(days, soc, params)

    monkeypatch.setattr(trip_coordinator, "plan", spy)
    return calls


def _day(days, when: date):
    return next(d for d in days if d.date == when)


# ------------------------------------------------------------------------------------ fail-safe defaults


class TestDefaults:
    def test_the_defaults_are_the_live_helper_values(self):
        assert DEFAULTS == {
            "input_number.trip_planner_surplus": 25.0,
            "input_number.trip_planner_min_target": 40.0,
            "input_number.trip_planner_charge_kw": 4.2,
            "input_number.trip_planner_night_gain": 40.0,
            "input_number.trip_planner_horizon_min_days": 2.0,
        }

    async def test_unavailable_helpers_fall_back_with_a_named_warning(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        _set_states(hass, **{
            "input_number.trip_planner_surplus": None, "input_number.trip_planner_min_target": "unknown",
            "input_number.trip_planner_charge_kw": "unavailable", "input_number.trip_planner_night_gain": None,
            "input_number.trip_planner_horizon_min_days": None,
        })
        snap = await coord._async_compute(NOW)
        params = seen[-1][2]
        assert (params.surplus_margin_pct, params.min_target_pct) == (25.0, 40.0)
        assert (params.charge_kw, params.night_gain_pct, params.horizon_min_days) == (4.2, 40.0, 2)
        assert "input_number.trip_planner_surplus unavailable: default 25 used." in snap.warnings
        assert "input_number.trip_planner_min_target unavailable: default 40 used." in snap.warnings
        assert "input_number.trip_planner_charge_kw unavailable: default 4.2 used." in snap.warnings
        assert "input_number.trip_planner_night_gain unavailable: default 40 used." in snap.warnings
        assert snap.result.floor >= 40.0

    async def test_every_tuning_helper_is_read_from_its_own_entity(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        _set_states(hass, **{
            "input_number.trip_planner_surplus": "33", "input_number.trip_planner_min_target": "44",
            "input_number.trip_planner_charge_kw": "3.3", "input_number.trip_planner_night_gain": "55",
            "input_number.trip_planner_horizon_min_days": "3",
        })
        snap = await coord._async_compute(NOW)
        params = seen[-1][2]
        assert (params.surplus_margin_pct, params.min_target_pct) == (33.0, 44.0)
        assert (params.charge_kw, params.night_gain_pct, params.horizon_min_days) == (3.3, 55.0, 3)
        assert not any("default" in w for w in snap.warnings)

    @pytest.mark.parametrize("value, expected", [
        (None, 2), ("0", 2), ("0.5", 1), ("1", 1), ("3", 3), ("7", 7), ("12", 7), ("-4", 1)])
    async def test_horizon_days_are_clamped_to_1_through_7(self, hass: HomeAssistant, seen, value, expected):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_number.trip_planner_horizon_min_days": value})
        await coord._async_compute(NOW)
        days, _, params = seen[-1]
        assert params.horizon_min_days == expected
        assert len(days) == max(6, expected)  # Tuesday through Sunday, longer when asked

    async def test_solar_limit_default_and_input(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_number.tesla_solar_limit_pct": "65"})
        snap = await coord._async_compute(NOW)
        assert seen[-1][2].solar_limit_pct == 65.0
        assert "Solar limit unavailable: no solar credit." not in snap.warnings
        _set_states(hass, **{"input_number.tesla_solar_limit_pct": "unavailable"})
        snap = await coord._async_compute(NOW)
        days, _, params = seen[-1]
        assert params.solar_limit_pct == 80.0
        assert all(d.hourly_surplus_kwh is None for d in days)
        assert "Solar limit unavailable: no solar credit." in snap.warnings

    @pytest.mark.parametrize("state, expected, warns", [(None, True, True), ("on", True, False), ("off", False, False)])
    async def test_storm_sensor_none_means_storm(self, hass: HomeAssistant, seen, state, expected, warns):
        coord, _ = await _make(hass)
        _set_states(hass, **{"binary_sensor.k10_storm_active": state})
        snap = await coord._async_compute(NOW)
        assert seen[-1][2].storm_active is expected
        assert ("Storm sensor unavailable: no solar credit." in snap.warnings) is warns
        assert (snap.result.credit_kwh == 0) is expected

    @pytest.mark.parametrize("ble, battery, expected, warns", [
        ("40", "55", 40.0, False),   # the first entity wins
        ("0", "55", 55.0, False),    # zero is not a reading: the second entity is used
        ("unknown", "55", 55.0, False),
        (None, "55", 55.0, False),
        ("0", None, 0.0, True),
        (None, None, 0.0, True),
        ("0", "0", 0.0, True),
    ])
    async def test_battery_level_sources(self, hass: HomeAssistant, seen, ble, battery, expected, warns):
        coord, _ = await _make(hass)
        _set_states(hass, **{"sensor.tesla_ble_charge_level": ble, "sensor.tesla_battery_level": battery})
        snap = await coord._async_compute(NOW)
        assert seen[-1][1] == expected
        assert ("Battery level unknown: assumed empty." in snap.warnings) is warns

    async def test_unknown_battery_level_plans_from_empty_not_full(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"sensor.tesla_ble_charge_level": None})
        empty = await coord._async_compute(NOW)
        _set_states(hass, **{"sensor.tesla_ble_charge_level": "100"})
        full = await coord._async_compute(NOW)
        assert empty.result.per_day[0].soc_morning == 0.0
        assert empty.result.per_day[0].grid_kwh > full.result.per_day[0].grid_kwh

    async def test_charge_mode_unavailable_is_its_own_message(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_select.tesla_charge_mode_helper": None})
        snap = await coord._async_compute(NOW)
        assert snap.status == "Trip planner: charge mode unavailable, nothing planned."
        assert snap.plan_date == date(2026, 1, 5)


# ------------------------------------------------------------------------------------ Battery Assist


def _with_assist(coord, subentries, assist, share):
    coord._assist_source = SimpleNamespace(appliance_battery_assist=assist, appliance_battery_assist_max_share=share)
    coord.config_entry = SimpleNamespace(data=coord.config_entry.data, subentries=subentries)


class TestBatteryAssist:
    async def test_without_a_source_assist_is_off_at_80(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        assert coord._battery_assist() == (False, 80.0)
        await coord._async_compute(NOW)
        params = seen[-1][2]
        assert (params.battery_assist_on, params.battery_assist_max_share_pct) == (False, 80.0)

    async def test_assist_follows_the_appliance_with_a_car_soc_entity(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        sub = SimpleNamespace(data={CONF_EV_SOC_ENTITY: "sensor.car_soc"})
        _with_assist(coord, {"s1": sub}, {"s1": True}, {"s1": 55})
        assert coord._battery_assist() == (True, 55.0)

    async def test_assist_share_defaults_to_30_for_an_appliance_without_one(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        sub = SimpleNamespace(data={CONF_EV_SOC_ENTITY: "sensor.car_soc"})
        _with_assist(coord, {"s1": sub}, {"s1": True}, {})
        assert coord._battery_assist() == (True, 30.0)

    @pytest.mark.parametrize("soc_entity, assist", [("", True), (None, True), ("sensor.car_soc", False)])
    async def test_assist_stays_off(self, hass: HomeAssistant, soc_entity, assist):
        coord, _ = await _make(hass)
        sub = SimpleNamespace(data={CONF_EV_SOC_ENTITY: soc_entity})
        _with_assist(coord, {"s1": sub}, {"s1": assist}, {"s1": 55})
        assert coord._battery_assist() == (False, 80.0)

    async def test_assist_reaches_the_planner(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        sub = SimpleNamespace(data={CONF_EV_SOC_ENTITY: "sensor.car_soc"})
        _with_assist(coord, {"s1": sub}, {"s1": True}, {"s1": 45})
        await coord._async_compute(NOW)
        params = seen[-1][2]
        assert (params.battery_assist_on, params.battery_assist_max_share_pct) == (True, 45.0)

    async def test_the_second_appliance_counts_when_the_first_has_no_assist(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        subs = {"s1": SimpleNamespace(data={CONF_EV_SOC_ENTITY: "sensor.a"}),
                "s2": SimpleNamespace(data={CONF_EV_SOC_ENTITY: "sensor.b"})}
        _with_assist(coord, subs, {"s1": False, "s2": True}, {"s2": 35})
        assert coord._battery_assist() == (True, 35.0)


# ------------------------------------------------------------------------------------ hour boundaries


class TestHourBoundaries:
    @pytest.mark.parametrize("hour, minute, plan_date", [
        (0, 0, date(2026, 1, 4)), (11, 59, date(2026, 1, 4)), (12, 0, date(2026, 1, 5)),
        (12, 1, date(2026, 1, 5)), (13, 0, date(2026, 1, 5)), (20, 55, date(2026, 1, 5)), (23, 59, date(2026, 1, 5))])
    async def test_plan_day_flips_at_noon(self, hass: HomeAssistant, hour, minute, plan_date):
        coord, _ = await _make(hass)
        snap = await coord._async_compute(datetime(2026, 1, 5, hour, minute, tzinfo=timezone.utc))
        assert snap.plan_date == plan_date
        assert snap.days[0]["date"] == (plan_date + timedelta(days=1)).isoformat()

    async def test_plan_day_flips_at_noon_in_the_empty_snapshots_too(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_select.tesla_charge_mode_helper": "Solar Only"})
        before = await coord._async_compute(datetime(2026, 1, 5, 11, 59, tzinfo=timezone.utc))
        after = await coord._async_compute(datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc))
        assert (before.plan_date, after.plan_date) == (date(2026, 1, 4), date(2026, 1, 5))

    async def test_k10_reads_tomorrows_forecast_from_noon(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        _set_states(hass, **{
            "sensor.solar_forecast_today": "35", "sensor.energy_production_today_2": "35",
            "sensor.energy_production_today_3": "35", "sensor.solar_forecast_tomorrow": "10",
            "sensor.energy_production_tomorrow_2": "10", "sensor.energy_production_tomorrow_3": "10"})
        assert coord._k10_target(False) == k10_target_0800(35.0, True) == 25.0
        assert coord._k10_target(True) == k10_target_0800(10.0, True) == 50.0
        await coord._async_compute(datetime(2026, 1, 5, 11, 59, tzinfo=timezone.utc))
        assert seen[-1][2].k10_target_0800_pct == 25.0
        await coord._async_compute(datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc))
        assert seen[-1][2].k10_target_0800_pct == 50.0

    async def test_k10_needs_all_three_sensors(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"sensor.solar_forecast_tomorrow": "10"})
        assert coord._k10_target(True) == 35.0

    async def test_appliance_first_strategy_fixes_the_k10_target_at_100(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass, **{CONF_BATTERY_STRATEGY: "appliance_first"})
        await coord._async_compute(NOW)
        assert seen[-1][2].k10_target_0800_pct == 100.0


# ------------------------------------------------------------------------------------ wh per km


class TestWhPerKm:
    async def test_override_is_read_and_rounded_to_a_whole_number(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_number.trip_planner_wh_per_km_override": "172.46",
                             "input_number.trip_planner_wh_per_km_default": "210"})
        snap = await coord._async_compute(NOW)
        assert snap.inputs == {
            "wh_per_km": 172, "wh_source": "override", "forecast_source": "provider", "night_cap_pct": 80.0}
        assert type(snap.inputs["wh_per_km"]) is int

    async def test_default_helper_is_read(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_number.trip_planner_wh_per_km_default": "210"})
        assert (await coord._async_compute(NOW)).inputs == {
            "wh_per_km": 210, "wh_source": "default", "forecast_source": "provider",
            "night_cap_pct": 80.0}

    async def test_builtin_default_without_any_helper(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        assert (await coord._async_compute(NOW)).inputs == {
            "wh_per_km": 170, "wh_source": "default", "forecast_source": "provider",
            "night_cap_pct": 80.0}

    async def test_learned_value_uses_the_car_battery_size(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_text.trip_planner_learned": "300;60",
                             "input_number.trip_planner_wh_per_km_default": "210"})
        # 60 % of 75 kWh over 300 km = 150 Wh/km
        assert (await coord._async_compute(NOW)).inputs == {
            "wh_per_km": 150, "wh_source": "learned", "forecast_source": "provider",
            "night_cap_pct": 80.0}

    async def test_the_plan_uses_the_wh_per_km(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_number.trip_planner_wh_per_km_override": "200"})
        snap = await coord._async_compute(NOW)
        assert snap.kwh == pytest.approx(80 * 0.2)


# ------------------------------------------------------------------------------------ places


class TestPlaceInputs:
    async def test_the_alias_table_is_read(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10, "Place Z")]
        _set_states(hass, **{"input_text.trip_planner_places": "place z=10.0000,10.3000"})
        snap = await coord._async_compute(NOW)
        assert snap.km == pytest.approx(80.0)
        assert not any(w.startswith("Not located") for w in snap.warnings)

    @pytest.mark.parametrize("field", [1, 2, 3])
    async def test_each_geo_helper_is_part_of_the_place_memory(self, hass: HomeAssistant, field):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10, "Place M Street 3")]
        key = address_hash("place m street 3")
        _set_states(hass, **{f"input_text.trip_planner_geo_{field}": f"{key}=10.0000,10.3000a"})
        snap = await coord._async_compute(NOW)
        assert snap.km == pytest.approx(80.0)
        assert "1 approximate place(s) used (town only)." in snap.warnings

    async def test_geo_helpers_are_joined(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10, "Place M Street 3"), Fakes.event(11, 12, "Place N Street 4")]
        _set_states(hass, **{
            "input_text.trip_planner_geo_1": f"{address_hash('place m street 3')}=10.0000,10.3000a",
            "input_text.trip_planner_geo_3": f"{address_hash('place n street 4')}=10.0000,10.9000a"})
        snap = await coord._async_compute(NOW)
        assert "2 approximate place(s) used (town only)." in snap.warnings
        assert not any(w.startswith("Not located") for w in snap.warnings)

    async def test_approximate_places_are_counted_for_the_first_day_only(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10, "Place M Street 3", day=8)]
        _set_states(hass, **{"input_text.trip_planner_geo_1": f"{address_hash('place m street 3')}=10.0000,10.3000a"})
        snap = await coord._async_compute(NOW)
        assert snap.km == 0.0 and _by_date(snap)["2026-01-08"]["trips_km"] == 80.0
        assert not any("approximate" in w for w in snap.warnings)

    async def test_home_coordinates_come_from_the_zone_attributes(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_set("zone.home", "0", {"latitude": 10.0, "longitude": 20.0})
        assert coord._home_coords() == (10.0, 20.0)

    @pytest.mark.parametrize("origin", [None, ""])
    async def test_an_empty_origin_setting_means_zone_home(self, hass: HomeAssistant, origin):
        coord, _ = await _make(hass, **{CONF_TRIP_ORIGIN: origin})
        assert coord._home_coords() == (10.0, 10.0)
        assert (await coord._async_compute(NOW)).has_plan

    async def test_a_custom_origin_entity_is_used(self, hass: HomeAssistant):
        coord, _ = await _make(hass, **{CONF_TRIP_ORIGIN: "device_tracker.owner"})
        assert coord._home_coords() is None
        hass.states.async_set("device_tracker.owner", "home", {"latitude": 11.0, "longitude": 12.0})
        assert coord._home_coords() == (11.0, 12.0)

    async def test_a_half_known_origin_is_no_origin(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_set("zone.home", "0", {"latitude": 10.0})
        assert coord._home_coords() is None
        hass.states.async_set("zone.home", "0", {"longitude": 10.0})
        assert coord._home_coords() is None

    async def test_zones_carry_name_position_radius_in_km_and_the_home_flag(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_set("zone.work", "0", {"latitude": 11.0, "longitude": 12.0, "radius": 500,
                                                 "friendly_name": " Work Place "})
        hass.states.async_set("zone.broken", "0", {"latitude": 11.0})
        hass.states.async_set("zone.nolatlon", "0", {"radius": 100})
        work = next(z for z in coord._zones() if z.lat == 11.0)
        assert (work.name, work.lat, work.lon, work.radius_km, work.is_home) == ("work place", 11.0, 12.0, 0.5, False)
        home = next(z for z in coord._zones() if z.is_home)
        assert (home.lat, home.lon, home.radius_km) == (10.0, 10.0, 0.1)
        assert len(coord._zones()) == 2


def _by_date(snap):
    return {row["date"]: row for row in snap.days}


# ------------------------------------------------------------------------------------ calendar and routes


class TestCalendarItems:
    async def test_junk_calendar_items_are_skipped(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [Fakes.event(9, 10), "junk", None, 7, {"start": "2026-01-06Tgarbage", "end": "x"}]
        snap = await coord._async_compute(NOW)
        assert snap.has_plan and snap.km == pytest.approx(80.0)

    def test_raw_event_all_day(self):
        got = _raw_event({"start": "2026-01-06", "end": "2026-01-07", "location": "Place A", "description": None})
        assert (got.start, got.end, got.location, got.description) == (None, None, "Place A", "")

    def test_raw_event_unparseable_start_is_dropped(self):
        assert _raw_event({"start": "2026-01-06Tgarbage", "end": ""}) is None
        assert _raw_event("text") is None and _raw_event(None) is None

    async def test_raw_event_without_an_end_is_a_point(self, hass: HomeAssistant):
        await hass.config.async_set_time_zone("UTC")
        got = _raw_event({"start": "2026-01-06T09:00:00+00:00"})
        assert got.start == got.end == datetime(2026, 1, 6, 9, 0)

    async def test_raw_event_end_never_before_start(self, hass: HomeAssistant):
        await hass.config.async_set_time_zone("UTC")
        got = _raw_event({"start": "2026-01-06T10:00:00", "end": "2026-01-06T09:00:00"})
        assert (got.start, got.end) == (datetime(2026, 1, 6, 10, 0), datetime(2026, 1, 6, 10, 0))
        got = _raw_event({"start": "2026-01-06T10:00:00", "end": "2026-01-06T11:30:00"})
        assert got.end == datetime(2026, 1, 6, 11, 30)

    async def test_raw_event_times_are_local_and_naive(self, hass: HomeAssistant):
        await hass.config.async_set_time_zone("UTC")
        got = _raw_event({"start": "2026-01-06T09:00:00+02:00", "end": "2026-01-06T10:00:00+02:00"})
        assert (got.start, got.end) == (datetime(2026, 1, 6, 7, 0), datetime(2026, 1, 6, 8, 0))
        assert got.start.tzinfo is None

    async def test_raw_event_times_follow_the_home_time_zone(self, hass: HomeAssistant):
        await hass.config.async_set_time_zone("Europe/Berlin")
        got = _raw_event({"start": "2026-01-06T09:00:00+00:00", "end": "2026-01-06T10:00:00+00:00"})
        assert got.start == datetime(2026, 1, 6, 10, 0)

    def test_estimate_is_the_straight_line_times_1_4_at_50_kmh(self):
        home = (40.0, 5.0)
        km, minutes = estimate_leg("home", "40.0000,5.5000", home)
        assert km == pytest.approx(haversine_km(home, (40.0, 5.5)) * 1.4)
        assert minutes == pytest.approx(km / 50 * 60)
        assert estimate_leg("40.0000,5.5000", "home", home)[0] == pytest.approx(km)
        far, _ = estimate_leg("41.0000,5.0000", "40.0000,5.5000", home)
        assert far == pytest.approx(haversine_km((41.0, 5.0), (40.0, 5.5)) * 1.4)


# ------------------------------------------------------------------------------------ route service


def _km_by_pair(table: dict[frozenset, float]):
    def km_for(data: dict) -> float:
        return table[frozenset((data["origin"], data["destination"]))]
    return km_for


PLACE_C = "10.0000,10.6000"
EVENT_A = "Place A 10.0000, 10.3000"
EVENT_B = "Place B 10.0000, 10.9000"
EVENT_C = "Place C 10.0000, 10.6000"


def _raw(start_h: int, start_m: int, end_h: int, end_m: int, location: str, day: int = 6) -> dict:
    return {"start": f"2026-01-{day:02d}T{start_h:02d}:{start_m:02d}:00+00:00",
            "end": f"2026-01-{day:02d}T{end_h:02d}:{end_m:02d}:00+00:00", "summary": TITLE,
            "location": location, "description": ""}


class TestRoutes:
    async def test_the_route_call_is_exactly_origin_destination_region_units(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        await coord._async_compute(NOW)
        assert fakes.waze_calls == [
            {"origin": HOME_TEXT, "destination": PLACE_A, "region": "eu", "units": "metric"}]

    async def test_home_is_sent_as_coordinates_on_either_side_of_a_leg(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        running = {**_raw(18, 0, 17, 0, EVENT_A, day=5), "end": "2026-01-06T17:00:00+00:00"}
        fakes.events = [running, _raw(18, 0, 19, 0, EVENT_B)]
        await coord._async_compute(NOW)
        assert [(c["origin"], c["destination"]) for c in fakes.waze_calls] == [
            (PLACE_A, HOME_TEXT), (HOME_TEXT, PLACE_B)]

    async def test_a_failed_route_is_not_asked_again_in_the_same_run(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.waze_fail_first = 1
        snap = await coord._async_compute(NOW)
        assert len(fakes.waze_calls) == 1
        assert snap.km == pytest.approx(2 * estimate_leg(PLACE_A, "home", (10.0, 10.0))[0])
        assert "1 route(s) estimated." in snap.warnings

    async def test_a_failed_route_is_estimated_and_counted(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.waze_fails = True
        snap = await coord._async_compute(NOW)
        assert "1 route(s) estimated." in snap.warnings
        assert snap.km == pytest.approx(2 * estimate_leg(PLACE_A, "home", (10.0, 10.0))[0])
        assert len(fakes.waze_calls) == 1

    @pytest.mark.parametrize("region, expected", [("US", "us"), ("eu", "eu"), ("Il", "il")])
    async def test_region_comes_from_the_route_entry_lower_cased(self, hass: HomeAssistant, region, expected):
        coord, fakes = await _make(hass)
        waze = hass.config_entries.async_entries("waze_travel_time")[0]
        hass.config_entries.async_update_entry(waze, data={"region": region})
        await coord._async_compute(NOW)
        assert fakes.waze_calls[0]["region"] == expected

    async def test_region_defaults_to_eu(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        waze = hass.config_entries.async_entries("waze_travel_time")[0]
        hass.config_entries.async_update_entry(waze, data={})
        assert coord._waze_region() == "eu"
        await coord._async_compute(NOW)
        assert fakes.waze_calls[0]["region"] == "eu"

    @pytest.mark.parametrize("entry_id", [None, "", "does-not-exist"])
    async def test_region_without_a_route_entry_is_eu(self, hass: HomeAssistant, entry_id):
        coord, _ = await _make(hass, **{CONF_TRIP_WAZE_ENTRY: entry_id})
        assert coord._waze_region() == "eu"
        assert not coord._waze_ready()

    async def test_route_service_is_not_used_unless_the_entry_is_loaded(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        waze = hass.config_entries.async_entries("waze_travel_time")[0]
        assert coord._waze_ready()
        waze.mock_state(hass, ConfigEntryState.SETUP_ERROR)
        assert not coord._waze_ready()
        snap = await coord._async_compute(NOW)
        assert fakes.waze_calls == []
        assert MSG_NO_ROUTES in snap.warnings and snap.has_plan

    async def test_route_service_is_not_used_without_the_service(self, hass: HomeAssistant):
        coord, fakes = await _make(hass, waze=False)
        snap = await coord._async_compute(NOW)
        assert not coord._waze_ready()
        assert MSG_NO_ROUTES in snap.warnings
        assert snap.km == pytest.approx(2 * estimate_leg(PLACE_A, "home", (10.0, 10.0))[0])

    async def test_no_trips_means_no_route_warning_and_no_calls(self, hass: HomeAssistant):
        coord, fakes = await _make(hass, waze=False)
        fakes.events = []
        snap = await coord._async_compute(NOW)
        assert MSG_NO_ROUTES not in snap.warnings and snap.status == "Trips Tue: none"

    async def test_cached_legs_are_not_asked_again(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        await coord._async_compute(NOW)
        await coord._async_compute(NOW)
        assert len(fakes.waze_calls) == 1

    async def test_a_zero_distance_route_is_no_route(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.waze_km = 0.0
        assert await coord._async_route(PLACE_A, HOME_TEXT) is None
        fakes.waze_km = 12.5
        assert await coord._async_route(PLACE_A, HOME_TEXT) == (12.5, 45.0)

    def test_estimate_is_the_straight_line_times_1_4_at_50_kmh(self):
        home = (40.0, 5.0)
        km, minutes = estimate_leg("home", "40.0000,5.5000", home)
        assert km == pytest.approx(haversine_km(home, (40.0, 5.5)) * 1.4)
        assert minutes == pytest.approx(km / 50 * 60)
        assert estimate_leg("40.0000,5.5000", "home", home)[0] == pytest.approx(km)
        far, _ = estimate_leg("41.0000,5.0000", "40.0000,5.5000", home)
        assert far == pytest.approx(haversine_km((41.0, 5.0), (40.0, 5.5)) * 1.4)
        # latitude first: swapped coordinates would be a different point at this latitude
        assert estimate_leg("home", "60.0000,5.0000", home)[0] == pytest.approx(haversine_km(home, (60.0, 5.0)) * 1.4)


# ------------------------------------------------------------------------------------ trips and lanes


class TestTrips:
    async def test_only_the_longest_overlapping_lane_counts(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_raw(9, 0, 12, 0, EVENT_A), _raw(10, 0, 11, 0, EVENT_B)]
        fakes.waze_km_for = _km_by_pair({frozenset((HOME_TEXT, PLACE_A)): 40.0, frozenset((HOME_TEXT, PLACE_B)): 100.0})
        snap = await coord._async_compute(NOW)
        assert snap.km == pytest.approx(200.0)
        assert snap.status.startswith("Trips Tue: 2 stop(s), 200 km")

    async def test_a_lane_carries_all_its_legs_and_the_others_nothing(self, hass: HomeAssistant, seen):
        coord, fakes = await _make(hass)
        fakes.events = [_raw(9, 0, 10, 0, EVENT_A), _raw(11, 0, 12, 0, EVENT_B), _raw(9, 30, 11, 30, EVENT_C)]
        fakes.waze_km_for = _km_by_pair({
            frozenset((HOME_TEXT, PLACE_A)): 10.0, frozenset((PLACE_A, PLACE_B)): 300.0,
            frozenset((HOME_TEXT, PLACE_B)): 10.0, frozenset((HOME_TEXT, PLACE_C)): 50.0})
        snap = await coord._async_compute(NOW)
        assert snap.km == pytest.approx(320.0)
        trips = seen[-1][0][0].trips
        assert [(t.km, t.start.hour, t.start.minute, t.end.hour, t.travel_min) for t in trips] == [
            (10.0, 9, 0, 11, 45.0), (310.0, 11, 0, 12, 45.0), (0.0, 9, 30, 11, 45.0)]
        assert [t.back_min for t in trips] == [0.0, 45.0, 45.0]  # out from the first stop to the second

    async def test_the_same_place_twice_has_no_leg_between(self, hass: HomeAssistant, seen):
        coord, fakes = await _make(hass)
        fakes.events = [_raw(9, 0, 10, 0, EVENT_A), _raw(11, 0, 12, 0, EVENT_A)]
        snap = await coord._async_compute(NOW)
        assert snap.km == pytest.approx(80.0)
        assert snap.status.startswith("Trips Tue: 2 stop(s), 80 km")
        trips = seen[-1][0][0].trips
        assert [(t.km, t.travel_min) for t in trips] == [(40.0, 45.0), (40.0, 0.0)]

    async def test_trip_start_and_end_are_kept_in_order_as_local_times(self, hass: HomeAssistant, seen):
        coord, fakes = await _make(hass)
        fakes.events = [_raw(9, 0, 10, 0, EVENT_A)]
        await coord._async_compute(NOW)
        trip = seen[-1][0][0].trips[0]
        assert (trip.start, trip.end) == (datetime(2026, 1, 6, 9, 0), datetime(2026, 1, 6, 10, 0))
        assert trip.travel_min == 45.0

    async def test_events_outside_the_horizon_cost_nothing(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_raw(9, 0, 10, 0, EVENT_A, day=5), _raw(9, 0, 10, 0, EVENT_B, day=20),
                        _raw(9, 0, 10, 0, "Nowhere Land", day=20)]
        snap = await coord._async_compute(NOW)
        assert fakes.waze_calls == []
        assert snap.km == 0.0 and not any(w.startswith("Not located") for w in snap.warnings)

    async def test_the_last_horizon_day_is_inside_and_the_day_after_is_not(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_raw(9, 0, 10, 0, EVENT_A, day=11)]
        snap = await coord._async_compute(NOW)
        assert _by_date(snap)["2026-01-11"]["trips_km"] == 80.0
        fakes.events = [_raw(9, 0, 10, 0, EVENT_A, day=12)]
        assert all(r["trips_km"] == 0 for r in (await coord._async_compute(NOW)).days)

    async def test_not_located_lines_are_sorted_and_capped_at_five(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [_raw(15, 0, 16, 0, "Nowhere Land"), _raw(9, 0, 10, 0, "Nowhere Land"),
                        _raw(10, 0, 11, 0, "Nowhere Land", day=7)]
        snap = await coord._async_compute(NOW)
        lines = [w for w in snap.warnings if w.startswith("Not located")]
        assert lines == ["Not located: Tue 06 Jan 09:00", "Not located: Tue 06 Jan 15:00",
                         "Not located: Wed 07 Jan 10:00"]
        fakes.events = [_raw(h, 0, h + 1, 0, "Nowhere Land") for h in range(8, 13)]
        lines = [w for w in (await coord._async_compute(NOW)).warnings if w.startswith("Not located")]
        assert len(lines) == 5 and not any("more" in w for w in lines)
        fakes.events = [_raw(h, 0, h + 1, 0, "Nowhere Land") for h in range(8, 14)]
        lines = [w for w in (await coord._async_compute(NOW)).warnings if w.startswith("Not located")]
        assert lines[-1] == "Not located: 1 more" and len(lines) == 6
        fakes.events = [_raw(h, 0, h + 1, 0, "Nowhere Land") for h in range(6, 14)]
        lines = [w for w in (await coord._async_compute(NOW)).warnings if w.startswith("Not located")]
        assert lines[-1] == "Not located: 3 more" and lines[0] == "Not located: Tue 06 Jan 06:00"

    async def test_all_day_events_are_counted_and_ignored(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = [{"start": "2026-01-06", "end": "2026-01-07", "summary": TITLE, "location": EVENT_A},
                        {"start": "2026-01-08", "end": "2026-01-09", "location": EVENT_A}]
        snap = await coord._async_compute(NOW)
        assert "2 all-day event(s) ignored." in snap.warnings and snap.km == 0.0
        assert fakes.waze_calls == []

    async def test_routine_km_is_a_trip_at_midnight(self, hass: HomeAssistant, seen):
        coord, fakes = await _make(hass)
        fakes.events = []
        _set_states(hass, **{"input_text.trip_planner_routine_km": "0;12;0;0;0;0;7"})
        snap = await coord._async_compute(NOW)
        days = seen[-1][0]
        assert days[0].trips == (trip_at(12.0, datetime(2026, 1, 6)),)
        assert days[1].trips == ()                                    # Wed: zero adds nothing
        assert days[-1].trips == (trip_at(7.0, datetime(2026, 1, 11)),)  # Sunday
        assert snap.km == 12.0 and not any("Routine" in w for w in snap.warnings)

    async def test_an_invalid_routine_adds_nothing_and_warns(self, hass: HomeAssistant, seen):
        coord, fakes = await _make(hass)
        fakes.events = []
        _set_states(hass, **{"input_text.trip_planner_routine_km": "1;2;3"})
        snap = await coord._async_compute(NOW)
        assert all(d.trips == () for d in seen[-1][0])
        assert "Routine km not available: none added." in snap.warnings

    async def test_a_plan_needs_an_ok_status_as_well_as_a_target(self):
        row = PlanResult(target=60.0, floor=40.0, credit=0.0, credit_kwh=0.0, per_day=(), status="error")
        assert not TripSnapshot(result=row).has_plan and TripSnapshot(result=row).target is None
        ok = PlanResult(target=60.0, floor=40.0, credit=0.0, credit_kwh=0.0, per_day=(), status=STATUS_OK)
        assert TripSnapshot(result=ok).has_plan and TripSnapshot(result=ok).target == 60.0
        none = PlanResult(target=None, floor=None, credit=0.0, credit_kwh=0.0, per_day=(), status=STATUS_OK)
        assert not TripSnapshot(result=none).has_plan and TripSnapshot().target is None


def trip_at(km: float, midnight: datetime):
    from custom_components.pv_excess_control.trip_planner import Trip
    return Trip(km, midnight, midnight)


# ------------------------------------------------------------------------------------ forecast and weather


def _set_forecast(hass: HomeAssistant, watts: dict[str, float]) -> None:
    hass.states.async_set(FORECAST, "5", {"watts": watts})


class TestForecast:
    async def test_hours_are_summed_per_local_hour(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_forecast(hass, {"2026-01-06T10:00:00+00:00": 6000, "2026-01-06T10:30:00+00:00": 2000,
                             "2026-01-06T11:00:00+00:00": 4000})
        assert coord._forecast_by_date() == {JAN6: {10: 8.0, 11: 4.0}}

    async def test_hours_follow_the_home_time_zone_across_midnight(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        await hass.config.async_set_time_zone("Europe/Berlin")
        _set_forecast(hass, {"2026-01-06T10:00:00+00:00": 6000, "2026-01-06T23:00:00+00:00": 3000})
        assert coord._forecast_by_date() == {JAN6: {11: 6.0}, date(2026, 1, 7): {0: 3.0}}

    async def test_negative_forecast_hour_is_left_out(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_forecast(hass, {"2026-01-06T10:00:00+00:00": -500, "2026-01-06T11:00:00+00:00": 4000})
        assert coord._forecast_by_date() == {JAN6: {11: 4.0}}

    async def test_negative_forecast_never_lowers_a_summed_hour(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_forecast(hass, {"2026-01-06T10:00:00+00:00": 5000, "2026-01-06T10:30:00+00:00": -2000})
        assert coord._forecast_by_date() == {JAN6: {10: 5.0}}

    @pytest.mark.parametrize("over", [
        {CONF_FORECAST_PROVIDER: "none"}, {CONF_FORECAST_SENSOR: ""}, {CONF_FORECAST_SENSOR: None},
        {CONF_FORECAST_SENSOR: "sensor.not_there"}])
    async def test_no_provider_no_entity_or_no_state_means_no_hours(self, hass: HomeAssistant, over):
        coord, _ = await _make(hass, **over)
        assert coord._forecast_by_date() == {}
        snap = await coord._async_compute(NOW)
        assert "No hourly solar forecast: no solar credit." in snap.warnings

    async def test_provider_none_wins_over_a_configured_entity(self, hass: HomeAssistant, monkeypatch):
        coord, _ = await _make(hass, **{CONF_FORECAST_PROVIDER: "none", CONF_FORECAST_SENSOR: FORECAST})
        _set_forecast(hass, {"2026-01-06T10:00:00+00:00": 6000})

        built = []

        def create(*args):
            built.append(args)
            raise RuntimeError("must not be reached")

        monkeypatch.setattr(trip_coordinator, "create_forecast_provider", create)
        assert coord._forecast_by_date() == {}
        assert built == []

    async def test_text_inputs_treat_unknown_unavailable_and_empty_as_missing(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        for state in ("unknown", "unavailable", ""):
            _set_states(hass, **{"input_text.trip_planner_routine_km": state})
            assert coord._text("input_text.trip_planner_routine_km") is None
        _set_states(hass, **{"input_text.trip_planner_routine_km": "0;12;0;0;0;0;7"})
        assert coord._text("input_text.trip_planner_routine_km") == "0;12;0;0;0;0;7"

    async def test_the_planners_own_warnings_reach_the_snapshot(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.events = []
        _set_states(hass, **{"input_text.trip_planner_routine_km": "0;1000;0;0;0;0;0"})
        snap = await coord._async_compute(NOW)
        assert "Tue: trips exceed the battery: plan a charging stop" in snap.warnings

    async def test_the_default_provider_is_none(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        data = {k: v for k, v in coord.config_entry.data.items() if k != CONF_FORECAST_PROVIDER}
        coord.config_entry = SimpleNamespace(data=data)
        assert coord._forecast_by_date() == {}

    async def test_a_provider_error_means_no_hours(self, hass: HomeAssistant, monkeypatch):
        coord, _ = await _make(hass)

        def boom(*_args):
            raise RuntimeError("bad data")

        monkeypatch.setattr(trip_coordinator, "create_forecast_provider", boom)
        assert coord._forecast_by_date() == {}

    async def test_the_provider_gets_the_configured_entity_and_its_state(self, hass: HomeAssistant, monkeypatch):
        coord, _ = await _make(hass)
        got = {}

        class Provider:
            def get_forecast(self, states):
                got.update(states)
                return SimpleNamespace(hourly_breakdown=[])

        def create(provider_type, entity):
            got["type"], got["entity"] = provider_type, entity
            return Provider()

        monkeypatch.setattr(trip_coordinator, "create_forecast_provider", create)
        coord._forecast_by_date()
        assert (got["type"], got["entity"]) == ("forecast_solar", FORECAST)
        assert got[FORECAST]["state"] == "5" and "watts" in got[FORECAST]["attributes"]

    async def test_the_missing_hour_warning_is_for_the_first_day_only(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        snap = await coord._async_compute(NOW)
        assert "No hourly solar forecast: no solar credit." not in snap.warnings
        _set_forecast(hass, {"2026-01-08T10:00:00+00:00": 6000})
        snap = await coord._async_compute(NOW)
        assert "No hourly solar forecast: no solar credit." in snap.warnings

    async def test_the_missing_hour_warning_is_not_added_on_top_of_a_no_credit_reason(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_forecast(hass, {"2026-01-08T10:00:00+00:00": 6000})
        _set_states(hass, **{"input_number.tesla_solar_limit_pct": None})
        snap = await coord._async_compute(NOW)
        assert "No hourly solar forecast: no solar credit." not in snap.warnings

    async def test_baseline_and_pool_failures_are_named(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_text.solar_advice_baseline_kw": "1,2", "input_select.tesla_pool_policy": None})
        snap = await coord._async_compute(NOW)
        assert "Baseline table invalid: no solar credit." in snap.warnings
        assert "Pool policy unavailable: no solar credit." in snap.warnings

    async def test_the_baseline_and_pool_entities_are_read(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_text.solar_advice_baseline_kw": ",".join(["1.5"] * 24)})
        await coord._async_compute(NOW)
        assert seen[-1][0][0].hourly_surplus_kwh[12] == pytest.approx(4.5)  # 6 kWh PV - 1.5 kWh house


class TestConditions:
    async def test_conditions_are_limited_to_the_horizon(self, hass: HomeAssistant):
        coord, fakes = await _make(hass)
        fakes.conditions = [
            {"datetime": "2026-01-07T00:00:00+00:00", "condition": "rainy"},
            {"datetime": "2026-01-09T00:00:00+00:00", "condition": "cloudy"},
            {"datetime": "2026-01-06T00:00:00+00:00", "condition": ""},
            {"datetime": "garbage", "condition": "sunny"},
            {"datetime": "2026-01-12T00:00:00+00:00", "condition": "snowy"}]
        got = await coord._async_conditions([JAN6, date(2026, 1, 7), date(2026, 1, 8), date(2026, 1, 9)])
        assert got == ({date(2026, 1, 7): "rainy", date(2026, 1, 9): "cloudy"}, True)

    async def test_without_a_weather_entity_there_are_no_conditions(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"weather.forecast_home": None})
        assert await coord._async_conditions([JAN6]) == ({}, False)
        snap = await coord._async_compute(NOW)
        assert "Weather forecast unavailable: no conditions." in snap.warnings

    async def test_a_failing_weather_service_gives_no_conditions(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.services.async_remove("weather", "get_forecasts")
        assert await coord._async_conditions([JAN6]) == ({}, False)

    async def test_the_condition_reaches_the_planner_for_its_day(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        await coord._async_compute(NOW)
        assert [d.condition for d in seen[-1][0]] == ["", "", "rainy", "", "", ""]
        assert seen[-1][0][2].date == date(2026, 1, 8)


def _warning(level: str, onset: str | None, expires: str | None, kind: str = "thunderstorm") -> dict:
    return {"level": level, "type": kind, "onset": onset, "expires": expires}


class TestWeatherWarning:
    async def test_the_toggle_off_skips_the_warning_completely(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_set("input_boolean.trip_planner_weather", "off")
        hass.states.async_set("sensor.weather_warning_level", "red", {"warnings": [_warning("red", None, None)]})
        warnings: list[str] = []
        assert coord._storm_warning(JAN6, warnings) is False and warnings == []
        hass.states.async_set("sensor.weather_warning_level", "garbage")
        assert coord._storm_warning(JAN6, warnings) is False and warnings == []

    @pytest.mark.parametrize("toggle", ["on", None])
    async def test_the_toggle_on_or_missing_reads_the_warning(self, hass: HomeAssistant, toggle):
        coord, _ = await _make(hass)
        if toggle:
            hass.states.async_set("input_boolean.trip_planner_weather", toggle)
        hass.states.async_set("sensor.weather_warning_level", "red", {"warnings": [_warning("red", None, None)]})
        warnings: list[str] = []
        assert coord._storm_warning(JAN6, warnings) is True
        assert warnings == ["Weather warning (red): no solar credit."]

    @pytest.mark.parametrize("state", [None, "unavailable", "unknown", "purple", ""])
    async def test_an_unreadable_level_means_no_credit(self, hass: HomeAssistant, state):
        coord, _ = await _make(hass)
        hass.states.async_remove("sensor.weather_warning_level")
        if state is not None:
            hass.states.async_set("sensor.weather_warning_level", state)
        warnings: list[str] = []
        assert coord._storm_warning(JAN6, warnings) is True
        assert warnings == ["Weather warning unavailable: no solar credit."]

    @pytest.mark.parametrize("level", ["none", "yellow", "orange", "red"])
    async def test_every_known_level_state_is_readable(self, hass: HomeAssistant, level):
        coord, _ = await _make(hass)
        hass.states.async_set("sensor.weather_warning_level", level)
        warnings: list[str] = []
        assert coord._storm_warning(JAN6, warnings) is False and warnings == []

    @pytest.mark.parametrize("attribute", ["warnings", "pending"])
    async def test_warnings_and_pending_entries_are_both_read(self, hass: HomeAssistant, attribute):
        coord, _ = await _make(hass)
        hass.states.async_set("sensor.weather_warning_level", "none",
                              {attribute: [_warning("orange", None, None, "wind")]})
        warnings: list[str] = []
        assert coord._storm_warning(JAN6, warnings) is True
        assert warnings == ["Weather warning (orange): no solar credit."]

    async def test_both_lists_are_combined(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_set("sensor.weather_warning_level", "none", {
            "warnings": [_warning("orange", None, None, "wind")], "pending": [_warning("red", None, None)]})
        warnings: list[str] = []
        assert coord._storm_warning(JAN6, warnings) is True
        assert warnings == ["Weather warning (red): no solar credit."]

    async def test_a_warning_that_is_not_a_list_is_ignored(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_set("sensor.weather_warning_level", "none", {"warnings": "red", "pending": {"a": 1}})
        assert coord._storm_warning(JAN6, []) is False

    async def test_a_yellow_warning_is_no_storm(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        hass.states.async_set("sensor.weather_warning_level", "yellow",
                              {"warnings": [_warning("yellow", None, None)]})
        assert coord._storm_warning(JAN6, []) is False

    @pytest.mark.parametrize("onset, expires, hit", [
        ("2026-01-05T20:00:00+02:00", "2026-01-06T01:00:00+02:00", False),  # over before midnight UTC
        ("2026-01-07T01:00:00+02:00", "2026-01-07T05:00:00+02:00", True),   # starts at 23:00 UTC on the day
        ("2026-01-06T01:00:00+02:00", "2026-01-06T03:00:00+02:00", True),
    ])
    async def test_onset_and_expiry_are_compared_in_home_time(self, hass: HomeAssistant, onset, expires, hit):
        coord, _ = await _make(hass)
        await hass.config.async_set_time_zone("UTC")
        hass.states.async_set("sensor.weather_warning_level", "orange",
                              {"warnings": [_warning("orange", onset, expires)]})
        assert coord._storm_warning(JAN6, []) is hit

    async def test_the_warning_is_asked_about_the_first_horizon_day(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        hass.states.async_set("sensor.weather_warning_level", "orange", {"warnings": [
            _warning("orange", "2026-01-06T05:00:00+00:00", "2026-01-06T20:00:00+00:00")]})
        await coord._async_compute(NOW)
        assert seen[-1][2].storm_warning_tomorrow is True
        hass.states.async_set("sensor.weather_warning_level", "orange", {"warnings": [
            _warning("orange", "2026-01-07T05:00:00+00:00", "2026-01-07T20:00:00+00:00")]})
        await coord._async_compute(NOW)
        assert seen[-1][2].storm_warning_tomorrow is False

    async def test_the_toggle_reaches_the_plan(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        hass.states.async_set("sensor.weather_warning_level", "red", {"warnings": [_warning("red", None, None)]})
        hass.states.async_set("input_boolean.trip_planner_weather", "off")
        await coord._async_compute(NOW)
        assert seen[-1][2].storm_warning_tomorrow is False
        hass.states.async_set("input_boolean.trip_planner_weather", "on")
        await coord._async_compute(NOW)
        assert seen[-1][2].storm_warning_tomorrow is True


class TestConcurrentTopUp:
    @pytest.mark.parametrize("state, expected", [("on", True), ("off", False), (None, False)])
    async def test_the_concurrent_top_up_helper_is_read(self, hass: HomeAssistant, seen, state, expected):
        coord, _ = await _make(hass)
        _set_states(hass, **{"input_select.k10_top_up_concurrent": state})
        await coord._async_compute(NOW)
        assert seen[-1][2].k10_top_up_concurrent is expected

    async def test_the_k10_capacity_comes_from_the_entry(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        await coord._async_compute(NOW)
        assert seen[-1][2].k10_capacity_kwh == 20.0
        assert seen[-1][2].battery_kwh == 75.0
        assert seen[-1][2].mode == "Charge at Night"


class TestCarAtPlanTime:
    """F14: the car limit (the writer's read rule) and whether the car is home and plugged in reach the planner."""

    @pytest.mark.parametrize("ble, fleet, expected", [
        ("80", "98", 80.0),           # BLE first
        ("50", "98", 50.0),           # 50 is a BLE reading
        ("49", "98", 98.0),           # below 50 the BLE value is not trusted
        ("unknown", "98", 98.0),      # car away: BLE unknown, the Fleet limit
        (None, "98", 98.0),
        ("abc", "70", 70.0),
        ("40", None, None),
        (None, "0", None),            # zero is not a limit
        ("unavailable", "unknown", None),
        (None, None, None),
    ])
    async def test_the_car_limit_is_read_like_the_writer(self, hass: HomeAssistant, seen, ble, fleet, expected):
        coord, _ = await _make(hass)
        _set_states(hass, **{"number.tesla_ble_charging_limit": ble, "number.tesla_charge_limit": fleet})
        await coord._async_compute(NOW)
        assert seen[-1][2].car_limit_pct == expected

    @pytest.mark.parametrize("home, plugged, expected", [
        ("on", "on", (True, True)),
        ("off", "off", (False, False)),
        ("on", "off", (True, False)),
        ("unknown", "unavailable", (None, None)),
        ("garbage", "on", (None, True)),  # a state that is neither on nor off makes no claim
        (None, None, (None, None)),
    ])
    async def test_home_and_plugged_are_read(self, hass: HomeAssistant, seen, home, plugged, expected):
        coord, _ = await _make(hass)
        _set_states(hass, **{"binary_sensor.tesla_home_best": home, "binary_sensor.tesla_plugged_best": plugged})
        await coord._async_compute(NOW)
        assert (seen[-1][2].car_home, seen[-1][2].car_plugged) == expected

    async def test_car_away_reaches_the_warnings_and_attributes(self, hass: HomeAssistant):
        from custom_components.pv_excess_control.sensor import TripNightTargetSensor

        coord, _ = await _make(hass)
        _set_states(hass, **{"binary_sensor.tesla_home_best": "off", "number.tesla_charge_limit": "98"})
        coord.data = await coord._async_compute(NOW)
        assert coord.data.result.per_day[0].grid_kwh > 0
        line = "car away at plan time: estimate assumes plug-in at 22:00 and the car limit at the goal"
        assert line in coord.data.warnings
        attrs = TripNightTargetSensor(coord).extra_state_attributes
        assert attrs["car_limit_pct"] is None
        assert attrs["estimate_0800_pct"] == round(coord.data.result.per_day[0].grid_to_pct, 1)
        assert line in attrs["warnings"]

    async def test_car_home_limit_below_a_goal_of_50_or_more_is_left_to_the_writer(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _set_states(hass, **{"binary_sensor.tesla_home_best": "on", "binary_sensor.tesla_plugged_best": "on",
                             "number.tesla_ble_charging_limit": "50", "sensor.tesla_ble_charge_level": "20"})
        snap = await coord._async_compute(NOW)
        assert snap.target > 50
        assert snap.result.car_limit_pct == snap.target
        assert not any(w.startswith("car limit") for w in snap.warnings)
