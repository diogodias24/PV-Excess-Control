"""Pure parsers and formatters around the trip planner inputs (no HA imports).

Everything here takes plain values and returns plain values; a missing or malformed input gives ``None`` so the
caller can leave its credit at 0 and add a warning line.
"""
from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date, datetime, timedelta
from math import cos, pi, sin

from .trip_planner import DaySummary

POOL_PUMP_KW = 1.0
POOL_HEATER_KW = 2.8
POOL_LOAD_KW = {"Car Priority": 0.0, "Everything Together": POOL_PUMP_KW + POOL_HEATER_KW}
STORM_LEVELS = {"orange": 2, "red": 3}
STORM_TYPES = ("thunderstorm", "wind", "rain")
DEFAULT_WH_PER_KM = 170.0
LEARNED_MIN_KM = 300.0
LEARNED_MIN_PTS = 60.0
LEARNED_BAND = (100.0, 300.0)
SUN_TRIM_H = 0.5
PEAK_CLAMP_H = 0.01
MIN_SUN_SPAN_H = 0.02


def _strip_tz(value: datetime) -> datetime:
    return value.replace(tzinfo=None)


def to_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def parse_baseline(text: object) -> list[float] | None:
    """24 comma-separated kW values (one per hour); anything else is an invalid table."""
    if not isinstance(text, str):
        return None
    values = [to_float(part.strip()) for part in text.split(",")]
    if len(values) != 24 or any(v is None for v in values):
        return None
    return [float(v) for v in values if v is not None]


def parse_routine(text: object) -> list[float] | None:
    """Routine km per weekday (Mon..Sun), 7 values separated by ';'."""
    if not isinstance(text, str):
        return None
    values = [to_float(part.strip()) for part in text.split(";")]
    if len(values) != 7 or any(v is None or v < 0 for v in values):
        return None
    return [float(v) for v in values if v is not None]


def pool_load_kw(policy: str | None) -> float | None:
    """Pool load of the active policy (bell-curve model): None when the policy is unknown, so no credit is given."""
    if policy is None:
        return None
    if policy in POOL_LOAD_KW:
        return POOL_LOAD_KW[policy]
    return 0.0 if policy.startswith("Winter") else None


def wh_per_km(override: float | None, learned: object, default: float | None, battery_kwh: float) -> tuple[float, str]:
    """Wh/km and its source: owner override, then learned ("km;pts", >= 300 km and 60 pts, 100-300), then default."""
    if override is not None and override > 0:
        return override, "override"
    if isinstance(learned, str) and battery_kwh > 0:
        parts = learned.split(";")
        km = to_float(parts[0]) if parts else None
        pts = to_float(parts[1]) if len(parts) > 1 else None
        if km is not None and pts is not None and km >= LEARNED_MIN_KM and pts >= LEARNED_MIN_PTS:
            value = pts / 100 * battery_kwh * 1000 / km
            if LEARNED_BAND[0] <= value <= LEARNED_BAND[1]:
                return value, "learned"
    return (default if default is not None and default > 0 else DEFAULT_WH_PER_KM), "default"


SRC_PROVIDER = "provider"
SRC_SHAPED = "shaped"
SRC_MIXED = "mixed"
SRC_NONE = "none"


def forecast_source(sources: Collection[str]) -> str:
    """Where the hourly PV came from, for the sensor attribute: provider, shaped, mixed or none."""
    if not sources:
        return SRC_NONE
    return next(iter(sources)) if len(set(sources)) == 1 else SRC_MIXED


def sun_window(
    sunrise_h: float | None, sunset_h: float | None, trim_h: float = SUN_TRIM_H
) -> tuple[float, float] | None:
    """Production window in local hours: sunrise + trim .. sunset - trim; None without both sun times."""
    if sunrise_h is None or sunset_h is None:
        return None
    return sunrise_h + trim_h, sunset_h - trim_h


def _bell_cumulative(t: float, sunrise: float, peak: float, sunset: float, kwh: float) -> float:
    """Energy produced by hour ``t``: a half-cosine rise to ``peak`` and a half-sine fall to ``sunset``."""
    if kwh <= 0 or sunset <= sunrise or t <= sunrise:
        return 0.0
    if t >= sunset:
        return kwh
    p = min(max(peak, sunrise + PEAK_CLAMP_H), sunset - PEAK_CLAMP_H)
    amplitude = pi * kwh / (2 * (sunset - sunrise))
    rise, fall = p - sunrise, sunset - p
    if t <= p:
        return amplitude * (2 * rise / pi) * (1 - cos(pi / 2 * (t - sunrise) / rise))
    return amplitude * (2 * rise / pi) + amplitude * (2 * fall / pi) * sin(pi / 2 * (t - p) / fall)


