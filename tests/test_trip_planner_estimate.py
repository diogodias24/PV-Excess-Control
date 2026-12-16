"""F14: the plan's 08:00 estimate is a best case, names its assumptions and respects the car limit (synthetic data).

The 21:00 writer raises a car limit below a goal of 50 or more to the goal right after the plan is computed,
so the estimate is capped only where the writer does not raise it. A car that is away or not plugged in at plan time
gives no trusted limit: the line says what the estimate assumes. Nothing here changes the target, the floor, the
credit or any ``per_day`` number.
"""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, time

import pytest

from custom_components.pv_excess_control.trip_planner import Day, Params, Trip, plan
from tests.test_trip_planner import MON, TUE, assert_rows_add_up, day, flat, run, trip

AWAY = "car away at plan time: estimate assumes plug-in at 22:00 and the car limit at the goal"
UNPLUGGED = "car not plugged in at plan time: estimate assumes plug-in at 22:00 and the car limit at the goal"


# ----------------------------------------------------------------------------------- the car limit

# name, soc, kwargs (solar_limit_pct sets the goal when there are no trips), estimate, car_limit_pct, warnings
LIMIT_CASES = [
    ("limit_unknown_no_cap_no_claim", 60.0, {}, 80.0, None, ()),
    ("limit_98_above_the_goal", 60.0, {"car_limit_pct": 98.0}, 80.0, 98.0, ()),
    ("limit_equal_to_the_goal", 60.0, {"car_limit_pct": 80.0}, 80.0, 80.0, ()),
    ("limit_80_goal_90_writer_raises", 50.0,
     {"car_limit_pct": 80.0, "solar_limit_pct": 90.0, "night_cap_pct": 90.0}, 90.0, 90.0, ()),
    ("limit_below_goal_writer_raises", 60.0, {"car_limit_pct": 70.0}, 80.0, 80.0, ()),
    ("goal_50_is_raised_by_the_writer", 20.0, {"car_limit_pct": 45.0, "solar_limit_pct": 50.0}, 50.0, 50.0, ()),
    ("goal_45_is_not_raised", 20.0, {"car_limit_pct": 40.0, "solar_limit_pct": 45.0}, 40.0, 40.0,
     ("car limit 40% is below the goal 45%: the car stops at 40%",)),
    ("goal_40_limit_30_cap_and_claim", 20.0, {"car_limit_pct": 30.0, "solar_limit_pct": 40.0}, 30.0, 30.0,
     ("car limit 30% is below the goal 40%: the car stops at 30%",)),
    ("goal_40_limit_40_no_claim", 20.0, {"car_limit_pct": 40.0, "solar_limit_pct": 40.0}, 40.0, 40.0, ()),
    ("limit_below_the_morning_soc", 35.0, {"car_limit_pct": 30.0, "solar_limit_pct": 40.0}, 35.0, 30.0,
     ("car limit 30% is below the goal 40%: the car stays at 35%",)),
    ("limit_above_what_the_night_delivers", 0.0,
     {"car_limit_pct": 40.0, "solar_limit_pct": 45.0, "night_end": time(6, 0)}, 32.0, 40.0,
     ("car stops at 06:00: up to about 32%, goal 45%",)),
    ("limit_below_what_the_night_delivers", 0.0,
     {"car_limit_pct": 30.0, "solar_limit_pct": 45.0, "night_end": time(6, 0)}, 30.0, 30.0,
     ("car limit 30% is below the goal 45%: the car stops at 30%",)),
    ("limit_equal_to_the_morning_soc", 30.0, {"car_limit_pct": 30.0, "solar_limit_pct": 40.0}, 30.0, 30.0,
     ("car limit 30% is below the goal 40%: the car stays at 30%",)),
    ("stays_replaces_the_night_end_line", 35.0,
     {"car_limit_pct": 30.0, "solar_limit_pct": 45.0, "night_gain_pct": 8.0}, 35.0, 30.0,
     ("car limit 30% is below the goal 45%: the car stays at 35%",)),
    ("no_grid_charge_no_claim", 45.0, {"car_limit_pct": 30.0, "solar_limit_pct": 40.0}, 45.0, 30.0, ()),
    ("car_home_and_plugged_limit_80_goal_90", 50.0,
     {"car_limit_pct": 80.0, "solar_limit_pct": 90.0, "night_cap_pct": 90.0, "car_home": True, "car_plugged": True},
     90.0, 90.0, ()),
]


