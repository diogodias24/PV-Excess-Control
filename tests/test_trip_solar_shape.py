"""the bell-curve PV model the trip planner falls back on when the provider has no hourly data.

Pure functions, synthetic numbers only. The reference values are the Jinja macro of the live advice automation
evaluated by hand for a 07:30..16:30 window.
"""
from __future__ import annotations

import pytest

from custom_components.pv_excess_control.trip_inputs import (
    SRC_MIXED,
    SRC_NONE,
    SRC_PROVIDER,
    SRC_SHAPED,
    _bell_cumulative,
    forecast_source,
    shaped_hourly_kwh,
    sun_window,
)

WINDOW = (7.5, 16.5)


class TestSunWindow:
    def test_trimmed_by_half_an_hour_each_side(self):
        assert sun_window(7.0, 17.0) == (7.5, 16.5)

    def test_custom_trim(self):
        assert sun_window(7.0, 17.0, 1.0) == (8.0, 16.0)

    @pytest.mark.parametrize("rise, sett", [(None, 17.0), (7.0, None), (None, None)])
    def test_missing_sun_time_gives_no_window(self, rise, sett):
        assert sun_window(rise, sett) is None


class TestBellCumulative:
    @pytest.mark.parametrize("t, expected", [(7.5, 0.0), (3.0, 0.0), (16.5, 10.0), (20.0, 10.0)])
    def test_zero_before_sunrise_all_after_sunset(self, t, expected):
        assert _bell_cumulative(t, 7.5, 12.0, 16.5, 10.0) == expected

    @pytest.mark.parametrize("t, expected", [(8.01, 0.009999999999999785), (8.015, 0.01785398082490306),
                                             (8.5, 0.7789289335875741)])
    def test_a_peak_before_sunrise_is_moved_to_just_after_it(self, t, expected):
        # peak clamped to sunrise + 0.01 h (values from the bell-curve macro)
        assert _bell_cumulative(t, 8.0, 0.0, 18.0, 10.0) == pytest.approx(expected, abs=1e-12)

    @pytest.mark.parametrize("t, expected", [(17.99, 9.989999999999997), (17.985, 9.982146019175097),
                                             (17.5, 9.221071066412426)])
    def test_a_peak_after_sunset_is_moved_to_just_before_it(self, t, expected):
        assert _bell_cumulative(t, 8.0, 30.0, 18.0, 10.0) == pytest.approx(expected, abs=1e-12)

    @pytest.mark.parametrize("t", [10.0, 12.0, 20.0])
    def test_an_empty_window_produces_nothing_at_any_time(self, t):
        assert _bell_cumulative(t, 12.0, 12.0, 12.0, 5.0) == 0.0

    def test_half_a_cosine_up_and_half_a_sine_down_meet_at_the_peak(self):
        # a = pi*10/18; at the peak: a*(2*4.5/pi) = 10*4.5/9 = 5 kWh (the peak is the middle of the window)
        assert _bell_cumulative(12.0, 7.5, 12.0, 16.5, 10.0) == pytest.approx(5.0)

    def test_rising_side_value(self):
        # t=9: a*(2*4.5/pi)*(1-cos(pi/2*1.5/4.5)) = 5*(1-cos(pi/6))
        assert _bell_cumulative(9.0, 7.5, 12.0, 16.5, 10.0) == pytest.approx(5 * (1 - 0.8660254037844386))

    def test_falling_side_value(self):
        # t=15: 5 + 5*sin(pi/2*3/4.5) = 5 + 5*sin(pi/3)
        assert _bell_cumulative(15.0, 7.5, 12.0, 16.5, 10.0) == pytest.approx(5 + 5 * 0.8660254037844386)

    def test_a_late_peak_shifts_the_energy_later(self):
        early = _bell_cumulative(12.0, 7.5, 10.0, 16.5, 10.0)
        late = _bell_cumulative(12.0, 7.5, 14.0, 16.5, 10.0)
        assert early > late

    @pytest.mark.parametrize("kwh", [0.0, -3.0])
    def test_no_energy_means_no_curve(self, kwh):
        assert _bell_cumulative(12.0, 7.5, 12.0, 16.5, kwh) == 0.0

    def test_an_empty_window_gives_nothing(self):
        assert _bell_cumulative(12.0, 16.5, 12.0, 7.5, 10.0) == 0.0
        assert _bell_cumulative(12.0, 12.0, 12.0, 12.0, 10.0) == 0.0

    @pytest.mark.parametrize("peak, expected_peak", [(3.0, 7.51), (20.0, 16.49), (12.0, 12.0)])
    def test_the_peak_is_kept_inside_the_window(self, peak, expected_peak):
        assert _bell_cumulative(12.0, 7.5, peak, 16.5, 10.0) == pytest.approx(
            _bell_cumulative(12.0, 7.5, expected_peak, 16.5, 10.0))


