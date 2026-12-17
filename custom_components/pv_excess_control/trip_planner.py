"""Pure trip planner: the car's night charge target from calendar trips and the solar forecast (no HA imports).

All times are naive local datetimes. Solar charging is never capped and the car limit is never lowered.
Each per_day row: soc_morning + grid -> grid_to_pct, + solar -> solar_to_pct, - trips -> soc_evening.
The car's own limit and whether it is home at plan time only change the estimate and its warning, never a number above.
No night target, floor or look-ahead goal passes the night cap, trip nights included; ``trips_need_pct`` keeps the real
need.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

NIGHT_MODES = frozenset({"Charge at Night", "Solar + Night Buffer"})
STATUS_OK = "ok"
STATUS_NO_NIGHT_CHARGE = "no_night_charge"
NIGHT_WINDOW_HOURS = 10.0  # the learned night gain is measured over the whole 22:00-08:00 window
NIGHT_END_DEFAULT = time(8, 0)  # the cheap window ends and the wall charger is stopped: the car gets no more energy
SOLAR_HOURS = (10, 16)  # car_home: home for at least one hour inside this span of the day
SUNDAY = 6
WRITER_RAISE_MIN_PCT = 50.0  # the 21:00 writer raises a car limit below a goal of 50 or more to the goal
NOTE_TRIPS_EXCEED = "trips_exceed_battery"
NOTE_STORM = "storm_no_credit"
NOTE_NO_FORECAST = "no_forecast"
NOTE_AWAY = "away_all_day"
NOTE_NO_TRIPS = "no_trips"
NOTE_OK = "ok"


@dataclass(frozen=True)
class Trip:
    """One calendar event with a place: distance, time span and travel time (``back_min`` None: the same way back)."""

    km: float
    start: datetime
    end: datetime
    travel_min: float = 0.0
    back_min: float | None = None

    @property
    def leaves(self) -> datetime:
        return self.start - timedelta(minutes=self.travel_min)

    @property
    def returns(self) -> datetime:
        return self.end + timedelta(minutes=self.travel_min if self.back_min is None else self.back_min)


@dataclass(frozen=True)
class Day:
    """One calendar day: its trips, the hourly surplus (kWh per hour, index = hour; None if unknown), a condition."""

    date: date
    trips: tuple[Trip, ...] = ()
    hourly_surplus_kwh: Sequence[float] | None = None
    condition: str = ""


@dataclass(frozen=True)
class Params:
    today: date
    mode: str = "Solar + Night Buffer"
    battery_kwh: float = 75.0
    wh_per_km: float = 170.0
    min_target_pct: float = 30.0
    surplus_margin_pct: float = 25.0
    solar_limit_pct: float = 80.0
    night_cap_pct: float = 80.0  # the owner's night ceiling: no night target, floor or goal passes it
    max_target_pct: float = 90.0
    round_step_pct: float = 5.0
    charge_kw: float = 4.1
    haircut: float = 0.5
    k10_target_0800_pct: float = 100.0
    k10_capacity_kwh: float = 0.0
    k10_top_up_concurrent: bool = False
    k10_top_up_time: time = time(6, 15)
    battery_assist_on: bool = False
    battery_assist_max_share_pct: float = 80.0
    storm_active: bool = False
    storm_warning_tomorrow: bool = False
    night_gain_pct: float = 40.0
    charge_start: time = time(22, 0)
    night_end: time | None = NIGHT_END_DEFAULT
    horizon_min_days: int = 2
    car_limit_pct: float | None = None  # the car's charge limit at plan time, None when it cannot be read
    car_home: bool | None = None  # at plan time; None: unknown
    car_plugged: bool | None = None


@dataclass(frozen=True)
class DaySummary:
    """One row of the calculation: numbers, ISO times and a fixed note, never titles or places.

    Percentages are the car battery's state of charge, unrounded so the rows add up exactly. ``grid_*`` is the night
    charge before this day (None without grid energy), ``solar_*`` the hours that carry the credit (None without
    credit). ``soc_evening`` is not clamped: below zero it shows the shortfall. ``home_hours`` counts the whole day.
    """

    date: str
    weekday: str
    grid_kwh: float
    grid_start: str | None
    grid_end: str | None
    grid_to_pct: float
    solar_kwh: float
    solar_start: str | None
    solar_end: str | None
    solar_to_pct: float
    trips_km: float
    trips_kwh: float
    soc_morning: float
    soc_evening: float
    forecast_kwh: float | None
    home_hours: float
    note: str
    condition: str = ""
    car_home: bool = True


@dataclass(frozen=True)
class PlanResult:
    target: float | None
    floor: float | None
    credit: float
    credit_kwh: float
    per_day: tuple[DaySummary, ...]
    status: str
    warnings: tuple[str, ...] = ()
    finish: datetime | None = None
    estimate_pct: float | None = None  # best case at the night end: plug-in at charge_start, the learned rate, no stop
    car_limit_pct: float | None = None  # the limit the estimate used (after the writer's raise), None if not trusted
    trips_need_pct: float | None = None  # trips plus margin and look-ahead in plan steps, before the cap


def horizon_dates(today: date, min_days: int = 2) -> list[date]:
    """Tomorrow through the coming Sunday, at least ``min_days`` days."""
    tomorrow = today + timedelta(days=1)
    count = max(SUNDAY - tomorrow.weekday() + 1, min_days)
    return [tomorrow + timedelta(days=i) for i in range(count)]


def _away_intervals(days: Sequence[Day]) -> list[tuple[datetime, datetime]]:
    return sorted((t.leaves, t.returns) for d in days for t in d.trips)


def _home_spans(
    begin: datetime, finish: datetime, away: Sequence[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """The parts of begin..finish outside every away interval."""
    cursor = begin
    spans: list[tuple[datetime, datetime]] = []
    for start, end in away:
        if start >= finish:
            break
        if start > cursor:
            spans.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < finish:
        spans.append((cursor, finish))
    return spans


def home_windows(day: date, away: Sequence[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """The parts of ``day`` outside every away interval (events widened by their travel time)."""
    midnight = datetime.combine(day, time.min)
    return _home_spans(midnight, midnight + timedelta(days=1), away)


def away_all_day(day: date, trips: Sequence[Trip]) -> bool:
    """The car is never home on ``day``."""
    return not home_windows(day, sorted((t.leaves, t.returns) for t in trips))


def _overlap_hours(windows: Sequence[tuple[datetime, datetime]], start: datetime, end: datetime) -> float:
    return sum(
        max((min(w_end, end) - max(w_start, start)).total_seconds(), 0.0) / 3600 for w_start, w_end in windows
    )


def _ceil_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    return math.ceil(round(value / step, 3)) * step


def _solar_hours(day: Day, windows: Sequence[tuple[datetime, datetime]], refill_kwh: float, p: Params):
    """Per hour the car can take: (first home instant, last home instant, kWh). K10 refill comes off the first hours;
    only home hours count, then the haircut, charger and Battery Assist share caps."""
    if day.hourly_surplus_kwh is None:
        return []
    midnight = datetime.combine(day.date, time.min)
    refill_left = refill_kwh
    hours = []
    for hour, raw in enumerate(day.hourly_surplus_kwh[:24]):
        surplus = max(float(raw), 0.0)
        taken = min(surplus, refill_left)
        refill_left -= taken
        surplus -= taken
        start = midnight + timedelta(hours=hour)
        end = start + timedelta(hours=1)
        inside = [(max(w0, start), min(w1, end)) for w0, w1 in windows if w0 < end and w1 > start]
        caps = [surplus * p.haircut, p.charge_kw]
        if p.battery_assist_on:
            caps.append(surplus * p.battery_assist_max_share_pct / 100)
        if inside:
            hours.append((inside[0][0], inside[-1][1], min(caps) * _overlap_hours(windows, start, end)))
    return hours


def _credit_span(hours: Sequence[tuple[datetime, datetime, float]], credit_kwh: float) -> tuple[str | None, str | None]:
    """First and last hour that carry the credit when it is taken from the earliest hours."""
    left = credit_kwh
    first = last = None
    for start, end, kwh in hours:
        if left <= 1e-9:
            break
        if kwh <= 0:
            continue
        first = first or start
        last = end
        left -= kwh
    return (first.isoformat(timespec="minutes"), last.isoformat(timespec="minutes")) if first else (None, None)


def _pct(kwh: float, p: Params) -> float:
    return kwh * 100 / p.battery_kwh if p.battery_kwh > 0 else 0.0


def _kwh(pct: float, p: Params) -> float:
    return pct / 100 * p.battery_kwh


def _night_start(day: date, p: Params) -> datetime:
    """When the night charge that feeds ``day`` begins (the evening before; after midnight if configured so)."""
    start = datetime.combine(day - timedelta(days=1), p.charge_start)
    return start + timedelta(days=1) if p.charge_start < time(12, 0) else start


def _night_window(day: date, p: Params, night_end: time) -> tuple[datetime, datetime]:
    start = _night_start(day, p)
    end = datetime.combine(start.date(), night_end)
    return start, end if end > start else end + timedelta(days=1)


def _charge_spans(
    day: Day, p: Params, night_end: time, away: Sequence[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """When the car can take the night charge that feeds ``day``: home, until the night end or its first departure."""
    start, end = _night_window(day.date, p, night_end)
    leaves = [t.leaves for t in day.trips if t.start.date() == day.date and t.returns > t.leaves]
    return _home_spans(start, max(min([end, *leaves]), start), away)


def _night_capacity_pct(spans: Sequence[tuple[datetime, datetime]], p: Params) -> float | None:
    """What the night charge can add in ``spans`` at the learned rate (None: no rate, no cap)."""
    hours = sum((end - start).total_seconds() for start, end in spans) / 3600
    if hours <= 0:
        return 0.0
    if p.night_gain_pct <= 0:
        return None
    return p.night_gain_pct if hours == NIGHT_WINDOW_HOURS else p.night_gain_pct * hours / NIGHT_WINDOW_HOURS


def _charge_end(spans: Sequence[tuple[datetime, datetime]], hours: float) -> datetime:
    """When ``hours`` of charging inside ``spans`` are done."""
    left = timedelta(hours=hours)
    for start, end in spans:
        if left <= end - start:
            return start + left
        left -= end - start
    return spans[-1][1]


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="minutes")


def _estimate(first: DaySummary, goal: float, p: Params, plug_in: datetime) -> tuple[float, float | None, str | None, bool]:
    """Tonight's best case, the car limit it used, the line that says what it assumes and whether the limit cuts it.

    Away or unplugged at plan time, the limit read is not trusted (BLE unknown, Fleet stale): no cap, the line names
    both assumptions. Otherwise a limit below a goal of 50 or more is raised to the goal by the writer, so it caps
    only where the writer leaves it. ``grid_to_pct`` never passes the goal, so a limit below it is below the goal.
    """
    charging = first.grid_kwh > 0
    if p.car_home is False or p.car_plugged is False:
        where = "away" if p.car_home is False else "not plugged in"
        line = (f"car {where} at plan time: estimate assumes plug-in at {plug_in:%H:%M}"
                " and the car limit at the goal")
        return first.grid_to_pct, None, line if charging else None, False
    limit = p.car_limit_pct
    if limit is None:
        return first.grid_to_pct, None, None, False
    if goal >= WRITER_RAISE_MIN_PCT and goal > limit:
        limit = goal
    if not charging or limit >= first.grid_to_pct:
        return first.grid_to_pct, limit, None, False
    head = f"car limit {limit:.0f}% is below the goal {goal:.0f}%"
    if limit <= first.soc_morning:
        return first.soc_morning, limit, f"{head}: the car stays at {first.soc_morning:.0f}%", True
    return limit, limit, f"{head}: the car stops at {limit:.0f}%", True


def plan(days: Sequence[Day], soc_pct: float, p: Params) -> PlanResult:
    """Tonight's night target over the horizon, with the floor, tomorrow's solar credit and the warnings."""
    if p.mode not in NIGHT_MODES:
        return PlanResult(None, None, 0.0, 0.0, (), STATUS_NO_NIGHT_CHARGE)

    night_end = p.night_end if p.night_end is not None else NIGHT_END_DEFAULT
    away = _away_intervals(days)
    by_date = {d.date: d for d in days}
    horizon = [by_date.get(dt, Day(dt)) for dt in horizon_dates(p.today, p.horizon_min_days)]
    refill_kwh = max(100.0 - p.k10_target_0800_pct, 0.0) / 100 * max(p.k10_capacity_kwh, 0.0)

    trips_pct: list[float] = []
    kwh_day: list[float] = []
    km_day: list[float] = []
    solar_hours: list[list[tuple[datetime, datetime, float]]] = []
    home_hours: list[float] = []
    car_home: list[bool] = []
    storm_day: list[bool] = []
    for index, day in enumerate(horizon):
        windows = home_windows(day.date, away)
        km = float(sum(t.km for t in day.trips))
        kwh = km * p.wh_per_km / 1000
        storm = index == 0 and (p.storm_active or p.storm_warning_tomorrow)
        midnight = datetime.combine(day.date, time.min)
        solar_span = (midnight + timedelta(hours=SOLAR_HOURS[0]), midnight + timedelta(hours=SOLAR_HOURS[1]))
        km_day.append(km)
        kwh_day.append(kwh)
        trips_pct.append(_pct(kwh, p))
        storm_day.append(storm)
        solar_hours.append([] if storm else _solar_hours(day, windows, refill_kwh, p))
        home_hours.append(_overlap_hours(windows, midnight, midnight + timedelta(days=1)))
        car_home.append(_overlap_hours(windows, *solar_span) >= 1.0)

    def room_kwh(i: int) -> float:
        floor_i = max(p.min_target_pct, trips_pct[i] + p.surplus_margin_pct)
        return max(p.solar_limit_pct - min(floor_i, p.max_target_pct), 0.0) / 100 * p.battery_kwh

    floor = max(p.min_target_pct, trips_pct[0] + p.surplus_margin_pct)
    credit_kwh = [min(sum((k for _, _, k in solar_hours[i]), 0.0), room_kwh(i)) for i in range(len(horizon))]
    credit_pct = [_pct(k, p) for k in credit_kwh]
    solar_target = max(floor, min(p.solar_limit_pct, p.night_cap_pct) - credit_pct[0])

    # Feasibility counts no solar: each later night adds at most night_gain_pct (fail-safe: more grid, never less),
    # and no more than the learned rate delivers while the car is home, before night_end and the day's first departure.
    night_spans = [_charge_spans(d, p, night_end, away) for d in horizon]
    night_caps = [_night_capacity_pct(spans, p) for spans in night_spans]
    night_gains = [p.night_gain_pct if c is None else c for c in night_caps]
    need = [min(max(p.min_target_pct, t + p.surplus_margin_pct), p.max_target_pct) for t in trips_pct]
    required = [0.0] * len(horizon)
    required[-1] = need[-1]
    for i in range(len(horizon) - 2, -1, -1):
        end_needed = max(required[i + 1] - night_gains[i + 1], 0.0)
        required[i] = min(max(need[i], end_needed + trips_pct[i]), p.max_target_pct)
    # The night cap is strict: the real need stays in trips_need, the written numbers stop at the cap.
    trips_need = min(_ceil_step(required[0], p.round_step_pct), p.max_target_pct)
    over_cap = trips_need > p.night_cap_pct
    cap = min(p.night_cap_pct, p.max_target_pct)
    target = min(_ceil_step(max(solar_target, required[0]), p.round_step_pct), cap)
    floor_out = min(_ceil_step(floor, p.round_step_pct), cap)

    rows: list[DaySummary] = []
    finish = None
    stop: tuple[float, float] | None = None
    soc = soc_pct
    for i, d in enumerate(horizon):
        morning = soc
        goal = target if i == 0 else min(_ceil_step(required[i], p.round_step_pct), cap)
        grid_pct = max(goal - morning, 0.0)
        if i > 0:
            grid_pct = max(min(grid_pct, night_gains[i]), 0.0)
        night_cap = night_caps[i]
        capped = night_cap is not None and grid_pct > night_cap
        if capped:
            grid_pct = night_cap
            if i == 0:
                stop = (morning + grid_pct, goal)
        grid_to = morning + grid_pct
        grid_start = grid_end = None
        if grid_pct > 0:
            grid_start = night_spans[i][0][0]
            if capped:
                grid_end = night_spans[i][-1][1]
            elif p.night_gain_pct > 0:
                grid_end = _charge_end(night_spans[i], grid_pct / p.night_gain_pct * NIGHT_WINDOW_HOURS)
        if i == 0:
            finish = grid_end
        solar_kwh = min(credit_kwh[i], max(max(p.solar_limit_pct, grid_to) - grid_to, 0.0) / 100 * p.battery_kwh)
        solar_to = grid_to + _pct(solar_kwh, p)
        solar_start, solar_end = _credit_span(solar_hours[i], solar_kwh)
        evening = solar_to - trips_pct[i]
        soc = max(evening, 0.0)
        forecast = None
        if d.hourly_surplus_kwh is not None:
            forecast = sum(max(float(x), 0.0) for x in d.hourly_surplus_kwh[:24])
        if trips_pct[i] + p.surplus_margin_pct > p.max_target_pct:
            note = NOTE_TRIPS_EXCEED
        elif storm_day[i]:
            note = NOTE_STORM
        elif forecast is None:
            note = NOTE_NO_FORECAST
        elif not car_home[i]:
            note = NOTE_AWAY
        elif km_day[i] == 0:
            note = NOTE_NO_TRIPS
        else:
            note = NOTE_OK
        rows.append(DaySummary(
            date=d.date.isoformat(), weekday=d.date.strftime("%a"),
            grid_kwh=_kwh(grid_pct, p), grid_start=_iso(grid_start) if grid_start else None,
            grid_end=_iso(grid_end) if grid_end else None, grid_to_pct=grid_to,
            solar_kwh=solar_kwh, solar_start=solar_start, solar_end=solar_end, solar_to_pct=solar_to,
            trips_km=km_day[i], trips_kwh=kwh_day[i], soc_morning=morning, soc_evening=evening,
            forecast_kwh=forecast, home_hours=home_hours[i], note=note, condition=d.condition,
            car_home=car_home[i],
        ))

    tonight = night_spans[0]
    plug_in = tonight[0][0] if tonight else _night_start(horizon[0].date, p)
    estimate, car_limit, estimate_line, limit_cuts = _estimate(rows[0], target, p, plug_in)
    warnings: list[str] = []
    for row in rows:
        if row.note == NOTE_TRIPS_EXCEED:
            warnings.append(f"{row.weekday}: trips exceed the battery: plan a charging stop")
    if stop is not None and not limit_cuts:
        if not tonight:
            head = "car away all night"
        elif tonight[-1][1] < _night_window(horizon[0].date, p, night_end)[1]:
            head = f"car leaves at {tonight[-1][1]:%H:%M}"
        else:
            head = f"car stops at {night_end:%H:%M}"
        warnings.append(f"{head}: up to about {stop[0]:.0f}%, goal {stop[1]:.0f}%")
    if estimate_line is not None:
        warnings.append(estimate_line)
    if over_cap:
        warnings.append(f"trips need {trips_need:.0f}%, capped at {p.night_cap_pct:.0f}%")
    if p.night_end is None:
        warnings.append(f"night end not set: the car window is taken to end at {night_end:%H:%M}")

    return PlanResult(
        target=target, floor=floor_out, credit=credit_pct[0], credit_kwh=credit_kwh[0],
        per_day=tuple(rows), status=STATUS_OK, warnings=tuple(warnings), finish=finish,
        estimate_pct=estimate, car_limit_pct=car_limit, trips_need_pct=trips_need,
    )