def shaped_hourly_kwh(
    arrays: Sequence[tuple[float, float | None]], window: tuple[float, float], scale: float = 1.0
) -> dict[int, float]:
    """Hourly PV kWh by local hour from each array's daily kWh and peak hour (bell model), times ``scale``.

    ``arrays`` are (daily kWh, peak hour or None); a missing peak falls back to the middle of the window.
    An empty list or a window too short to hold a bell gives no hours.
    """
    sunrise, sunset = window
    if not arrays or sunset - sunrise < MIN_SUN_SPAN_H:
        return {}
    middle = (sunrise + sunset) / 2
    peaks = [(kwh, middle if peak is None else peak) for kwh, peak in arrays]
    return {
        hour: sum(
            _bell_cumulative(hour + 1, sunrise, peak, sunset, kwh) - _bell_cumulative(hour, sunrise, peak, sunset, kwh)
            for kwh, peak in peaks
        ) * scale
        for hour in range(24)
    }


def k10_target_0800(forecast_kwh: float | None, gates_ok: bool) -> float:
    """K10 battery target at 08:00 as the 06:15 top-up chooses it: 25 / 35 / 50 % by forecast, 35 % if unknown."""
    if forecast_kwh is None or not gates_ok:
        return 35.0
    if forecast_kwh >= 30:
        return 25.0
    if forecast_kwh >= 20:
        return 35.0
    return 50.0


def storm_warning_level(warnings: object, day: date, localize: Callable[[datetime], datetime] = _strip_tz) -> int:
    """Highest orange (2) / red (3) thunderstorm, wind or rain warning overlapping ``day`` (build 7's rule)."""
    start = datetime.combine(day, datetime.min.time())
    end = start + timedelta(days=1)
    level = 0
    if not isinstance(warnings, Sequence) or isinstance(warnings, str):
        return 0
    for w in warnings:
        if not isinstance(w, Mapping) or w.get("level") not in STORM_LEVELS or w.get("type") not in STORM_TYPES:
            continue
        onset, expires = _naive(w.get("onset"), localize), _naive(w.get("expires"), localize)
        if (onset is None or onset < end) and (expires is None or expires > start):
            level = max(level, STORM_LEVELS[w["level"]])
    return level


def _naive(value: object, localize: Callable[[datetime], datetime]) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return localize(value) if value.tzinfo else value


def hourly_surplus(
    pv_kwh_by_hour: Mapping[int, float], baseline: Sequence[float] | None, pool_kw: float | None
) -> list[float] | None:
    """Per hour max(PV - house baseline - pool load, 0) in kWh; None without hourly PV, a valid baseline or the pool."""
    if not pv_kwh_by_hour or baseline is None or pool_kw is None:
        return None
    return [max(max(pv_kwh_by_hour.get(h, 0.0), 0.0) - baseline[h] - pool_kw, 0.0) for h in range(24)]


def day_line(row: DaySummary) -> str:
    """Numbers-only line for one planned day, e.g. ``Tue 42 km 7.1 kWh``."""
    return f"{row.weekday} {row.trips_km:.0f} km {row.trips_kwh:.1f} kWh"


def status_line(row: DaySummary, stops: int, battery_kwh: float) -> str:
    """Build 7's wording for the first planned day, numbers only: "Trips Tue: 2 stop(s), 42 km, 7.1 kWh (9%)"."""
    if row.trips_km <= 0:
        return f"Trips {row.weekday}: none"
    pct = row.trips_kwh / battery_kwh * 100 if battery_kwh > 0 else 0.0
    return f"Trips {row.weekday}: {stops} stop(s), {row.trips_km:.0f} km, {row.trips_kwh:.1f} kWh ({pct:.0f}%)"


_ROW_FIELDS = (
    "date", "weekday", "grid_kwh", "grid_start", "grid_end", "grid_to_pct", "solar_kwh", "solar_start",
    "solar_end", "solar_to_pct", "trips_km", "trips_kwh", "soc_morning", "soc_evening", "forecast_kwh",
    "home_hours", "note",
)
_ROUNDING = {
    "grid_kwh": 2, "grid_to_pct": 1, "solar_kwh": 2, "solar_to_pct": 1, "trips_km": 1, "trips_kwh": 2,
    "soc_morning": 1, "soc_evening": 1, "forecast_kwh": 2, "home_hours": 1,
}


def day_row(row: DaySummary) -> dict[str, object]:
    """One element of the ``days`` attribute: the agreed fields, numbers and times only, rounded to keep it small."""
    out: dict[str, object] = {}
    for name in _ROW_FIELDS:
        value = getattr(row, name)
        out[name] = round(value, _ROUNDING[name]) if name in _ROUNDING and value is not None else value
    return out
