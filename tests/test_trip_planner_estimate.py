"""F14: the plan's 08:00 estimate is a best case, names its assumptions and respects the car limit (synthetic data).

The 21:00 writer raises a car limit below a goal of 50 or more to the goal right after the plan is computed,
so the estimate is capped only where the writer does not raise it. A car that is away or not plugged in at plan time
gives no trusted limit: the line says what the estimate assumes. Nothing here changes the target, the floor, the
credit or any ``per_day`` number.
"""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, time, timedelta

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


# ----------------------------------------------------------------------------------- two whole nights

THU, FRI, SAT = date(2026, 1, 8), date(2026, 1, 9), date(2026, 1, 10)
# The night cap at the solar limit leaves the cap out of these two; the 80 cap is not covered here.
NIGHT_BASE = dict(battery_kwh=75.0, wh_per_km=160.0, min_target_pct=40.0, surplus_margin_pct=25.0,
                  solar_limit_pct=98.0, night_cap_pct=98.0, charge_kw=4.0)


def night_short(**kw):
    """Thursday 20:55: start 40%, 90 km tomorrow (away 08:00-18:00), no credit, night gain 45: not enough for 90%."""
    friday = Day(FRI, (Trip(90.0, datetime.combine(FRI, time(8)), datetime.combine(FRI, time(18))),),
                 flat(0.2, 10, 16))
    return plan([friday], 40.0, Params(today=THU, night_gain_pct=45.0, **{**NIGHT_BASE, **kw}))


def night_enough(**kw):
    """Friday 20:55: start 55%, no trips, no credit, night gain 45: 90% is reached before the night ends."""
    return plan([Day(SAT, (), [0.0] * 24)], 55.0, Params(today=FRI, night_gain_pct=45.0, **{**NIGHT_BASE, **kw}))


# Worked out by hand: 45% of 75 kWh = 33.75 kWh, 90 km = 14.4 kWh = 19.2%, 35% takes 7 h 46 min 40 s.
def _idle_day(day_iso, weekday, soc):
    return {'date': day_iso, 'weekday': weekday, 'grid_kwh': 0.0, 'grid_start': None, 'grid_end': None,
            'grid_to_pct': soc, 'solar_kwh': 0.0, 'solar_start': None, 'solar_end': None, 'solar_to_pct': soc,
            'trips_km': 0.0, 'trips_kwh': 0.0, 'soc_morning': soc, 'soc_evening': soc, 'forecast_kwh': None,
            'home_hours': 24.0, 'note': 'no_forecast', 'condition': '', 'car_home': True}


ROWS_SHORT = (
    {'date': '2026-01-09', 'weekday': 'Fri', 'grid_kwh': 33.75, 'grid_start': '2026-01-08T22:00',
     'grid_end': '2026-01-09T08:00', 'grid_to_pct': 85.0, 'solar_kwh': 0.0, 'solar_start': None, 'solar_end': None,
     'solar_to_pct': 85.0, 'trips_km': 90.0, 'trips_kwh': 14.4, 'soc_morning': 40.0, 'soc_evening': 65.8,
     'forecast_kwh': 1.4, 'home_hours': 14.0, 'note': 'away_all_day', 'condition': '', 'car_home': False},
    _idle_day('2026-01-10', 'Sat', 65.8),
    _idle_day('2026-01-11', 'Sun', 65.8),
)
ROWS_ENOUGH = (
    {'date': '2026-01-10', 'weekday': 'Sat', 'grid_kwh': 26.25, 'grid_start': '2026-01-09T22:00',
     'grid_end': '2026-01-10T05:46', 'grid_to_pct': 90.0, 'solar_kwh': 0.0, 'solar_start': None, 'solar_end': None,
     'solar_to_pct': 90.0, 'trips_km': 0.0, 'trips_kwh': 0.0, 'soc_morning': 55.0, 'soc_evening': 90.0,
     'forecast_kwh': 0.0, 'home_hours': 24.0, 'note': 'no_trips', 'condition': '', 'car_home': True},
    _idle_day('2026-01-11', 'Sun', 90.0),
)
NIGHTS = {
    "short": (night_short, (90.0, 45.0, 0.0, 0.0, datetime(2026, 1, 9, 8, 0)), ROWS_SHORT),
    "enough": (night_enough, (90.0, 40.0, 0.0, 0.0, datetime(2026, 1, 10, 5, 46, 40)), ROWS_ENOUGH),
}
# The car away at plan time, with a stale limit of 98.
AWAY_STALE_LIMIT = {"car_home": False, "car_plugged": False, "car_limit_pct": 98.0}
VARIANTS = {
    "away_stale_limit": AWAY_STALE_LIMIT,
    "no_car_inputs": {},
    "home_limit_80_writer_raises": {"car_home": True, "car_plugged": True, "car_limit_pct": 80.0},
    "home_limit_unknown": {"car_home": True, "car_plugged": True},
}


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("night", NIGHTS)
def test_car_inputs_keep_every_number_of_the_night(night, variant):
    build, (target, floor, credit, credit_kwh, finish), rows = NIGHTS[night]
    result = build(**VARIANTS[variant])
    assert (result.target, result.floor, result.credit, result.credit_kwh) == (target, floor, credit, credit_kwh)
    assert abs(result.finish - finish) < timedelta(seconds=1)
    assert [asdict(r) for r in result.per_day] == [
        {k: pytest.approx(v) if isinstance(v, float) else v for k, v in row.items()} for row in rows]
    assert result.status == "ok"


def test_short_night_says_best_case_and_away():
    result = night_short(**AWAY_STALE_LIMIT)
    assert result.warnings == ("car stops at 08:00: up to about 85%, goal 90%", AWAY)
    assert (result.estimate_pct, result.car_limit_pct) == (pytest.approx(85.0), None)


def test_full_night_says_away():
    result = night_enough(**AWAY_STALE_LIMIT)
    assert result.warnings == (AWAY,)
    assert (result.estimate_pct, result.car_limit_pct) == (pytest.approx(90.0), None)


def test_full_night_car_home_with_limit_80_makes_no_claim():
    result = night_enough(car_home=True, car_plugged=True, car_limit_pct=80.0)
    assert result.warnings == ()
    assert (result.estimate_pct, result.car_limit_pct) == (pytest.approx(90.0), 90.0)


def test_whole_night_rows_still_add_up():
    assert_rows_add_up(night_short(**AWAY_STALE_LIMIT), 40.0, battery_kwh=75.0, limit=98.0)
    assert_rows_add_up(night_enough(**AWAY_STALE_LIMIT), 55.0, battery_kwh=75.0, limit=98.0)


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
