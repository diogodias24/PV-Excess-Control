"""Table-driven tests for the pure trip planner (synthetic data only: Place A / Place B, km, kWh, %).

Test battery: 50 kWh at 170 Wh/km, so 100 km = 17 kWh = 34 %. Dates: 2026-11-16 is a Monday.
"""
from __future__ import annotations

import ast
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from custom_components.pv_excess_control import trip_planner
from custom_components.pv_excess_control.trip_planner import (
    Day,
    Params,
    Trip,
    home_windows,
    horizon_dates,
    plan,
)

MON = date(2026, 11, 16)
TUE, WED, THU, FRI, SAT, SUN = (MON + timedelta(days=i) for i in range(1, 7))
NEXT_MON = MON + timedelta(days=7)


def at(day: date, hhmm: str) -> datetime:
    hour, minute = hhmm.split(":")
    return datetime.combine(day, time(int(hour), int(minute)))


def trip(day: date, start: str, end: str, km: float, travel: float = 0.0, end_day: date | None = None) -> Trip:
    return Trip(km=km, start=at(day, start), end=at(end_day or day, end), travel_min=travel)


def flat(kwh_per_hour: float, first: int, last: int) -> list[float]:
    """Hourly surplus: ``kwh_per_hour`` for hours first..last inclusive, 0 otherwise."""
    return [kwh_per_hour if first <= h <= last else 0.0 for h in range(24)]


def make_params(today: date = MON, **kw) -> Params:
    base = dict(battery_kwh=50.0, charge_kw=11.0)
    base.update(kw)
    return Params(today=today, **base)


def day(d: date, trips=(), surplus=None, condition="") -> Day:
    return Day(date=d, trips=tuple(trips), hourly_surplus_kwh=surplus, condition=condition)


def run(days, today=MON, soc=60.0, **kw):
    return plan(days, soc, make_params(today, **kw))