class TestShapedHourly:
    def test_hours_are_the_differences_of_the_cumulative_curve(self):
        hours = shaped_hourly_kwh([(10.0, 12.0)], WINDOW)
        assert hours[8] == pytest.approx(_bell_cumulative(9, 7.5, 12.0, 16.5, 10.0)
                                         - _bell_cumulative(8, 7.5, 12.0, 16.5, 10.0))
        assert hours[7] == pytest.approx(_bell_cumulative(8, 7.5, 12.0, 16.5, 10.0))
        assert hours[16] == pytest.approx(10.0 - _bell_cumulative(16, 7.5, 12.0, 16.5, 10.0))

    def test_all_24_hours_and_nothing_at_night(self):
        hours = shaped_hourly_kwh([(10.0, 12.0)], WINDOW)
        assert sorted(hours) == list(range(24))
        assert all(hours[h] == 0.0 for h in (0, 3, 6, 17, 20, 23))
        assert all(hours[h] > 0 for h in range(7, 17))

    @pytest.mark.parametrize("arrays", [
        [(10.0, 12.0)], [(6.0, 11.5), (4.0, 12.5)], [(6.0, None), (4.0, None)], [(0.0, 12.0), (7.5, 13.0)]])
    def test_the_hours_add_up_to_the_daily_kwh(self, arrays):
        total = sum(shaped_hourly_kwh(arrays, WINDOW).values())
        assert total == pytest.approx(sum(kwh for kwh, _ in arrays), abs=1e-9)

    def test_two_arrays_add_their_own_curves(self):
        both = shaped_hourly_kwh([(6.0, 11.0), (4.0, 13.0)], WINDOW)
        one = shaped_hourly_kwh([(6.0, 11.0)], WINDOW)
        other = shaped_hourly_kwh([(4.0, 13.0)], WINDOW)
        assert both == {h: pytest.approx(one[h] + other[h]) for h in range(24)}

    def test_one_array_carries_only_its_own_energy(self):
        assert sum(shaped_hourly_kwh([(4.0, 13.0)], WINDOW).values()) == pytest.approx(4.0)

    def test_scale_multiplies_every_hour(self):
        base = shaped_hourly_kwh([(10.0, 12.0)], WINDOW)
        scaled = shaped_hourly_kwh([(10.0, 12.0)], WINDOW, 0.8)
        assert scaled == {h: pytest.approx(base[h] * 0.8) for h in range(24)}
        assert sum(scaled.values()) == pytest.approx(8.0)

    def test_scale_defaults_to_one(self):
        assert sum(shaped_hourly_kwh([(10.0, 12.0)], WINDOW).values()) == pytest.approx(10.0)

    def test_a_missing_peak_falls_back_to_the_middle_of_the_window(self):
        assert shaped_hourly_kwh([(10.0, None)], WINDOW) == shaped_hourly_kwh([(10.0, 12.0)], WINDOW)

    def test_each_array_falls_back_on_its_own(self):
        mixed = shaped_hourly_kwh([(6.0, None), (4.0, 14.0)], WINDOW)
        assert mixed == {
            h: pytest.approx(shaped_hourly_kwh([(6.0, 12.0)], WINDOW)[h] + shaped_hourly_kwh([(4.0, 14.0)], WINDOW)[h])
            for h in range(24)}

    def test_hours_match_the_live_advice_automation(self):
        # pv list of automation "Solar advice: tomorrow forecast and car charging" (rounded to 4 decimals there)
        # for window 7.6..17.1, peaks 12.3 and 13.1, daily 18.0 and 11.5 kWh, scale 0.85
        daylight = [0.1044, 1.1555, 2.3255, 3.2627, 3.8741, 4.1003, 3.913, 3.2628, 2.2032, 0.8662, 0.0073]
        live = [0.0] * 7 + daylight + [0.0] * 6
        hours = shaped_hourly_kwh([(18.0, 12.3), (11.5, 13.1)], (7.6, 17.1), 0.85)
        assert [hours[h] for h in range(24)] == [pytest.approx(v, abs=5e-5) for v in live]

    def test_no_arrays_no_hours(self):
        assert shaped_hourly_kwh([], WINDOW) == {}

    @pytest.mark.parametrize("window", [(16.5, 7.5), (12.0, 12.0), (12.0, 12.015)])
    def test_a_window_too_short_for_a_bell_gives_no_hours(self, window):
        assert shaped_hourly_kwh([(10.0, 12.0)], window) == {}

    @pytest.mark.parametrize("window", [(0.0, 0.02), (12.0, 12.025)])
    def test_a_window_of_the_minimum_span_or_more_still_gets_its_energy(self, window):
        assert sum(shaped_hourly_kwh([(10.0, 12.0)], window).values()) == pytest.approx(10.0)

    def test_the_shortest_usable_window_still_adds_up(self):
        hours = shaped_hourly_kwh([(10.0, 12.0)], (12.0, 12.05))
        assert sum(hours.values()) == pytest.approx(10.0)

    def test_a_window_across_one_hour_boundary_puts_energy_in_both_hours(self):
        hours = shaped_hourly_kwh([(10.0, 12.0)], (11.5, 12.5))
        assert hours[11] == pytest.approx(5.0) and hours[12] == pytest.approx(5.0)


class TestForecastSource:
    @pytest.mark.parametrize("sources, expected", [
        (set(), SRC_NONE), ({SRC_PROVIDER}, SRC_PROVIDER), ({SRC_SHAPED}, SRC_SHAPED),
        ({SRC_PROVIDER, SRC_SHAPED}, SRC_MIXED)])
    def test_source_names(self, sources, expected):
        assert forecast_source(sources) == expected

    def test_the_names_are_plain_tokens(self):
        assert (SRC_PROVIDER, SRC_SHAPED, SRC_MIXED, SRC_NONE) == ("provider", "shaped", "mixed", "none")
