"""Tests for the pure trip planner input parsers and formatters (synthetic data only)."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from custom_components.pv_excess_control.trip_inputs import (
    day_line,
    day_row,
    hourly_surplus,
    k10_target_0800,
    parse_baseline,
    parse_routine,
    pool_load_kw,
    status_line,
    storm_warning_level,
    to_float,
    wh_per_km,
)
from custom_components.pv_excess_control.trip_planner import DaySummary

BASELINE = ",".join(["0.5"] * 24)


def _row(**over) -> DaySummary:
    base = dict(
        date="2026-01-06", weekday="Tue", grid_kwh=12.3456, grid_start="2026-01-05T22:00", grid_end="2026-01-06T03:00",
        grid_to_pct=61.234, solar_kwh=4.0, solar_start="2026-01-06T11:00", solar_end="2026-01-06T14:00",
        solar_to_pct=70.0, trips_km=42.04, trips_kwh=7.1234, soc_morning=30.55, soc_evening=55.0, forecast_kwh=18.499,
        home_hours=15.04, note="ok",
    )
    base.update(over)
    return DaySummary(**base)


class TestToFloat:
    @pytest.mark.parametrize("value, expected", [("3.5", 3.5), (2, 2.0), (" 4 ", 4.0)])
    def test_numbers(self, value, expected):
        assert to_float(value) == expected

    @pytest.mark.parametrize("value", [None, "", "unknown", "abc", "nan", "inf", float("nan"), float("inf")])
    def test_not_numbers(self, value):
        assert to_float(value) is None


class TestParsers:
    def test_baseline_ok(self):
        assert parse_baseline(BASELINE) == [0.5] * 24

    @pytest.mark.parametrize("text", [None, "", "unknown", ",".join(["1"] * 23), ",".join(["1"] * 25), "a," * 23 + "1"])
    def test_baseline_invalid(self, text):
        assert parse_baseline(text) is None

    def test_routine_ok(self):
        assert parse_routine("0;5;0;12.5;0;0;3") == [0, 5, 0, 12.5, 0, 0, 3]

    @pytest.mark.parametrize("text", [None, "", "1;2;3", "1;2;3;4;5;6;x", "1;2;3;4;5;6;-1", "1;2;3;4;5;6;7;8"])
    def test_routine_invalid(self, text):
        assert parse_routine(text) is None


class TestPool:
    def test_known_policies(self):
        assert pool_load_kw("Car Priority") == 0.0
        assert pool_load_kw("Everything Together") == pytest.approx(3.8)
        assert pool_load_kw("Winter heating") == 0.0

    @pytest.mark.parametrize("policy", [None, "", "Something else"])
    def test_unknown_policy_gives_no_credit(self, policy):
        assert pool_load_kw(policy) is None


class TestWhPerKm:
    def test_override_wins(self):
        assert wh_per_km(150.0, "1000;100", 170.0, 75.0) == (150.0, "override")

    def test_learned_in_band(self):
        value, source = wh_per_km(0.0, "400;80", 170.0, 75.0)
        assert source == "learned"
        assert value == pytest.approx(80 / 100 * 75 * 1000 / 400)

    @pytest.mark.parametrize("learned", ["299;80", "400;59", "400;5", "400;400", "x;y", "400", None, ""])
    def test_learned_rejected_falls_back_to_default(self, learned):
        assert wh_per_km(None, learned, 160.0, 75.0) == (160.0, "default")

    @pytest.mark.parametrize("learned, cap, expected", [
        ("300;60", 50.0, 100.0),   # the lower edge of the 100-300 band is accepted
        ("400;60", 200.0, 300.0),  # the upper edge too
        ("300;60", 140.0, 280.0),  # inside the band, above 250
    ])
    def test_learned_band_edges_are_inclusive(self, learned, cap, expected):
        assert wh_per_km(None, learned, 170.0, cap) == (pytest.approx(expected), "learned")

    @pytest.mark.parametrize("learned, cap", [("300;60", 49.0), ("400;60", 201.0)])
    def test_learned_just_outside_the_band_is_rejected(self, learned, cap):
        assert wh_per_km(None, learned, 170.0, cap) == (170.0, "default")

    def test_builtin_default_when_helper_missing(self):
        assert wh_per_km(None, None, None, 75.0) == (170.0, "default")
        assert wh_per_km(None, None, 0.0, 75.0) == (170.0, "default")


class TestK10Target:
    @pytest.mark.parametrize("forecast, expected", [(35, 25.0), (30, 25.0), (25, 35.0), (20, 35.0), (10, 50.0)])
    def test_bands(self, forecast, expected):
        assert k10_target_0800(forecast, True) == expected

    def test_unknown_forecast_is_35(self):
        assert k10_target_0800(None, True) == 35.0
        assert k10_target_0800(40.0, False) == 35.0


class TestStormWarning:
    DAY = date(2026, 1, 6)

    def _w(self, level="orange", kind="wind", onset="2026-01-06T06:00:00", expires="2026-01-06T20:00:00"):
        return {"level": level, "type": kind, "onset": onset, "expires": expires}

    def test_orange_overlapping_day(self):
        assert storm_warning_level([self._w()], self.DAY) == 2

    def test_red_is_three(self):
        assert storm_warning_level([self._w("red"), self._w("orange")], self.DAY) == 3

    @pytest.mark.parametrize("warning", [
        {"level": "yellow", "type": "wind", "onset": "2026-01-06T06:00:00", "expires": "2026-01-06T20:00:00"},
        {"level": "orange", "type": "snow", "onset": "2026-01-06T06:00:00", "expires": "2026-01-06T20:00:00"},
        {"level": "orange", "type": "wind", "onset": "2026-01-07T00:00:00", "expires": "2026-01-07T20:00:00"},
        {"level": "orange", "type": "wind", "onset": "2026-01-05T00:00:00", "expires": "2026-01-06T00:00:00"},
    ])
    def test_not_counted(self, warning):
        assert storm_warning_level([warning], self.DAY) == 0

    def test_open_ended_warning_counts(self):
        assert storm_warning_level([self._w(onset=None, expires=None)], self.DAY) == 2

    def test_bad_input_is_zero(self):
        assert storm_warning_level("orange", self.DAY) == 0
        assert storm_warning_level(None, self.DAY) == 0
        assert storm_warning_level(["x", 3], self.DAY) == 0

    def test_timezone_aware_times_use_the_localiser(self):
        late = self._w(onset="2026-01-05T23:30:00+00:00", expires="2026-01-05T23:59:00+00:00")
        assert storm_warning_level([late], self.DAY, lambda dt: dt.astimezone(timezone.utc).replace(tzinfo=None)) == 0
        assert storm_warning_level([late], date(2026, 1, 5), lambda dt: dt.astimezone(timezone.utc).replace(
            tzinfo=None)) == 2

    def test_datetime_objects_accepted(self):
        w = self._w(onset=datetime(2026, 1, 6, 6), expires=datetime(2026, 1, 6, 20))
        assert storm_warning_level([w], self.DAY) == 2


class TestHourlySurplus:
    def test_surplus_after_baseline_and_pool(self):
        pv = {10: 3.0, 11: 4.0, 12: 0.2}
        out = hourly_surplus(pv, [0.5] * 24, 1.0)
        assert out is not None and len(out) == 24
        assert out[10] == pytest.approx(1.5)
        assert out[11] == pytest.approx(2.5)
        assert out[12] == 0.0  # never negative
        assert out[3] == 0.0

    def test_each_hour_uses_its_own_baseline_value(self):
        baseline = [float(h) / 10 for h in range(24)]
        out = hourly_surplus({h: 5.0 for h in range(24)}, baseline, 0.5)
        assert out == [pytest.approx(5.0 - h / 10 - 0.5) for h in range(24)]

    @pytest.mark.parametrize("pv, baseline, pool", [
        ({}, [0.5] * 24, 0.0), ({10: 3.0}, None, 0.0), ({10: 3.0}, [0.5] * 24, None),
    ])
    def test_missing_input_gives_none(self, pv, baseline, pool):
        assert hourly_surplus(pv, baseline, pool) is None


class TestFormatting:
    def test_day_line_numbers_only(self):
        assert day_line(_row()) == "Tue 42 km 7.1 kWh"

    def test_status_line_with_trips(self):
        assert status_line(_row(), 2, 75.0) == "Trips Tue: 2 stop(s), 42 km, 7.1 kWh (9%)"

    def test_status_line_without_trips(self):
        assert status_line(_row(trips_km=0.0, trips_kwh=0.0), 0, 75.0) == "Trips Tue: none"

    def test_status_line_zero_battery_does_not_divide(self):
        assert status_line(_row(), 1, 0.0).endswith("(0%)")

    def test_day_row_has_the_agreed_fields_in_order(self):
        row = day_row(_row())
        assert list(row) == [
            "date", "weekday", "grid_kwh", "grid_start", "grid_end", "grid_to_pct", "solar_kwh", "solar_start",
            "solar_end", "solar_to_pct", "trips_km", "trips_kwh", "soc_morning", "soc_evening", "forecast_kwh",
            "home_hours", "note",
        ]

    def test_day_row_rounds_each_field_to_its_own_places(self):
        row = day_row(_row(trips_km=42.46, home_hours=15.04, soc_morning=30.57, forecast_kwh=18.499))
        assert row["trips_km"] == 42.5
        assert row["trips_kwh"] == 7.12
        assert row["home_hours"] == 15.0
        assert row["soc_morning"] == 30.6
        assert row["forecast_kwh"] == 18.5
        assert row["solar_kwh"] == 4.0 and row["grid_to_pct"] == 61.2

    def test_day_row_rounds_and_keeps_none(self):
        row = day_row(_row(forecast_kwh=None, grid_start=None, grid_end=None))
        assert row["grid_kwh"] == 12.35
        assert row["grid_to_pct"] == 61.2
        assert row["trips_km"] == 42.0
        assert row["forecast_kwh"] is None
        assert row["grid_start"] is None
        assert row["note"] == "ok"