@pytest.mark.parametrize("name,soc,kw,estimate,limit,warnings", LIMIT_CASES, ids=[c[0] for c in LIMIT_CASES])
def test_car_limit(name, soc, kw, estimate, limit, warnings):
    result = run([], soc=soc, **kw)
    assert result.estimate_pct == pytest.approx(estimate)
    assert result.car_limit_pct == limit
    assert result.warnings == warnings
    assert_rows_add_up(result, soc, limit=kw.get("solar_limit_pct", 80.0))


@pytest.mark.parametrize("name,soc,kw,estimate,limit,warnings", LIMIT_CASES, ids=[c[0] for c in LIMIT_CASES])
def test_the_car_limit_changes_no_plan_number(name, soc, kw, estimate, limit, warnings):
    base = {k: v for k, v in kw.items() if k not in ("car_limit_pct", "car_home", "car_plugged")}
    assert _plan_numbers(run([], soc=soc, **kw)) == _plan_numbers(run([], soc=soc, **base))


# ----------------------------------------------------------------------------------- car away at plan time

# name, kwargs, warnings, car_limit_pct
AWAY_CASES = [
    ("car_home_and_plugged", {"car_home": True, "car_plugged": True}, (), None),
    ("car_state_unknown_no_claim", {}, (), None),
    ("car_away", {"car_home": False}, (AWAY,), None),
    ("car_away_plug_unknown", {"car_home": False, "car_plugged": None}, (AWAY,), None),
    ("car_home_not_plugged", {"car_home": True, "car_plugged": False}, (UNPLUGGED,), None),
    ("car_home_unknown_not_plugged", {"car_plugged": False}, (UNPLUGGED,), None),
    ("away_wins_over_unplugged", {"car_home": False, "car_plugged": False}, (AWAY,), None),
    ("away_limit_is_not_trusted", {"car_home": False, "car_limit_pct": 30.0, "solar_limit_pct": 40.0}, (AWAY,), None),
    ("home_limit_is_trusted", {"car_home": True, "car_plugged": True, "car_limit_pct": 30.0, "solar_limit_pct": 40.0},
     ("car limit 30% is below the goal 40%: the car stops at 30%",), 30.0),
    ("later_start_is_named", {"car_home": False, "charge_start": time(23, 0)},
     ("car away at plan time: estimate assumes plug-in at 23:00 and the car limit at the goal",), None),
]


@pytest.mark.parametrize("name,kw,warnings,limit", AWAY_CASES, ids=[c[0] for c in AWAY_CASES])
def test_car_away_at_plan_time(name, kw, warnings, limit):
    result = run([], soc=20.0 if "car_limit_pct" in kw else 50.0, **kw)
    assert result.warnings == warnings
    assert result.car_limit_pct == limit


def test_away_estimate_is_the_uncapped_best_case():
    result = run([], soc=20.0, car_home=False, car_limit_pct=30.0, solar_limit_pct=40.0)
    assert result.estimate_pct == pytest.approx(40.0)


def test_away_line_needs_a_grid_charge_tonight():
    assert run([], soc=85.0, car_home=False).warnings == ()
    assert run([], soc=85.0, car_home=False).estimate_pct == pytest.approx(85.0)


def test_away_line_comes_after_the_night_end_line():
    result = run([day(TUE, [trip(TUE, "08:00", "18:00", 300)])], soc=20.0, car_home=False, night_cap_pct=90.0)
    assert result.warnings == (
        "Tue: trips exceed the battery: plan a charging stop",
        "car stops at 08:00: up to about 60%, goal 90%",
        AWAY,
    )


def test_the_estimate_is_a_best_case_reaching_the_goal():
    result = run([], soc=50.0)
    assert result.estimate_pct == pytest.approx(80.0)
    assert result.warnings == ()


def test_no_night_mode_has_no_estimate():
    result = run([], mode="Solar Only", car_limit_pct=30.0, car_home=False)
    assert (result.estimate_pct, result.car_limit_pct, result.warnings) == (None, None, ())


# ----------------------------------------------------------------------------------- the two observed nights