def test_module_has_no_homeassistant_imports():
    tree = ast.parse(Path(trip_planner.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("homeassistant") for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith(("homeassistant", "."))


# ----------------------------------------------------------------------------------- the target rule

# name, today, days, kwargs, target, floor, credit_pct
TARGET_CASES = [
    ("no_trips_no_forecast", MON, [], {}, 80, 30, 0),
    ("cloudy_day_rounds_up_to_solar_limit", MON, [day(TUE, surplus=flat(0.2, 9, 15))], {}, 80, 30, 1.4),
    ("sunny_no_trips_at_home_is_floor", THU, [day(FRI, surplus=flat(16, 9, 16))], {}, 30, 30, 50),
    ("sunny_wed_afternoon_at_home_is_floor", TUE,
     [day(WED, [trip(WED, "09:00", "13:00", 20, 20)], flat(16, 9, 16))], {}, 35, 35, 48.2),
    ("sunny_but_at_work_all_day", TUE,
     [day(WED, [trip(WED, "07:00", "18:00", 20, 30)], flat(16, 9, 17))], {}, 80, 35, 0),
    ("no_forecast_gives_no_credit", MON, [day(TUE)], {}, 80, 30, 0),
    ("trips_raise_the_floor", MON, [day(TUE, [trip(TUE, "08:00", "18:00", 100)])], {}, 80, 60, 0),
    ("min_target_override", MON, [], {"min_target_pct": 40.0}, 80, 40, 0),
    ("margin_override", MON, [day(TUE, [trip(TUE, "08:00", "18:00", 100)])], {"surplus_margin_pct": 10.0}, 80, 45, 0),
    ("solar_limit_is_a_parameter", MON, [], {"solar_limit_pct": 70.0}, 70, 30, 0),
    ("solar_limit_param_with_credit", MON, [day(TUE, surplus=flat(4, 9, 16))], {"solar_limit_pct": 70.0}, 40, 30, 32),
    # caps and clamps
    ("floor_above_90_clamps_target", MON, [day(TUE, [trip(TUE, "08:00", "18:00", 300)])],
     {"night_cap_pct": 90.0}, 90, 90, 0),
    ("floor_exactly_90_no_clamp", MON, [day(TUE, [trip(TUE, "08:00", "18:00", 650)])],
     {"battery_kwh": 100.0, "wh_per_km": 100.0, "night_cap_pct": 90.0}, 90, 90, 0),
    ("charger_cap_binds", MON, [day(TUE, surplus=flat(20, 9, 11))], {"charge_kw": 2.0}, 70, 30, 12),
    ("charger_cap_not_binding_room_cap_binds", MON, [day(TUE, surplus=flat(20, 9, 11))], {}, 30, 30, 50),
    ("haircut_halves_the_surplus", MON, [day(TUE, surplus=flat(4, 9, 11))], {}, 70, 30, 12),
    ("haircut_one_takes_all", MON, [day(TUE, surplus=flat(4, 9, 11))], {"haircut": 1.0}, 60, 30, 24),
    ("negative_surplus_hours_are_ignored", MON, [day(TUE, surplus=[-5.0] * 24)], {}, 80, 30, 0),
    ("short_surplus_list_ok", MON, [day(TUE, surplus=[0.0] * 9 + [4.0, 4.0])], {}, 75, 30, 8),
    # K10 refill
    ("k10_refill_reduces_credit", MON, [day(TUE, surplus=flat(4, 9, 16))],
     {"k10_target_0800_pct": 50.0, "k10_capacity_kwh": 10.0}, 55, 30, 27),
    ("k10_refill_zero_when_full", MON, [day(TUE, surplus=flat(4, 9, 16))],
     {"k10_target_0800_pct": 100.0, "k10_capacity_kwh": 10.0}, 50, 30, 32),
    ("k10_refill_eats_the_whole_day", MON, [day(TUE, surplus=flat(4, 9, 11))],
     {"k10_target_0800_pct": 0.0, "k10_capacity_kwh": 40.0}, 80, 30, 0),
    ("k10_refill_taken_from_first_hours_even_when_car_away", MON,
     [day(TUE, [trip(TUE, "09:00", "11:00", 0)], flat(4, 9, 16))],
     {"k10_target_0800_pct": 50.0, "k10_capacity_kwh": 10.0}, 60, 30, 24),
    # storm
    ("storm_active_no_credit", MON, [day(TUE, surplus=flat(16, 9, 16))], {"storm_active": True}, 80, 30, 0),
    ("storm_warning_tomorrow_no_credit", MON, [day(TUE, surplus=flat(16, 9, 16))],
     {"storm_warning_tomorrow": True}, 80, 30, 0),
    # battery assist share
    ("assist_off_ignores_share", MON, [day(TUE, surplus=flat(4, 9, 16))],
     {"haircut": 1.0, "battery_assist_max_share_pct": 30.0}, 30, 30, 50),
    ("assist_on_caps_credit_at_share", MON, [day(TUE, surplus=flat(4, 9, 16))],
     {"haircut": 1.0, "battery_assist_on": True, "battery_assist_max_share_pct": 30.0}, 65, 30, 19.2),
    ("assist_on_share_above_haircut_does_not_bind", MON, [day(TUE, surplus=flat(4, 9, 11))],
     {"battery_assist_on": True, "battery_assist_max_share_pct": 80.0}, 70, 30, 12),
]


@pytest.mark.parametrize("name,today,days,kw,target,floor,credit", TARGET_CASES, ids=[c[0] for c in TARGET_CASES])
def test_target_floor_credit(name, today, days, kw, target, floor, credit):
    result = run(days, today=today, **kw)
    assert result.status == "ok"
    assert result.target == target
    assert result.floor == floor
    assert result.credit == pytest.approx(credit, abs=0.05)
    assert result.credit_kwh == pytest.approx(credit / 100 * make_params(today, **kw).battery_kwh, abs=0.05)


def test_credit_kwh_values():
    result = run([day(TUE, surplus=flat(4, 9, 16))], k10_target_0800_pct=50.0, k10_capacity_kwh=10.0)
    assert result.credit_kwh == pytest.approx(13.5)
    # the car starts at 60 % and the limit is 80 %: the row can take 10 kWh of the 13.5 kWh credit
    assert result.per_day[0].solar_kwh == pytest.approx(10.0)


def test_target_never_below_floor_and_floor_never_above_target():
    for kw in ({}, {"charge_kw": 2.0}, {"haircut": 1.0}):
        result = run([day(TUE, [trip(TUE, "08:00", "18:00", 100)], flat(16, 9, 16))], **kw)
        assert result.floor <= result.target <= 90


def test_soc_does_not_change_the_target():
    days = [day(TUE, surplus=flat(4, 9, 11))]
    assert run(days, soc=10.0).target == run(days, soc=95.0).target == 70


# ----------------------------------------------------------------------------------- look-ahead

# name, today, days, kwargs, target
LOOKAHEAD_CASES = [
    ("300_km_saturday_raises_thursday", THU,
     [day(FRI, surplus=flat(16, 9, 16)), day(SAT, [trip(SAT, "08:00", "18:00", 300)])], {}, 50),
    ("same_without_the_trip", THU, [day(FRI, surplus=flat(16, 9, 16))], {}, 30),
    ("150_km_saturday_raises_a_little", THU,
     [day(FRI, surplus=flat(16, 9, 16)), day(SAT, [trip(SAT, "08:00", "18:00", 150)])], {}, 40),
    ("bigger_night_gain_needs_no_raise", THU,
     [day(FRI, surplus=flat(16, 9, 16)), day(SAT, [trip(SAT, "08:00", "18:00", 150)])],
     {"night_gain_pct": 60.0}, 30),
    ("smaller_night_gain_raises_more", THU,
     [day(FRI, surplus=flat(16, 9, 16)), day(SAT, [trip(SAT, "08:00", "18:00", 150)])],
     {"night_gain_pct": 20.0}, 60),
    ("sunday_trip_two_nights_out_covered_by_two_nights", THU,
     [day(FRI, surplus=flat(16, 9, 16)), day(SUN, [trip(SUN, "08:00", "18:00", 300)])], {}, 30),
    ("sunday_trip_two_nights_out_small_night_gain", THU,
     [day(FRI, surplus=flat(16, 9, 16)), day(SUN, [trip(SUN, "08:00", "18:00", 300)])],
     {"night_gain_pct": 20.0}, 50),
    ("tomorrow_trip_plus_saturday_trip", THU,
     [day(FRI, [trip(FRI, "08:00", "09:00", 100)], flat(16, 9, 16)),
      day(SAT, [trip(SAT, "08:00", "18:00", 150)])], {}, 70),
    ("later_days_with_no_trips_change_nothing", MON,
     [day(TUE, surplus=flat(16, 9, 16))], {}, 30),
    ("target_still_capped_at_90", THU,
     [day(FRI, [trip(FRI, "08:00", "09:00", 300)], flat(16, 9, 16)), day(SAT, [trip(SAT, "08:00", "18:00", 300)])],
     {"night_cap_pct": 90.0}, 90),
]


@pytest.mark.parametrize("name,today,days,kw,target", LOOKAHEAD_CASES, ids=[c[0] for c in LOOKAHEAD_CASES])
def test_lookahead(name, today, days, kw, target):
    assert run(days, today=today, **kw).target == target


def test_trips_today_and_beyond_the_horizon_do_not_count():
    days = [
        day(MON, [trip(MON, "08:00", "18:00", 300)]),
        day(TUE, surplus=flat(16, 9, 16)),
        day(NEXT_MON, [trip(NEXT_MON, "08:00", "18:00", 600)]),
    ]
    result = run(days)
    assert result.target == 30
    assert result.warnings == ()
    assert [s.date for s in result.per_day][-1] == SUN.isoformat()


# ----------------------------------------------------------------------------------- horizon

HORIZON_CASES = [
    (MON, 6, SUN), (TUE, 5, SUN), (WED, 4, SUN), (THU, 3, SUN), (FRI, 2, SUN),
    (SAT, 2, NEXT_MON), (SUN, 7, SUN + timedelta(days=7)),
]


@pytest.mark.parametrize("today,count,last", HORIZON_CASES, ids=[c[0].strftime("%a") for c in HORIZON_CASES])
def test_horizon_length_per_weekday(today, count, last):
    dates = horizon_dates(today)
    assert len(dates) == count
    assert dates[0] == today + timedelta(days=1)
    assert dates[-1] == last
    assert [s.date for s in run([], today=today).per_day] == [d.isoformat() for d in dates]


@pytest.mark.parametrize("today,min_days,count", [
    (THU, 5, 5), (MON, 2, 6), (MON, 8, 8), (FRI, 1, 2), (SAT, 1, 1), (SAT, 3, 3), (SUN, 2, 7),
])
def test_horizon_min_days_override(today, min_days, count):
    assert len(horizon_dates(today, min_days)) == count
    assert len(run([], today=today, horizon_min_days=min_days).per_day) == count


def test_horizon_default_min_days_is_two():
    assert len(run([], today=SAT).per_day) == 2
    assert Params(today=SAT).horizon_min_days == 2


# ----------------------------------------------------------------------------------- warnings

def test_trips_beyond_90_warn_with_charging_stop():
    result = run([day(TUE, [trip(TUE, "08:00", "18:00", 300)])], night_cap_pct=90.0)
    assert result.warnings == ("Tue: trips exceed the battery: plan a charging stop",)
    assert result.target == 90


def test_warning_threshold_is_trips_plus_margin_over_90():
    exact = run([day(TUE, [trip(TUE, "08:00", "18:00", 650)])], battery_kwh=100.0, wh_per_km=100.0, night_cap_pct=90.0)
    over = run([day(TUE, [trip(TUE, "08:00", "18:00", 660)])], battery_kwh=100.0, wh_per_km=100.0, night_cap_pct=90.0)
    assert exact.warnings == ()
    assert over.warnings == ("Tue: trips exceed the battery: plan a charging stop",)


def test_later_day_beyond_90_warns_with_its_weekday():
    result = run([day(SAT, [trip(SAT, "08:00", "18:00", 300)])], today=THU)
    assert result.warnings == ("Sat: trips exceed the battery: plan a charging stop",)


def test_two_days_beyond_90_warn_in_date_order():
    result = run([day(SAT, [trip(SAT, "08:00", "18:00", 300)]), day(FRI, [trip(FRI, "08:00", "18:00", 300)])],
                 today=THU, night_cap_pct=90.0)
    assert result.warnings == (
        "Fri: trips exceed the battery: plan a charging stop",
        "Sat: trips exceed the battery: plan a charging stop",
    )


# Test battery 50 kWh, night gain 40 % per 10 h: 4 % per hour, so 22:00-08:00 delivers 40 points.
# name, soc, kwargs, warns
FINISH_CASES = [
    ("soc_20_stops_at_0800_short", 20.0, {}, True),
    ("soc_39_stops_one_point_short", 39.0, {}, True),
    ("soc_40_reaches_goal_exactly_at_0800", 40.0, {}, False),
    ("soc_46_finishes_before_0800", 46.0, {}, False),
    ("soc_at_target_no_charge", 80.0, {}, False),
    ("soc_above_target_no_charge", 95.0, {}, False),
    ("k10_concurrent_setting_is_not_read", 20.0, {"k10_top_up_concurrent": True}, True),
    ("k10_top_up_time_is_not_read", 40.0, {"k10_top_up_time": time(5, 0)}, False),
    ("later_start_cuts_the_window", 40.0, {"charge_start": time(23, 0)}, True),
    ("later_start_still_enough", 50.0, {"charge_start": time(23, 0)}, False),
    ("earlier_start_finishes_in_time", 38.0, {"charge_start": time(21, 0)}, False),
    ("start_after_midnight_is_next_day", 70.0, {"charge_start": time(1, 0)}, False),
    ("start_after_midnight_short_window", 50.0, {"charge_start": time(1, 0)}, True),
    ("faster_night_gain_in_time", 20.0, {"night_gain_pct": 80.0}, False),
    ("night_end_0700_reaches_goal", 44.0, {"night_end": time(7, 0)}, False),
    ("night_end_0700_one_point_short", 43.0, {"night_end": time(7, 0)}, True),
    ("night_end_0600_short", 46.0, {"night_end": time(6, 0)}, True),
    ("night_end_0600_in_time", 56.0, {"night_end": time(6, 0)}, False),
    ("night_end_21h_is_the_next_evening", 20.0, {"night_end": time(21, 0)}, False),
]


@pytest.mark.parametrize("name,soc,kw,warns", FINISH_CASES, ids=[c[0] for c in FINISH_CASES])
def test_car_stop_warning(name, soc, kw, warns):
    result = run([], soc=soc, **kw)
    assert result.target == 80
    assert any(w.startswith("car stops at ") for w in result.warnings) is warns
    assert len(result.warnings) == int(warns)
    assert not any("K10" in w for w in result.warnings)


# name, soc, night_end, warning text, grid_kwh, grid_end
STOP_CASES = [
    ("0800", 20.0, time(8, 0), "car stops at 08:00: up to about 60%, goal 80%", 20.0, "2026-11-17T08:00"),
    ("0700", 20.0, time(7, 0), "car stops at 07:00: up to about 56%, goal 80%", 18.0, "2026-11-17T07:00"),
    ("0600", 20.0, time(6, 0), "car stops at 06:00: up to about 52%, goal 80%", 16.0, "2026-11-17T06:00"),
    ("0615", 20.0, time(6, 15), "car stops at 06:15: up to about 53%, goal 80%", 16.5, "2026-11-17T06:15"),
]


@pytest.mark.parametrize("name,soc,night_end,text,grid_kwh,grid_end", STOP_CASES, ids=[c[0] for c in STOP_CASES])
def test_grid_window_ends_at_night_end(name, soc, night_end, text, grid_kwh, grid_end):
    result = run([], soc=soc, night_end=night_end)
    row = result.per_day[0]
    assert result.target == 80
    assert result.warnings == (text,)
    assert (row.grid_kwh, row.grid_start, row.grid_end) == (pytest.approx(grid_kwh), "2026-11-16T22:00", grid_end)
    assert row.grid_to_pct == pytest.approx(soc + grid_kwh * 2)
    assert result.finish == datetime.fromisoformat(grid_end)


def test_missing_night_end_falls_back_to_0800_and_is_flagged():
    flag = "night end not set: the car window is taken to end at 08:00"
    capped = run([], soc=20.0, night_end=None)
    assert capped.warnings == ("car stops at 08:00: up to about 60%, goal 80%", flag)
    assert capped.per_day[0].grid_end == "2026-11-17T08:00"
    assert run([], soc=50.0, night_end=None).warnings == (flag,)
    assert run([], soc=20.0).per_day == capped.per_day


def test_night_end_is_the_default_0800():
    assert Params(today=MON).night_end == time(8, 0)


def test_finish_time_value():
    assert run([], soc=50.0).finish == datetime(2026, 11, 16, 22, 0) + timedelta(hours=7.5)
    assert run([], soc=95.0).finish is None
    assert run([], soc=70.0, charge_start=time(1, 0)).finish == datetime(2026, 11, 17, 1, 0) + timedelta(hours=2.5)
    assert run([], soc=50.0, charge_start=time(1, 0)).finish == datetime(2026, 11, 17, 8, 0)


def test_zero_night_gain_gives_no_finish_estimate_and_no_cap():
    result = run([], soc=20.0, night_gain_pct=0.0)
    assert result.finish is None
    assert result.warnings == ()
    assert result.per_day[0].grid_kwh == pytest.approx(30.0)


def test_night_end_is_the_first_one_after_the_start():
    row = run([], soc=20.0, night_end=time(21, 0)).per_day[0]
    assert row.grid_end == "2026-11-17T13:00"
    row = run([], soc=70.0, charge_start=time(11, 59)).per_day[0]
    assert (row.grid_start, row.grid_end) == ("2026-11-17T11:59", "2026-11-17T14:29")


def test_capped_night_feeds_the_look_ahead():
    days = [day(FRI, [trip(FRI, "08:00", "18:00", 100)]), day(SAT, [trip(SAT, "08:00", "18:00", 130)])]
    # Saturday needs 69.2 in the morning: a later night adds 40 points by 08:00, 32 by 06:00, 24 by 04:00,
    # so tonight's target has to cover the difference: ceil(29.2 + 34), ceil(37.2 + 34), ceil(45.2 + 34)
    targets = {}
    for night_end in (time(8, 0), time(6, 0), time(4, 0)):
        targets[night_end] = run(days, today=THU, soc=30.0, night_end=night_end, solar_limit_pct=50.0).target
    assert targets == {time(8, 0): 65.0, time(6, 0): 75.0, time(4, 0): 80.0}


def test_capped_night_row_shows_what_is_delivered():
    days = [day(FRI, [trip(FRI, "08:00", "18:00", 100)]), day(SAT, [trip(SAT, "08:00", "18:00", 130)])]
    result = run(days, today=THU, soc=30.0, night_end=time(6, 0), solar_limit_pct=50.0)
    fri, sat = result.per_day[:2]
    assert result.target == 75
    assert (fri.grid_to_pct, fri.grid_end) == (pytest.approx(62.0), "2026-11-20T06:00")
    assert fri.grid_kwh == pytest.approx(16.0)
    assert result.warnings == ("car stops at 06:00: up to about 62%, goal 75%",)
    assert (sat.soc_morning, sat.grid_to_pct) == (pytest.approx(28.0), pytest.approx(60.0))
    assert_rows_add_up(result, 30.0)


def test_later_night_is_cut_by_the_same_window():
    days = [day(FRI, [trip(FRI, "08:00", "18:00", 100)]), day(SAT, [trip(SAT, "08:00", "18:00", 100)])]
    row = run(days, today=THU, soc=30.0, night_end=time(4, 0)).per_day[1]
    assert (row.grid_start, row.grid_end) == ("2026-11-20T22:00", "2026-11-21T04:00")
    assert row.grid_kwh == pytest.approx(12.0)


def test_warnings_combine():
    result = run([day(TUE, [trip(TUE, "08:00", "18:00", 300)])], soc=20.0, night_cap_pct=90.0)
    assert result.warnings == (
        "Tue: trips exceed the battery: plan a charging stop",
        "car stops at 08:00: up to about 60%, goal 90%",
    )


# ----------------------------------------------------------------------------------- mode

@pytest.mark.parametrize("mode", ["Solar Only", "Manual", "Off", "", "charge at night"])
def test_mode_not_night_charging_writes_nothing(mode):
    result = run([day(TUE, [trip(TUE, "08:00", "18:00", 100)])], mode=mode)
    assert result.status == "no_night_charge"
    assert result.target is None
    assert result.floor is None
    assert result.credit == 0
    assert result.warnings == ()


@pytest.mark.parametrize("mode", ["Charge at Night", "Solar + Night Buffer"])
def test_night_modes_plan(mode):
    result = run([], mode=mode)
    assert result.status == "ok"
    assert result.target == 80


# ----------------------------------------------------------------------------------- home windows

def test_home_windows_widened_by_travel_time():
    away = [(at(WED, "09:00") - timedelta(minutes=30), at(WED, "13:00") + timedelta(minutes=30))]
    assert home_windows(WED, away) == [(at(WED, "00:00"), at(WED, "08:30")), (at(WED, "13:30"), at(THU, "00:00"))]


def test_home_windows_no_events_is_the_whole_day():
    assert home_windows(WED, []) == [(at(WED, "00:00"), at(THU, "00:00"))]


def test_home_windows_event_covering_the_day_leaves_nothing():
    assert home_windows(WED, [(at(TUE, "20:00"), at(THU, "06:00"))]) == []


def test_home_windows_ignores_other_days():
    away = [(at(TUE, "09:00"), at(TUE, "10:00")), (at(THU, "09:00"), at(THU, "10:00"))]
    assert home_windows(WED, away) == [(at(WED, "00:00"), at(THU, "00:00"))]


def test_overlapping_events_merge_into_one_absence():
    days = [day(WED, [trip(WED, "09:00", "10:00", 10, 20), trip(WED, "10:30", "12:00", 10, 20)],
                flat(4, 9, 16))]
    # away 08:40-12:20 -> home hours 12:20-17:00 = 40 min of hour 12 and 4 hours 13..16
    result = run(days, today=TUE)
    assert result.credit_kwh == pytest.approx(2.0 * (40 / 60 + 4))


def test_unsorted_trips_are_handled():
    days = [day(WED, [trip(WED, "13:00", "14:00", 10), trip(WED, "09:00", "10:00", 10)], flat(4, 9, 16))]
    # away 09-10 and 13-14 -> home hours 10,11,12,14,15,16 = 6 hours
    assert run(days, today=TUE).credit_kwh == pytest.approx(2.0 * 6)


TRAVEL_CASES = [(0, 12.0), (30, 10.0), (60, 8.0)]


@pytest.mark.parametrize("travel,credit_kwh", TRAVEL_CASES)
def test_travel_time_shrinks_the_home_window_and_the_credit(travel, credit_kwh):
    days = [day(WED, [trip(WED, "09:00", "13:00", 20, travel)], flat(4, 7, 16))]
    # surplus hours 7..16 at 2 kWh after the haircut; away (09:00 - travel) .. (13:00 + travel)
    assert run(days, today=TUE).credit_kwh == pytest.approx(credit_kwh)


def test_overnight_event_spans_midnight():
    overnight = trip(TUE, "22:00", "06:00", 100, 30, end_day=WED)
    days = [day(TUE, [overnight], flat(1, 9, 16)), day(WED, surplus=flat(4, 5, 8))]
    result = run(days, today=MON, solar_limit_pct=100.0)
    tue, wed = result.per_day[0], result.per_day[1]
    # the trip's km count on the day it starts, never twice
    assert (tue.trips_km, wed.trips_km) == (100, 0)
    # Tuesday is home until 21:30, so all its sun counts: 8 hours x 0.5 kWh
    assert tue.solar_kwh == pytest.approx(4.0)
    # Wednesday is away until 06:30: hour 5 does not count, hour 6 counts half, hours 7 and 8 fully
    assert wed.solar_kwh == pytest.approx(2.0 * 2.5)


def test_event_from_today_running_into_tomorrow_morning_delays_the_home_window():
    days = [
        day(MON, [trip(MON, "22:00", "07:00", 300, 0, end_day=TUE)]),
        day(TUE, surplus=flat(4, 5, 9)),
    ]
    result = run(days, today=MON)
    assert result.per_day[0].trips_km == 0
    # away until 07:00: hours 7,8,9 count (2 kWh each), hours 5,6 do not
    assert result.credit_kwh == pytest.approx(6.0)
    # only the hour from 07:00 to 08:00 is left for the night charge
    assert result.warnings == ("car stops at 08:00: up to about 64%, goal 70%",)
    assert result.per_day[0].grid_start == "2026-11-17T07:00"


# ----------------------------------------------------------------------------------- per-day summary

def test_per_day_summary_has_numbers_and_short_labels():
    days = [
        day(TUE, [trip(TUE, "09:00", "12:00", 100, 0), trip(TUE, "13:00", "14:00", 50, 0)],
            flat(4, 9, 16), condition="sunny"),
        day(WED, condition="cloudy"),
    ]
    result = run(days)
    tue, wed = result.per_day[0], result.per_day[1]
    assert (tue.weekday, tue.trips_km, tue.condition) == ("Tue", 150, "sunny")
    assert tue.trips_kwh == pytest.approx(25.5)
    assert tue.car_home is True
    assert (wed.weekday, wed.trips_km, wed.trips_kwh, wed.condition, wed.car_home, wed.solar_kwh) == (
        "Wed", 0, 0, "cloudy", True, 0)
    assert result.per_day[2].condition == ""


CAR_HOME_CASES = [
    ("no_trips", [], True),
    ("away_all_day", [("07:00", "19:00")], False),
    ("away_until_15", [("08:00", "15:00")], True),
    ("away_until_1501", [("08:00", "15:01")], False),
    ("away_from_11", [("11:00", "20:00")], True),
    ("away_from_1059", [("10:59", "20:00")], False),
    ("home_only_in_the_morning", [("08:00", "17:00")], False),
    ("two_short_trips", [("08:00", "11:00"), ("12:00", "20:00")], True),
]


@pytest.mark.parametrize("name,spans,home", CAR_HOME_CASES, ids=[c[0] for c in CAR_HOME_CASES])
def test_car_home_flag(name, spans, home):
    trips = [trip(TUE, s, e, 10) for s, e in spans]
    assert run([day(TUE, trips)]).per_day[0].car_home is home


def test_per_day_credit_uses_the_cap():
    result = run([day(TUE, surplus=flat(16, 9, 16))], soc=30.0)
    assert result.per_day[0].solar_kwh == pytest.approx(25.0)


def test_day_without_calendar_entry_is_an_empty_day():
    result = run([day(THU, [trip(THU, "08:00", "18:00", 100)])])
    assert [s.trips_km for s in result.per_day] == [0, 0, 100, 0, 0, 0]


def test_result_is_immutable_and_plan_does_not_mutate_inputs():
    days = [day(TUE, [trip(TUE, "08:00", "18:00", 100)], flat(4, 9, 16))]
    before = replace(days[0])
    result = run(days)
    assert days[0] == before
    with pytest.raises(Exception):
        result.target = 1  # type: ignore[misc]


# ----------------------------------------------------------------------------------- edges found by mutation testing

def test_nested_events_do_not_reopen_the_home_window():
    away = [(at(WED, "09:00"), at(WED, "15:00")), (at(WED, "10:00"), at(WED, "11:00"))]
    assert home_windows(WED, away) == [(at(WED, "00:00"), at(WED, "09:00")), (at(WED, "15:00"), at(THU, "00:00"))]


def test_event_starting_at_midnight_leaves_no_empty_window():
    assert home_windows(WED, [(at(WED, "00:00"), at(WED, "08:00"))]) == [(at(WED, "08:00"), at(THU, "00:00"))]


def test_event_ending_at_midnight_leaves_no_empty_window():
    assert home_windows(WED, [(at(WED, "20:00"), at(THU, "00:00"))]) == [(at(WED, "00:00"), at(WED, "20:00"))]


def test_event_starting_at_next_midnight_does_not_touch_the_day():
    assert home_windows(WED, [(at(THU, "00:00"), at(THU, "05:00"))]) == [(at(WED, "00:00"), at(THU, "00:00"))]


def test_rounding_step_zero_means_no_rounding():
    result = run([day(TUE, [trip(TUE, "08:00", "18:00", 100)])], round_step_pct=0.0, solar_limit_pct=77.5)
    assert (result.target, result.floor) == (77.5, 59.0)


def test_float_noise_does_not_bump_the_target_a_step():
    assert run([], solar_limit_pct=30.0, min_target_pct=30.0 + 1e-12).floor == 30


def test_rounding_goes_up_never_to_nearest():
    assert run([day(TUE, [trip(TUE, "08:00", "18:00", 100)])], surplus_margin_pct=21.2).floor == 60  # 55.2 -> 60
    assert run([day(TUE, [trip(TUE, "08:00", "18:00", 100)])], surplus_margin_pct=21.0).floor == 55  # 55.0 -> 55


def test_zero_battery_capacity_does_not_crash():
    result = run([day(TUE, [trip(TUE, "08:00", "18:00", 100)], flat(4, 9, 16))], battery_kwh=0.0)
    assert (result.target, result.floor, result.credit) == (80, 30, 0)


def test_k10_target_above_100_or_negative_capacity_means_no_refill():
    days = [day(TUE, surplus=flat(4, 9, 16))]
    assert run(days, k10_target_0800_pct=120.0, k10_capacity_kwh=10.0).credit_kwh == pytest.approx(16.0)
    assert run(days, k10_target_0800_pct=50.0, k10_capacity_kwh=-10.0).credit_kwh == pytest.approx(16.0)


def test_floor_above_solar_limit_leaves_no_room_for_credit():
    result = run([day(TUE, [trip(TUE, "08:00", "09:00", 600)], flat(16, 9, 16))],
                 battery_kwh=100.0, wh_per_km=100.0, night_cap_pct=90.0)
    assert (result.target, result.floor, result.credit, result.credit_kwh) == (85, 85, 0, 0)


def test_only_the_first_24_hours_of_the_surplus_list_count():
    hours = flat(4, 22, 23) + [4.0] * 5
    assert run([day(TUE, surplus=hours)]).credit_kwh == pytest.approx(4.0)
    assert run([day(TUE, surplus=flat(4, 23, 23))]).credit_kwh == pytest.approx(2.0)


def test_charge_start_before_noon_is_the_next_day():
    assert run([], soc=70.0, charge_start=time(1, 0)).finish == datetime(2026, 11, 17, 1, 0) + timedelta(hours=2.5)
    assert run([], soc=50.0, charge_start=time(12, 0)).finish == datetime(2026, 11, 16, 12, 0) + timedelta(hours=7.5)
    assert run([], soc=70.0, charge_start=time(11, 59)).finish == datetime(2026, 11, 17, 11, 59) + timedelta(hours=2.5)


def test_no_night_charge_result_is_empty():
    result = run([day(TUE, surplus=flat(4, 9, 16))], mode="Manual")
    assert (result.credit_kwh, result.per_day, result.finish) == (0, (), None)


def test_per_day_labels_and_values():
    result = run([day(TUE, [trip(TUE, "09:00", "10:00", 100)], flat(4, 11, 16), condition="sunny")])
    summary = result.per_day[0]
    assert (summary.date, summary.weekday, summary.trips_km, summary.condition) == (
        TUE.isoformat(), "Tue", 100, "sunny")
    assert summary.trips_kwh == pytest.approx(17.0)
    assert result.credit_kwh == pytest.approx(10.5)
    assert summary.solar_kwh == pytest.approx(10.0)  # 60 % -> the 80 % limit is 10 kWh


def test_storm_only_zeroes_tomorrow():
    days = [day(TUE), day(WED, surplus=flat(4, 9, 16))]
    rows = run(days, storm_active=True, battery_kwh=100.0, solar_limit_pct=100.0, night_cap_pct=90.0).per_day
    assert rows[0].solar_kwh == 0.0
    assert rows[1].solar_kwh == pytest.approx(10.0)  # 16 kWh of surplus, the room from 90 % to 100 % is 10


# ----------------------------------------------------------------------------------- per-day calculation rows

def pct(kwh: float, battery_kwh: float = 50.0) -> float:
    return kwh * 100 / battery_kwh


def assert_rows_add_up(result, soc: float, battery_kwh: float = 50.0, limit: float = 80.0) -> None:
    """The owner's check: soc_morning + grid -> grid_to_pct, grid_to_pct + solar -> solar_to_pct, - trips -> evening."""
    assert result.per_day
    carried = soc
    for row in result.per_day:
        assert row.soc_morning == pytest.approx(carried, abs=0.05)
        assert row.soc_morning + pct(row.grid_kwh, battery_kwh) == pytest.approx(row.grid_to_pct, abs=0.05)
        assert row.grid_to_pct + pct(row.solar_kwh, battery_kwh) == pytest.approx(row.solar_to_pct, abs=0.05)
        assert row.solar_to_pct - pct(row.trips_kwh, battery_kwh) == pytest.approx(row.soc_evening, abs=0.05)
        assert row.grid_kwh >= 0 and row.solar_kwh >= 0
        assert row.solar_to_pct <= max(limit, row.grid_to_pct) + 0.05
        carried = max(row.soc_evening, 0.0)


# name, today, soc, days, kwargs
ROW_CASES = [
    ("no_trips_no_forecast", MON, 60.0, [], {}),
    ("no_trips_cloudy", MON, 60.0, [day(TUE, surplus=flat(0.2, 9, 15))], {}),
    ("sunny_at_home", THU, 60.0, [day(FRI, surplus=flat(16, 9, 16))], {}),
    ("sunny_at_home_low_soc", THU, 10.0, [day(FRI, surplus=flat(16, 9, 16))], {}),
    ("away_all_day", TUE, 55.0, [day(WED, [trip(WED, "07:00", "18:00", 20, 30)], flat(16, 9, 17))], {}),
    ("no_forecast_with_trips", MON, 40.0, [day(TUE, [trip(TUE, "08:00", "18:00", 100)])], {}),
    ("storm_active", MON, 60.0, [day(TUE, surplus=flat(16, 9, 16))], {"storm_active": True}),
    ("storm_warning", MON, 25.0, [day(TUE, surplus=flat(16, 9, 16))], {"storm_warning_tomorrow": True}),
    ("300_km_saturday", THU, 20.0,
     [day(FRI, surplus=flat(16, 9, 16)), day(SAT, [trip(SAT, "08:00", "18:00", 300)])], {}),
    ("150_km_saturday_small_night_gain", THU, 20.0,
     [day(FRI, surplus=flat(16, 9, 16)), day(SAT, [trip(SAT, "08:00", "18:00", 150)])], {"night_gain_pct": 20.0}),
    ("trips_beyond_90", MON, 70.0, [day(TUE, [trip(TUE, "08:00", "18:00", 300)])], {}),
    ("k10_refill", MON, 50.0, [day(TUE, surplus=flat(4, 9, 16))],
     {"k10_target_0800_pct": 50.0, "k10_capacity_kwh": 10.0}),
    ("assist_share", MON, 50.0, [day(TUE, surplus=flat(4, 9, 16))],
     {"haircut": 1.0, "battery_assist_on": True, "battery_assist_max_share_pct": 30.0}),
    ("soc_above_target", MON, 95.0, [day(TUE, surplus=flat(16, 9, 16))], {}),
    ("trip_every_day_sunday_horizon", SUN, 45.0,
     [day(MON + timedelta(days=7 + i), [trip(MON + timedelta(days=7 + i), "08:00", "17:00", 90)],
          flat(10, 9, 16) if i == 0 else None) for i in range(5)], {}),
    ("overnight_event", MON, 50.0,
     [day(TUE, [trip(TUE, "22:00", "06:00", 100, 30, end_day=WED)], flat(1, 9, 16)),
      day(WED, surplus=flat(4, 5, 8))], {}),
    ("zero_night_gain", MON, 20.0, [day(TUE, surplus=flat(4, 9, 16))], {"night_gain_pct": 0.0}),
    ("charge_start_after_midnight", MON, 20.0, [], {"charge_start": time(1, 0)}),
    ("charger_cap", MON, 30.0, [day(TUE, surplus=flat(20, 9, 11))], {"charge_kw": 2.0}),
]


@pytest.mark.parametrize("name,today,soc,days,kw", ROW_CASES, ids=[c[0] for c in ROW_CASES])
def test_per_day_rows_add_up(name, today, soc, days, kw):
    params = make_params(today, **kw)
    assert_rows_add_up(run(days, today=today, soc=soc, **kw), soc, params.battery_kwh, params.solar_limit_pct)


# name, soc, days, kwargs: scenarios where the sun could fill far past a low solar limit
F0_SCENARIOS = [
    ("sunny_low_soc", 20.0, [day(TUE, surplus=flat(16, 9, 16))], {}),
    ("sunny_two_days", 30.0, [day(TUE, surplus=flat(10, 9, 16)), day(WED, surplus=flat(10, 9, 16))], {}),
    ("trip_then_sun", 40.0, [day(TUE, [trip(TUE, "08:00", "18:00", 100)]), day(WED, surplus=flat(16, 9, 16))], {}),
    ("night_gain_limited", 60.0,
     [day(TUE, [trip(TUE, "08:00", "18:00", 200)]), day(WED, [trip(WED, "08:00", "09:00", 150)], flat(16, 9, 16))], {}),
]


@pytest.mark.parametrize("limit", [60.0, 80.0, 100.0])
@pytest.mark.parametrize("name,soc,days,kw", F0_SCENARIOS, ids=[c[0] for c in F0_SCENARIOS])
def test_solar_never_lifts_a_row_past_the_solar_limit(name, soc, days, kw, limit):
    result = run(days, soc=soc, solar_limit_pct=limit, **kw)
    assert_rows_add_up(result, soc, 50.0, limit)
    for row in result.per_day:
        assert row.solar_to_pct <= max(limit, row.grid_to_pct) + 0.05


@pytest.mark.parametrize("limit,expected_kwh", [(60.0, 0.0), (80.0, 2.0), (100.0, 12.0)])
def test_the_solar_energy_follows_the_limit_and_the_credit(limit, expected_kwh):
    days = [day(TUE, [trip(TUE, "08:00", "18:00", 200)]), day(WED, [trip(WED, "08:00", "09:00", 150)], flat(16, 9, 16))]
    rows = run(days, soc=60.0, solar_limit_pct=limit, night_cap_pct=90.0).per_day
    # 60: grid target 62 is already above the limit; 80: the floor leaves 2 kWh; 100: the 12 kWh credit binds
    assert rows[1].grid_to_pct == pytest.approx(62.0)
    assert rows[1].solar_kwh == pytest.approx(expected_kwh)


def test_a_grid_target_above_the_solar_limit_leaves_no_solar_room():
    row = run([day(TUE, [trip(TUE, "08:00", "18:00", 100)], flat(16, 9, 16))], solar_limit_pct=40.0).per_day[0]
    assert row.grid_to_pct > 40.0
    assert row.solar_kwh == 0.0
    assert row.solar_to_pct == pytest.approx(row.grid_to_pct)
    assert (row.solar_start, row.solar_end) == (None, None)


def test_rows_add_up_with_a_different_battery_size():
    result = run([day(TUE, [trip(TUE, "08:00", "18:00", 100)], flat(8, 9, 16))], soc=40.0, battery_kwh=80.0)
    assert_rows_add_up(result, 40.0, 80.0)


def test_row_fields_are_exactly_the_agreed_set():
    row = run([day(TUE)]).per_day[0]
    assert list(row.__dataclass_fields__) == [
        "date", "weekday", "grid_kwh", "grid_start", "grid_end", "grid_to_pct", "solar_kwh", "solar_start",
        "solar_end", "solar_to_pct", "trips_km", "trips_kwh", "soc_morning", "soc_evening", "forecast_kwh",
        "home_hours", "note", "condition", "car_home",
    ]


def test_row_is_numbers_iso_times_and_fixed_notes_only():
    days = [day(TUE, [trip(TUE, "08:00", "18:00", 100)], flat(4, 9, 16), condition="sunny")]
    notes = {"trips_exceed_battery", "storm_no_credit", "no_forecast", "away_all_day", "no_trips", "ok"}
    for row in run(days).per_day:
        assert row.note in notes
        for text in (row.date, row.grid_start, row.grid_end, row.solar_start, row.solar_end):
            if text is not None:
                datetime.fromisoformat(text)
        for number in (row.grid_kwh, row.grid_to_pct, row.solar_kwh, row.solar_to_pct, row.trips_km, row.trips_kwh,
                       row.soc_morning, row.soc_evening, row.home_hours):
            assert isinstance(number, float)


def test_tonights_grid_charge_row():
    result = run([day(TUE, surplus=flat(0.2, 9, 15))], soc=60.0)
    row = result.per_day[0]
    assert result.target == 80
    assert row.soc_morning == 60
    assert row.grid_kwh == pytest.approx(10.0)
    assert row.grid_to_pct == pytest.approx(80.0)
    # 20 % at 40 % per 10 h night = 5 h from 22:00
    assert (row.grid_start, row.grid_end) == ("2026-11-16T22:00", "2026-11-17T03:00")
    assert result.finish == datetime(2026, 11, 17, 3, 0)


def test_no_grid_when_soc_is_already_above_the_target():
    row = run([day(TUE, surplus=flat(16, 9, 16))], soc=95.0).per_day[0]
    assert (row.grid_kwh, row.grid_start, row.grid_end, row.grid_to_pct) == (0.0, None, None, 95.0)


def test_grid_window_starts_after_midnight_when_configured():
    row = run([], soc=40.0, charge_start=time(1, 0)).per_day[0]
    assert (row.grid_start, row.grid_end) == ("2026-11-17T01:00", "2026-11-17T08:00")


def test_zero_night_gain_gives_grid_energy_without_an_end():
    row = run([], soc=20.0, night_gain_pct=0.0).per_day[0]
    assert row.grid_kwh == pytest.approx(30.0)
    assert (row.grid_start, row.grid_end) == ("2026-11-16T22:00", None)


def test_solar_row_window_and_energy():
    row = run([day(FRI, surplus=flat(16, 9, 16))], today=THU, soc=60.0, solar_limit_pct=100.0).per_day[0]
    # 8 kWh per hour after the haircut; the room to 100 % from 60 % is 20 kWh: hours 09, 10 and half of 11
    assert row.solar_kwh == pytest.approx(20.0)
    assert (row.solar_start, row.solar_end) == ("2026-11-20T09:00", "2026-11-20T12:00")
    assert row.solar_to_pct == pytest.approx(100.0)
    assert row.soc_evening == pytest.approx(100.0)
    assert row.forecast_kwh == pytest.approx(128.0)


def test_solar_never_lifts_the_row_above_100_percent():
    row = run([day(TUE, surplus=flat(16, 9, 16))], soc=95.0, solar_limit_pct=100.0).per_day[0]
    assert row.solar_to_pct == pytest.approx(100.0)
    assert row.solar_kwh == pytest.approx(2.5)


def test_solar_window_follows_the_home_hours():
    days = [day(WED, [trip(WED, "09:00", "12:00", 10)], flat(4, 7, 16))]
    row = run(days, today=TUE, soc=30.0).per_day[0]
    # home 00-09 and 12-24: hours 7 and 8 count fully, 9-11 are away, 12 onwards count again: 14 kWh of credit;
    # the night target rounds up to 55 %, so the row has 80 - 55 = 25 % = 12.5 kWh of room under the limit
    assert row.solar_start == "2026-11-18T07:00"
    assert row.solar_end > "2026-11-18T12:00"
    assert row.solar_kwh == pytest.approx(min(sum(2.0 for h in range(7, 17) if h < 9 or h >= 12), 12.5))


def test_solar_window_is_none_without_credit():
    for days, kw in (([day(TUE)], {}), ([day(TUE, surplus=flat(16, 9, 16))], {"storm_active": True}),
                     ([day(TUE, [trip(TUE, "07:00", "19:00", 10)], flat(16, 9, 16))], {})):
        row = run(days, **kw).per_day[0]
        assert (row.solar_kwh, row.solar_start, row.solar_end) == (0.0, None, None)
        assert row.solar_to_pct == row.grid_to_pct


def test_forecast_kwh_is_none_without_a_forecast_and_ignores_negative_hours():
    rows = run([day(TUE, surplus=[-3.0, 2.0] + [0.0] * 22)]).per_day
    assert rows[0].forecast_kwh == pytest.approx(2.0)
    assert rows[1].forecast_kwh is None


def test_forecast_kwh_is_reported_even_when_the_credit_is_zero():
    row = run([day(TUE, surplus=flat(4, 9, 16))], storm_active=True).per_day[0]
    assert row.forecast_kwh == pytest.approx(32.0)
    assert row.solar_kwh == 0


def test_home_hours_counts_the_hours_outside_events_and_travel():
    days = [day(WED, [trip(WED, "09:00", "13:00", 20, 30)]), day(THU, [trip(WED, "22:00", "06:00", 20, 0, THU)])]
    rows = run(days, today=TUE).per_day
    assert rows[0].home_hours == pytest.approx(24 - 5.0 - 2.0)  # the overnight trip starts at 22:00
    assert rows[1].home_hours == pytest.approx(24 - 6.0)
    assert rows[2].home_hours == pytest.approx(24.0)


NOTE_CASES = [
    ("no_trips_with_forecast", [day(TUE, surplus=flat(4, 9, 16))], {}, "no_trips"),
    ("no_forecast", [day(TUE)], {}, "no_forecast"),
    ("away_all_day", [day(TUE, [trip(TUE, "07:00", "19:00", 10)], flat(4, 9, 16))], {}, "away_all_day"),
    ("storm", [day(TUE, surplus=flat(4, 9, 16))], {"storm_active": True}, "storm_no_credit"),
    ("trips_exceed", [day(TUE, [trip(TUE, "08:00", "09:00", 300)], flat(4, 9, 16))], {}, "trips_exceed_battery"),
    ("trips_and_forecast", [day(TUE, [trip(TUE, "08:00", "09:00", 50)], flat(4, 9, 16))], {}, "ok"),
    ("one_km_is_still_a_trip", [day(TUE, [trip(TUE, "08:00", "09:00", 1)], flat(4, 9, 16))], {}, "ok"),
    ("trips_exceed_beats_storm", [day(TUE, [trip(TUE, "08:00", "09:00", 300)])], {"storm_active": True},
     "trips_exceed_battery"),
    ("storm_beats_no_forecast", [day(TUE)], {"storm_active": True}, "storm_no_credit"),
    ("no_forecast_beats_away", [day(TUE, [trip(TUE, "07:00", "19:00", 10)])], {}, "no_forecast"),
    ("away_beats_no_trips_trip_free_day_is_home", [day(TUE, surplus=flat(4, 9, 16))], {"storm_warning_tomorrow": True},
     "storm_no_credit"),
]


@pytest.mark.parametrize("name,days,kw,note", NOTE_CASES, ids=[c[0] for c in NOTE_CASES])
def test_row_note(name, days, kw, note):
    assert run(days, **kw).per_day[0].note == note


def test_storm_note_is_for_tomorrow_only():
    rows = run([day(TUE, surplus=flat(4, 9, 16)), day(WED, surplus=flat(4, 9, 16))], storm_active=True).per_day
    assert (rows[0].note, rows[1].note) == ("storm_no_credit", "no_trips")


def test_trips_beyond_the_battery_show_the_shortfall_and_do_not_carry_below_zero():
    result = run([day(TUE, [trip(TUE, "08:00", "18:00", 400)]), day(WED, [trip(WED, "08:00", "18:00", 10)])], soc=50.0,
                 night_cap_pct=90.0)
    tue, wed = result.per_day[0], result.per_day[1]
    assert tue.grid_to_pct == pytest.approx(90.0)
    assert tue.soc_evening == pytest.approx(90.0 - pct(68.0))
    assert tue.soc_evening < 0
    assert wed.soc_morning == pytest.approx(wed.grid_to_pct - pct(wed.grid_kwh))
    assert wed.soc_morning >= 0
    assert_rows_add_up(result, 50.0)


def test_later_night_charge_is_capped_by_the_night_gain():
    result = run([day(FRI, surplus=flat(16, 9, 16)), day(SAT, [trip(SAT, "08:00", "18:00", 150)])],
                 today=THU, soc=20.0, night_gain_pct=20.0, solar_limit_pct=100.0)
    fri, sat = result.per_day[:2]
    # Friday morning: target 60, but the night only delivers 20 points by 08:00: 20 -> 40, solar does the rest
    assert result.target == 60
    assert fri.grid_to_pct == pytest.approx(40.0)
    assert fri.grid_end == "2026-11-20T08:00"
    assert fri.soc_evening == pytest.approx(100.0)
    # Saturday: arrives at 100 %, needs 76 for the trip, so no grid at all
    assert (sat.grid_kwh, sat.grid_start) == (0.0, None)
    assert sat.soc_evening == pytest.approx(100.0 - 51.0)


def test_later_night_charge_tops_up_what_the_day_before_left():
    result = run([day(FRI, [trip(FRI, "08:00", "18:00", 100)]), day(SAT, [trip(SAT, "08:00", "18:00", 100)])],
                 today=THU, soc=30.0)
    fri, sat = result.per_day[:2]
    assert fri.soc_evening == pytest.approx(fri.grid_to_pct - 34.0)
    # Saturday needs 34 + 25 = 59 in the morning; Friday left 20 -> grid adds the 40 % night gain at most
    assert sat.soc_morning == pytest.approx(fri.soc_evening)
    assert sat.grid_to_pct == pytest.approx(min(sat.soc_morning + 40.0, max(60.0, sat.soc_morning)))
    assert sat.grid_start == "2026-11-20T22:00"
    assert_rows_add_up(result, 30.0)


def test_row_dates_and_weekdays_follow_the_horizon():
    rows = run([], today=WED).per_day
    assert [(r.date, r.weekday) for r in rows] == [
        ("2026-11-19", "Thu"), ("2026-11-20", "Fri"), ("2026-11-21", "Sat"), ("2026-11-22", "Sun")]


def test_no_night_charge_has_no_rows_and_target_none():
    result = run([day(TUE, surplus=flat(4, 9, 16))], mode="Manual")
    assert result.per_day == () and result.target is None


# ------------------------------------------------------------------ boundaries (each pins one mutation-tested rule)


def test_solar_limit_parameter_caps_the_credit():
    result = run([day(TUE, surplus=flat(16, 9, 16))], solar_limit_pct=60.0)
    assert result.credit == pytest.approx(30.0)
    assert result.credit_kwh == pytest.approx(15.0)


def test_solar_room_is_clamped_by_the_max_target():
    days = [day(TUE, [trip(TUE, "07:00", "08:00", 335)], flat(16, 9, 16))]
    result = run(days, solar_limit_pct=95.0, wh_per_km=100.0)
    assert result.credit_kwh == pytest.approx(2.5)  # 95 - 90, not 95 - 92


def test_a_negative_surplus_hour_does_not_add_to_the_k10_refill():
    result = run([day(TUE, surplus=[-5.0] + [0.0] * 8 + [4.0] * 3)])
    assert result.credit_kwh == pytest.approx(6.0)


def test_defaults_for_the_k10_refill_and_the_battery_assist_share():
    days = [day(TUE, surplus=flat(4, 9, 16))]
    assert run(days, k10_capacity_kwh=10.0).credit_kwh == pytest.approx(run(days).credit_kwh)
    assisted = run([day(TUE, surplus=flat(4, 9, 11))], haircut=1.0, battery_assist_on=True)
    assert assisted.credit_kwh == pytest.approx(3 * 3.2)


def test_later_nights_never_aim_below_the_minimum_target():
    rows = run([day(TUE, [trip(TUE, "08:00", "18:00", 150)])], soc=60.0).per_day
    assert rows[0].soc_evening == pytest.approx(80.0 - 51.0)
    assert rows[1].grid_to_pct == pytest.approx(30.0)


def test_a_later_row_follows_its_own_floor_for_the_solar_room():
    days = [day(TUE, [trip(TUE, "08:00", "18:00", 200)]), day(WED, [trip(WED, "08:00", "09:00", 150)], flat(16, 9, 16))]
    rows = run(days, soc=60.0, night_cap_pct=90.0).per_day
    # Wednesday starts at 22 %, the night gain takes it to 62 %: 18 % of room under the limit, but the floor
    # (51 + 25 = 76 %) leaves only (80 - 76) % of 50 kWh for the sun
    assert (rows[1].soc_morning, rows[1].grid_to_pct) == (pytest.approx(22.0), pytest.approx(62.0))
    assert rows[1].solar_kwh == pytest.approx(2.0)


def test_forecast_kwh_counts_hour_23_and_stops_at_24_hours():
    rows = run([day(TUE, surplus=[0.0] * 23 + [3.0]), day(WED, surplus=[1.0] * 30)]).per_day
    assert rows[0].forecast_kwh == pytest.approx(3.0)
    assert rows[1].forecast_kwh == pytest.approx(24.0)


def test_solar_window_ends_where_the_home_window_ends_inside_the_hour():
    row = run([day(TUE, [trip(TUE, "09:30", "10:30", 0)], [0.0] * 9 + [4.0])], solar_limit_pct=100.0).per_day[0]
    assert (row.solar_start, row.solar_end) == ("2026-11-17T09:00", "2026-11-17T09:30")
    assert row.solar_kwh == pytest.approx(1.0)


def test_solar_window_spans_both_sides_of_an_event_inside_one_hour():
    row = run([day(TUE, [trip(TUE, "10:20", "10:40", 0)], [0.0] * 10 + [4.0])], solar_limit_pct=100.0).per_day[0]
    assert (row.solar_start, row.solar_end) == ("2026-11-17T10:00", "2026-11-17T11:00")
    assert row.solar_kwh == pytest.approx(2.0 * 40 / 60)


def test_solar_window_includes_the_hour_that_carries_the_last_kwh():
    row = run([day(TUE, surplus=flat(4, 9, 10))], soc=30.0, solar_limit_pct=35.0).per_day[0]
    assert row.solar_kwh == pytest.approx(2.5)  # hour 09 gives 2, hour 10 only the remaining 0.5
    assert (row.solar_start, row.solar_end) == ("2026-11-17T09:00", "2026-11-17T11:00")


def test_each_row_reports_its_own_solar_window():
    days = [day(TUE, surplus=[0.0] * 9 + [1.0, 1.0]), day(WED, surplus=[0.0] * 12 + [1.0, 1.0])]
    rows = run(days, soc=30.0, solar_limit_pct=100.0).per_day
    assert (rows[0].solar_start, rows[0].solar_end) == ("2026-11-17T09:00", "2026-11-17T11:00")
    assert (rows[1].solar_start, rows[1].solar_end) == ("2026-11-18T12:00", "2026-11-18T14:00")


def test_a_soc_reading_above_100_gives_no_negative_solar():
    row = run([day(TUE, surplus=flat(4, 9, 16))], soc=102.0).per_day[0]
    assert row.solar_kwh == 0.0
    assert row.solar_to_pct == pytest.approx(102.0)


def test_a_trip_is_covered_even_when_the_margin_is_negative():
    days = [day(TUE, [trip(TUE, "08:00", "09:00", 200)])]
    result = run(days, min_target_pct=0.0, surplus_margin_pct=-10.0, solar_limit_pct=0.0, wh_per_km=100.0)
    assert result.target == 40.0  # the trip's 40 %, not the 30 % floor


def test_later_night_grid_is_capped_by_the_night_gain_even_after_rounding():
    days = [day(TUE, [trip(TUE, "08:00", "09:00", 65)]), day(WED, [trip(WED, "08:00", "09:00", 260)])]
    result = run(days, soc=20.0, min_target_pct=0.0, surplus_margin_pct=0.0, solar_limit_pct=0.0, wh_per_km=100.0)
    tue, wed = result.per_day[:2]
    assert (result.target, tue.soc_evening) == (25.0, pytest.approx(12.0))
    assert wed.grid_to_pct == pytest.approx(52.0)  # goal 55 needs 43 %, the night gives 40
    assert wed.grid_kwh == pytest.approx(20.0)
    assert_rows_add_up(result, 20.0)


def test_later_night_goal_is_that_days_own_need_clamped_to_the_max_target():
    days = [day(TUE), day(WED, [trip(WED, "08:00", "09:00", 330)])]
    result = run(days, soc=60.0, max_target_pct=92.0, wh_per_km=100.0, night_cap_pct=92.0)
    assert result.per_day[1].grid_to_pct == pytest.approx(92.0)  # need 91 rounds up to 95, clamped to 92


# ------------------------------------------------------------------------- the night charge needs the car at home


def test_an_early_departure_ends_the_night_charge_and_warns():
    days = [day(TUE, [trip(TUE, "05:00", "09:00", 100, 45)])]
    result = run(days, soc=30.0, night_gain_pct=40.0)
    row = result.per_day[0]
    # 22:00 to 04:15 is 6.25 of 10 hours
    assert row.grid_to_pct == pytest.approx(55.0) and row.grid_end == "2026-11-17T04:15"
    assert result.estimate_pct == pytest.approx(55.0)
    assert result.warnings == ("car leaves at 04:15: up to about 55%, goal 80%",)


def test_home_again_before_the_night_end_does_not_help_the_early_trip():
    days = [day(TUE, [trip(TUE, "05:00", "05:30", 10, 0)])]
    assert run(days, soc=0.0, night_gain_pct=40.0).per_day[0].grid_to_pct == pytest.approx(28.0)


def test_routine_km_at_midnight_are_not_a_departure():
    days = [day(TUE, [trip(TUE, "00:00", "00:00", 20)])]
    assert run(days, soc=20.0, night_gain_pct=60.0).per_day[0].grid_to_pct == pytest.approx(80.0)


def test_an_overnight_stay_charges_nothing_that_night_so_tonight_goes_to_the_cap():
    stay = trip(TUE, "18:00", "07:30", 50, 30, end_day=WED)
    days = [day(TUE, [stay]), day(WED, [trip(WED, "10:00", "12:00", 200)])]
    kw = dict(surplus_margin_pct=15.0, solar_limit_pct=50.0, night_cap_pct=90.0)
    away = run(days, **kw)
    back = run([day(TUE, [trip(TUE, "18:00", "20:00", 50, 30)]), days[1]], **kw)
    assert back.target < away.target == 90.0
    assert away.per_day[1].grid_kwh == 0.0 and away.per_day[1].grid_start is None


def test_away_all_night_tonight_says_so():
    away = trip(MON, "18:00", "17:00", 0, 0, end_day=TUE)
    result = run([day(TUE, [away])], soc=40.0)
    assert result.per_day[0].grid_kwh == 0.0 and result.estimate_pct == 40.0
    assert result.warnings == ("car away all night: up to about 40%, goal 80%",)


def test_a_late_return_tonight_starts_the_charge_then():
    late = trip(MON, "20:00", "00:30", 0, 30, end_day=TUE)
    result = run([day(TUE, [late])], soc=70.0, night_gain_pct=40.0, car_home=False)
    row = result.per_day[0]
    assert (row.grid_start, row.grid_end) == ("2026-11-17T01:00", "2026-11-17T03:30")
    assert "plug-in at 01:00" in result.warnings[0]


def test_the_way_back_may_take_longer_than_the_way_out():
    windows = home_windows(TUE, trip_planner._away_intervals(
        [day(TUE, [Trip(10, at(TUE, "09:00"), at(TUE, "10:00"), 10, 60)])]))
    assert windows == [(at(TUE, "00:00"), at(TUE, "08:50")), (at(TUE, "11:00"), at(WED, "00:00"))]


# ------------------------------------------------------------------------------------------------- the night cap


@pytest.mark.parametrize("cap", [60.0, 80.0])
def test_trips_above_the_night_cap_stop_at_the_cap_and_keep_the_real_need(cap):
    # 200 km = 68 %, plus 25 % margin: 93 %, so the need is the 90 % maximum
    result = run([day(TUE, [trip(TUE, "09:00", "12:00", 200)])], night_cap_pct=cap)
    assert result.target == result.floor == cap
    assert result.trips_need_pct == 90.0
    assert f"trips need 90%, capped at {cap:.0f}%" in result.warnings


def test_the_night_cap_also_limits_a_night_without_trips():
    result = run([day(TUE)], night_cap_pct=60.0, solar_limit_pct=90.0)
    assert result.target == 60.0 and result.trips_need_pct == 30.0
    assert not any("capped at" in w for w in result.warnings)


def test_the_solar_credit_comes_off_the_night_cap_not_off_the_higher_solar_limit():
    result = run([day(TUE, surplus=flat(10, 10, 10))], night_cap_pct=60.0, solar_limit_pct=90.0)
    assert result.credit == pytest.approx(10.0) and result.target == 50.0  # 60 - 10, not 90 - 10 cut to 60