THU26, FRI27, SAT28 = date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 28)
# The night cap at the solar limit keeps the 0.4.5/0.4.6 numbers; the 80 cap is not covered here.
NIGHT_BASE = dict(battery_kwh=82.0, wh_per_km=166.0, min_target_pct=40.0, surplus_margin_pct=25.0,
                  solar_limit_pct=98.0, night_cap_pct=98.0, charge_kw=4.2)


def night_26_27(**kw):
    """Plan of 26 Nov 20:55: start 45%, 82 km tomorrow (away 08:00-18:00), no credit, learned night gain 42.9."""
    friday = Day(FRI27, (Trip(82.0, datetime.combine(FRI27, time(8)), datetime.combine(FRI27, time(18))),),
                 flat(0.2, 10, 16))
    return plan([friday], 45.0, Params(today=THU26, night_gain_pct=42.9, **{**NIGHT_BASE, **kw}))


def night_27_28(**kw):
    """Plan of 27 Nov 20:55: start 56%, no trips, no credit, learned night gain 43.0."""
    return plan([Day(SAT28, (), [0.0] * 24)], 56.0, Params(today=FRI27, night_gain_pct=43.0, **{**NIGHT_BASE, **kw}))


# 0.4.5 output (c76698c) for the same inputs: every number must stay byte-identical.
ROWS_26_27_045 = (
    {'date': '2026-11-27', 'weekday': 'Fri', 'grid_kwh': 35.178, 'grid_start': '2026-11-26T22:00',
     'grid_end': '2026-11-27T08:00', 'grid_to_pct': 87.9, 'solar_kwh': 0.0, 'solar_start': None, 'solar_end': None,
     'solar_to_pct': 87.9, 'trips_km': 82.0, 'trips_kwh': 13.612, 'soc_morning': 45.0,
     'soc_evening': 71.30000000000001, 'forecast_kwh': 1.4000000000000001, 'home_hours': 14.0, 'note': 'away_all_day',
     'condition': '', 'car_home': False},
    {'date': '2026-11-28', 'weekday': 'Sat', 'grid_kwh': 0.0, 'grid_start': None, 'grid_end': None,
     'grid_to_pct': 71.30000000000001, 'solar_kwh': 0.0, 'solar_start': None, 'solar_end': None,
     'solar_to_pct': 71.30000000000001, 'trips_km': 0.0, 'trips_kwh': 0.0, 'soc_morning': 71.30000000000001,
     'soc_evening': 71.30000000000001, 'forecast_kwh': None, 'home_hours': 24.0, 'note': 'no_forecast',
     'condition': '', 'car_home': True},
    {'date': '2026-11-29', 'weekday': 'Sun', 'grid_kwh': 0.0, 'grid_start': None, 'grid_end': None,
     'grid_to_pct': 71.30000000000001, 'solar_kwh': 0.0, 'solar_start': None, 'solar_end': None,
     'solar_to_pct': 71.30000000000001, 'trips_km': 0.0, 'trips_kwh': 0.0, 'soc_morning': 71.30000000000001,
     'soc_evening': 71.30000000000001, 'forecast_kwh': None, 'home_hours': 24.0, 'note': 'no_forecast',
     'condition': '', 'car_home': True},
)
ROWS_27_28_045 = (
    {'date': '2026-11-28', 'weekday': 'Sat', 'grid_kwh': 27.880000000000003, 'grid_start': '2026-11-27T22:00',
     'grid_end': '2026-11-28T05:54', 'grid_to_pct': 90.0, 'solar_kwh': 0.0, 'solar_start': None, 'solar_end': None,
     'solar_to_pct': 90.0, 'trips_km': 0.0, 'trips_kwh': 0.0, 'soc_morning': 56.0, 'soc_evening': 90.0,
     'forecast_kwh': 0.0, 'home_hours': 24.0, 'note': 'no_trips', 'condition': '', 'car_home': True},
    {'date': '2026-11-29', 'weekday': 'Sun', 'grid_kwh': 0.0, 'grid_start': None, 'grid_end': None,
     'grid_to_pct': 90.0, 'solar_kwh': 0.0, 'solar_start': None, 'solar_end': None, 'solar_to_pct': 90.0,
     'trips_km': 0.0, 'trips_kwh': 0.0, 'soc_morning': 90.0, 'soc_evening': 90.0, 'forecast_kwh': None,
     'home_hours': 24.0, 'note': 'no_forecast', 'condition': '', 'car_home': True},
)
NIGHTS = {
    "26_27": (night_26_27, (90.0, 45.0, 0.0, 0.0, datetime(2026, 11, 27, 8, 0)), ROWS_26_27_045),
    "27_28": (night_27_28, (90.0, 40.0, 0.0, 0.0, datetime(2026, 11, 28, 5, 54, 25, 116279)), ROWS_27_28_045),
}
# What the car read at plan time on each night: away, BLE unknown, the Fleet limit stale at 98.
OBSERVED = {"car_home": False, "car_plugged": False, "car_limit_pct": 98.0}
VARIANTS = {
    "observed": OBSERVED,
    "no_car_inputs": {},
    "home_limit_80_writer_raises": {"car_home": True, "car_plugged": True, "car_limit_pct": 80.0},
    "home_limit_unknown": {"car_home": True, "car_plugged": True},
}


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("night", NIGHTS)
def test_observed_nights_keep_every_045_number(night, variant):
    build, (target, floor, credit, credit_kwh, finish), rows = NIGHTS[night]
    result = build(**VARIANTS[variant])
    assert (result.target, result.floor, result.credit, result.credit_kwh, result.finish) == (
        target, floor, credit, credit_kwh, finish)
    assert tuple(asdict(r) for r in result.per_day) == rows
    assert result.status == "ok"


def test_night_26_27_says_best_case_and_away():
    result = night_26_27(**OBSERVED)
    assert result.warnings == ("car stops at 08:00: up to about 88%, goal 90%", AWAY)
    assert (result.estimate_pct, result.car_limit_pct) == (pytest.approx(87.9), None)


def test_night_27_28_says_away():
    result = night_27_28(**OBSERVED)
    assert result.warnings == (AWAY,)
    assert (result.estimate_pct, result.car_limit_pct) == (pytest.approx(90.0), None)


def test_night_27_28_car_home_with_limit_80_makes_no_claim():
    result = night_27_28(car_home=True, car_plugged=True, car_limit_pct=80.0)
    assert result.warnings == ()
    assert (result.estimate_pct, result.car_limit_pct) == (pytest.approx(90.0), 90.0)


def test_observed_rows_still_add_up():
    assert_rows_add_up(night_26_27(**OBSERVED), 45.0, battery_kwh=82.0, limit=98.0)
    assert_rows_add_up(night_27_28(**OBSERVED), 56.0, battery_kwh=82.0, limit=98.0)


# ----------------------------------------------------------------------------------- display only

def _plan_numbers(result):
    return (result.target, result.floor, result.credit, result.credit_kwh, result.finish, result.status,
            tuple(asdict(r) for r in result.per_day))


CAR_INPUTS = [
    {}, {"car_limit_pct": 30.0}, {"car_limit_pct": 55.0}, {"car_limit_pct": 100.0},
    {"car_home": False}, {"car_plugged": False}, {"car_home": True, "car_plugged": True, "car_limit_pct": 45.0},
]
PLANS = [
    ([], 20.0, {}),
    ([], 0.0, {"night_end": time(6, 0), "solar_limit_pct": 45.0}),
    ([day(TUE, [trip(TUE, "08:00", "18:00", 120)], flat(3, 9, 16))], 35.0, {}),
    ([day(TUE, [trip(TUE, "09:00", "13:00", 20, 20)], flat(16, 9, 16))], 60.0, {"solar_limit_pct": 50.0}),
]


@pytest.mark.parametrize("car", CAR_INPUTS, ids=lambda c: "-".join(f"{k}={v}" for k, v in c.items()) or "none")
@pytest.mark.parametrize("index", range(len(PLANS)))
def test_car_inputs_change_no_plan_number(index, car):
    days, soc, kw = PLANS[index]
    assert _plan_numbers(run(days, soc=soc, **kw, **car)) == _plan_numbers(run(days, soc=soc, **kw))


def test_new_params_default_to_unknown():
    p = Params(today=MON)
    assert (p.car_limit_pct, p.car_home, p.car_plugged) == (None, None, None)
    assert replace(p, car_home=False).car_home is False
