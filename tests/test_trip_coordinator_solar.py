"""the trip planner's hourly PV when the provider sensor has no ``watts`` (HA 2026.11): the bell-curve model.

Real Home Assistant test instance, synthetic sensor values only. NOW is Monday 20:55 (the planned day is Tuesday,
Jan 6, which reads the ``tomorrow`` sensors); MORNING is Tuesday 08:00 (the planned day is today).
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from homeassistant.core import HomeAssistant

from custom_components.pv_excess_control.const import CONF_FORECAST_PROVIDER
from custom_components.pv_excess_control.sensor import TripNightTargetSensor
from custom_components.pv_excess_control.trip_coordinator import (
    E_ARRAYS_TODAY,
    E_ARRAYS_TOMORROW,
    E_FORECAST_SCALE,
    E_PEAKS_TODAY,
    E_PEAKS_TOMORROW,
    E_SUN,
)
from custom_components.pv_excess_control.trip_inputs import shaped_hourly_kwh
from custom_components.pv_excess_control.trip_planner import NOTE_NO_FORECAST
from tests.test_trip_coordinator import FORECAST, NOW, _make, _no_waze_unload, _set_states  # noqa: F401

MORNING = datetime(2026, 1, 6, 8, 0, tzinfo=timezone.utc)
JAN6, JAN7 = date(2026, 1, 6), date(2026, 1, 7)
NO_HOURLY = "No hourly solar forecast: no solar credit."
SUN = {"next_rising": "2026-01-06T07:00:00+00:00", "next_setting": "2026-01-06T17:00:00+00:00"}
WINDOW = (7.5, 16.5)


def _sun(hass: HomeAssistant, **attrs) -> None:
    hass.states.async_set(E_SUN, "below_horizon", attrs or SUN)


def _arrays(hass: HomeAssistant, entities, values, peaks_entities, peaks) -> None:
    for entity, value in zip(entities, values):
        hass.states.async_set(entity, str(value))
    for entity, peak in zip(peaks_entities, peaks):
        hass.states.async_set(entity, peak)


def _tomorrow(
    hass: HomeAssistant, values=(18.0, 12.0), peaks=("2026-01-06T11:30:00+00:00", "2026-01-06T12:30:00+00:00")
):
    _arrays(hass, E_ARRAYS_TOMORROW, values, E_PEAKS_TOMORROW, peaks)


def _today(hass: HomeAssistant, values=(9.0, 6.0), peaks=("2026-01-06T11:00:00+00:00", "2026-01-06T13:00:00+00:00")):
    _arrays(hass, E_ARRAYS_TODAY, values, E_PEAKS_TODAY, peaks)


async def _shaped(hass: HomeAssistant, **entry_over):
    """A coordinator whose provider has no hours, with the sun and tomorrow's arrays in place."""
    coord, fakes = await _make(hass, **{CONF_FORECAST_PROVIDER: "none", **entry_over})
    _sun(hass)
    _tomorrow(hass)
    return coord, fakes


@pytest.fixture
def seen(monkeypatch):
    from custom_components.pv_excess_control import trip_coordinator
    calls: list[tuple] = []
    real = trip_coordinator.plan

    def spy(days, soc, params):
        calls.append((days, soc, params))
        return real(days, soc, params)

    monkeypatch.setattr(trip_coordinator, "plan", spy)
    return calls


class TestTheLiveCase:
    async def test_a_sunny_day_without_provider_hours_gives_credit_and_a_forecast(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        snap = await coord._async_compute(NOW)
        assert snap.has_plan
        assert snap.result.credit_kwh > 0 and snap.result.credit > 0
        assert snap.days[0]["forecast_kwh"] is not None and snap.days[0]["forecast_kwh"] > 0
        assert snap.inputs["forecast_source"] == "shaped"
        assert NO_HOURLY not in snap.warnings

    async def test_the_same_day_gets_no_credit_when_the_arrays_are_gone(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        for entity in E_ARRAYS_TOMORROW:
            hass.states.async_remove(entity)
        snap = await coord._async_compute(NOW)
        assert snap.has_plan and snap.result.credit_kwh == 0
        assert snap.days[0]["forecast_kwh"] is None
        assert "Solar array forecast unavailable: no solar credit." in snap.warnings
        assert NO_HOURLY in snap.warnings
        assert snap.inputs["forecast_source"] == "none"

    async def test_the_credit_lowers_the_target_against_a_day_without_it(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        sunny = await coord._async_compute(NOW)
        for entity in E_ARRAYS_TOMORROW:
            hass.states.async_remove(entity)
        dark = await coord._async_compute(NOW)
        assert sunny.target < dark.target

    async def test_the_source_reaches_the_sensor_attributes(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        coord.data = await coord._async_compute(NOW)
        assert TripNightTargetSensor(coord).extra_state_attributes["forecast_source"] == "shaped"
        assert coord.data.inputs["forecast_source"] in ("provider", "shaped", "mixed", "none")

    async def test_the_surplus_handed_to_the_planner_is_pv_minus_house_minus_pool(self, hass: HomeAssistant, seen):
        coord, _ = await _shaped(hass)
        await coord._async_compute(NOW)
        pv = shaped_hourly_kwh([(18.0, 11.5), (12.0, 12.5)], WINDOW)
        surplus = seen[-1][0][0].hourly_surplus_kwh
        assert surplus == [pytest.approx(max(pv[h] - 0.5, 0.0)) for h in range(24)]  # baseline 0.5 kW, pool 0


class TestNoData:
    @pytest.mark.parametrize("state", ["unavailable", "unknown", "garbage", ""])
    async def test_a_bad_array_state_is_a_missing_array(self, hass: HomeAssistant, state):
        coord, _ = await _shaped(hass)
        for entity in E_ARRAYS_TOMORROW:
            hass.states.async_set(entity, state)
        snap = await coord._async_compute(NOW)
        assert snap.result.credit_kwh == 0 and snap.days[0]["forecast_kwh"] is None
        assert "Solar array forecast unavailable: no solar credit." in snap.warnings

    @pytest.mark.parametrize("attrs", [
        {}, {"next_rising": SUN["next_rising"]}, {"next_setting": SUN["next_setting"]},
        {"next_rising": "soon", "next_setting": "later"},
        {"next_rising": "2026-13-45T07:00:00", "next_setting": SUN["next_setting"]},
        {"next_rising": 7, "next_setting": None}])
    async def test_missing_or_broken_sun_times_give_no_credit(self, hass: HomeAssistant, attrs):
        coord, _ = await _shaped(hass)
        hass.states.async_set(E_SUN, "above_horizon", attrs)
        snap = await coord._async_compute(NOW)
        assert snap.result.credit_kwh == 0 and snap.days[0]["forecast_kwh"] is None
        assert "Sunrise or sunset unavailable: no solar credit." in snap.warnings
        assert NO_HOURLY in snap.warnings

    async def test_no_sun_entity_gives_no_credit(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        hass.states.async_remove(E_SUN)
        snap = await coord._async_compute(NOW)
        assert snap.result.credit_kwh == 0
        assert "Sunrise or sunset unavailable: no solar credit." in snap.warnings

    async def test_a_polar_day_without_a_window_gives_no_credit(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        _sun(hass, next_rising="2026-01-06T12:00:00+00:00", next_setting="2026-01-06T12:30:00+00:00")
        snap = await coord._async_compute(NOW)
        assert snap.result.credit_kwh == 0 and NO_HOURLY in snap.warnings
        assert snap.inputs["forecast_source"] == "none"

    async def test_zero_energy_is_a_forecast_of_zero_not_a_missing_one(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        _tomorrow(hass, values=(0.0, 0.0))
        snap = await coord._async_compute(NOW)
        assert snap.days[0]["forecast_kwh"] == 0.0
        assert snap.result.credit_kwh == 0 and NO_HOURLY not in snap.warnings

    async def test_a_negative_array_adds_nothing(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        _tomorrow(hass, values=(-3.0, 12.0))
        hours, note = coord._shaped_day(1)
        assert sum(hours.values()) == pytest.approx(12.0) and note is None

    async def test_every_gate_still_wins_over_the_forecast(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        _set_states(hass, **{"binary_sensor.k10_storm_active": "on"})
        snap = await coord._async_compute(NOW)
        assert snap.result.credit_kwh == 0
        _set_states(hass, **{"input_text.solar_advice_baseline_kw": "1,2"})
        snap = await coord._async_compute(NOW)
        assert snap.result.credit_kwh == 0 and snap.days[0]["forecast_kwh"] is None
        assert "Baseline table invalid: no solar credit." in snap.warnings


class TestArrays:
    async def test_both_arrays_add_up_to_the_daily_total(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        hours, note = coord._shaped_day(1)
        assert note is None
        assert sum(hours.values()) == pytest.approx(30.0, abs=1e-9)
        assert hours == {h: pytest.approx(v) for h, v in shaped_hourly_kwh(
            [(18.0, 11.5), (12.0, 12.5)], WINDOW).items()}

    @pytest.mark.parametrize("gone, kept, kwh", [(1, 0, 18.0), (0, 1, 12.0)])
    async def test_one_array_gives_partial_credit_and_says_so(self, hass: HomeAssistant, gone, kept, kwh):
        coord, _ = await _shaped(hass)
        hass.states.async_remove(E_ARRAYS_TOMORROW[gone])
        hours, note = coord._shaped_day(1)
        assert sum(hours.values()) == pytest.approx(kwh)
        assert note == "1 of 2 solar arrays unavailable: partial credit."
        snap = await coord._async_compute(NOW)
        assert note in snap.warnings and snap.days[0]["forecast_kwh"] > 0
        assert snap.inputs["forecast_source"] == "shaped"

    async def test_the_partial_credit_note_is_for_the_first_day_only(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        _today(hass)
        hass.states.async_remove(E_ARRAYS_TODAY[0])
        snap = await coord._async_compute(NOW)  # horizon starts tomorrow: today's sensors are not read
        assert not any("solar arrays unavailable" in w for w in snap.warnings)

    async def test_each_array_has_its_own_peak(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        hours, _ = coord._shaped_day(1)
        _tomorrow(hass, peaks=("2026-01-06T12:30:00+00:00", "2026-01-06T11:30:00+00:00"))
        swapped, _ = coord._shaped_day(1)
        assert swapped != hours
        assert swapped == {h: pytest.approx(v) for h, v in shaped_hourly_kwh(
            [(18.0, 12.5), (12.0, 11.5)], WINDOW).items()}


class TestPeakTime:
    @pytest.mark.parametrize("peak", ["unknown", "unavailable", "garbage", "", "2026-13-45T10:00:00"])
    async def test_a_missing_peak_falls_back_to_the_middle_of_the_window(self, hass: HomeAssistant, peak):
        coord, _ = await _shaped(hass)
        _tomorrow(hass, peaks=(peak, peak))
        hours, note = coord._shaped_day(1)
        assert note is None
        expected = shaped_hourly_kwh([(18.0, None), (12.0, None)], WINDOW)
        assert hours == {h: pytest.approx(v) for h, v in expected.items()}
        assert sum(hours.values()) == pytest.approx(30.0)

    async def test_one_missing_peak_does_not_disturb_the_other(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        _tomorrow(hass, peaks=("unknown", "2026-01-06T13:30:00+00:00"))
        hours, _ = coord._shaped_day(1)
        expected = shaped_hourly_kwh([(18.0, None), (12.0, 13.5)], WINDOW)
        assert hours == {h: pytest.approx(v) for h, v in expected.items()}

    async def test_a_missing_peak_still_gives_credit(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        _tomorrow(hass, peaks=("unknown", "unknown"))
        snap = await coord._async_compute(NOW)
        assert snap.result.credit_kwh > 0 and snap.inputs["forecast_source"] == "shaped"

    async def test_peak_and_sun_times_are_read_in_home_time(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        await hass.config.async_set_time_zone("Europe/Berlin")  # UTC+1 in January
        hours, _ = coord._shaped_day(1)
        assert hours == {h: pytest.approx(v) for h, v in shaped_hourly_kwh(
            [(18.0, 12.5), (12.0, 13.5)], (8.5, 17.5)).items()}

    async def test_a_peak_without_a_zone_is_taken_as_home_time(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        _tomorrow(hass, peaks=("2026-01-06T10:30:00", "2026-01-06T13:15:30"))
        hours, _ = coord._shaped_day(1)
        assert hours == {h: pytest.approx(v) for h, v in shaped_hourly_kwh(
            [(18.0, 10.5), (12.0, 13 + 15 / 60 + 30 / 3600)], WINDOW).items()}


class TestTimes:
    async def test_a_datetime_object_is_read_like_its_text(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        moment = datetime(2026, 1, 6, 11, 30, 15, tzinfo=timezone.utc)
        assert coord._local_time(moment) == moment
        assert coord._local_time(moment.isoformat()) == moment
        assert coord._hours(moment) == pytest.approx(11 + 30 / 60 + 15 / 3600)

    @pytest.mark.parametrize("value", [None, 7, "", "garbage", "2026-13-45T10:00:00"])
    async def test_anything_else_is_no_time(self, hass: HomeAssistant, value):
        coord, _ = await _shaped(hass)
        assert coord._local_time(value) is None

    async def test_sunrise_and_sunset_are_read_in_home_time(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        _sun(hass, next_rising="2026-01-06T07:15:00+00:00", next_setting="2026-01-06T16:45:30+00:00")
        assert coord._sun_hours() == pytest.approx((7.25, 16 + 45 / 60 + 30 / 3600))
        await hass.config.async_set_time_zone("Europe/Berlin")
        assert coord._sun_hours() == pytest.approx((8.25, 17 + 45 / 60 + 30 / 3600))


class TestScale:
    @pytest.mark.parametrize("scale, total", [("0.5", 15.0), ("1", 30.0), ("1.2", 36.0), ("0", 0.0)])
    async def test_the_forecast_scale_helper_is_applied(self, hass: HomeAssistant, scale, total):
        coord, _ = await _shaped(hass)
        hass.states.async_set(E_FORECAST_SCALE, scale)
        hours, _ = coord._shaped_day(1)
        assert sum(hours.values()) == pytest.approx(total)

    @pytest.mark.parametrize("state", ["unknown", "unavailable", "garbage"])
    async def test_a_missing_scale_means_1(self, hass: HomeAssistant, state):
        coord, _ = await _shaped(hass)
        hass.states.async_set(E_FORECAST_SCALE, state)
        hours, _ = coord._shaped_day(1)
        assert sum(hours.values()) == pytest.approx(30.0)

    async def test_no_scale_entity_means_1(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        assert sum(coord._shaped_day(1)[0].values()) == pytest.approx(30.0)

    async def test_a_smaller_scale_gives_less_credit(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        full = await coord._async_compute(NOW)
        hass.states.async_set(E_FORECAST_SCALE, "0.3")
        less = await coord._async_compute(NOW)
        assert less.result.credit_kwh < full.result.credit_kwh
        assert less.days[0]["forecast_kwh"] < full.days[0]["forecast_kwh"]


class TestWhichDay:
    async def test_a_morning_run_plans_today_from_the_today_sensors(self, hass: HomeAssistant, seen):
        coord, _ = await _shaped(hass)
        _today(hass)
        await coord._async_compute(MORNING)
        today_row, tomorrow_row = seen[-1][0][0], seen[-1][0][1]
        assert (today_row.date, tomorrow_row.date) == (JAN6, JAN7)
        today_pv = shaped_hourly_kwh([(9.0, 11.0), (6.0, 13.0)], WINDOW)
        tomorrow_pv = shaped_hourly_kwh([(18.0, 11.5), (12.0, 12.5)], WINDOW)
        assert today_row.hourly_surplus_kwh == [pytest.approx(max(today_pv[h] - 0.5, 0.0)) for h in range(24)]
        assert tomorrow_row.hourly_surplus_kwh == [pytest.approx(max(tomorrow_pv[h] - 0.5, 0.0)) for h in range(24)]

    async def test_an_evening_run_does_not_read_the_today_sensors(self, hass: HomeAssistant, seen):
        coord, _ = await _shaped(hass)
        _today(hass, values=(30.0, 20.0))
        await coord._async_compute(NOW)
        tomorrow_pv = shaped_hourly_kwh([(18.0, 11.5), (12.0, 12.5)], WINDOW)
        assert seen[-1][0][0].hourly_surplus_kwh == [pytest.approx(max(tomorrow_pv[h] - 0.5, 0.0)) for h in range(24)]

    async def test_days_after_tomorrow_have_no_forecast(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        snap = await coord._async_compute(NOW)
        rows = {r["date"]: r for r in snap.days}
        assert rows["2026-01-06"]["forecast_kwh"] is not None
        assert all(rows[d]["forecast_kwh"] is None for d in rows if d != "2026-01-06")
        assert rows["2026-01-08"]["note"] == NOTE_NO_FORECAST
        assert NO_HOURLY not in snap.warnings  # the warning is about the first day only

    async def test_a_missing_array_warning_is_given_once_not_per_day(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        for entity in E_ARRAYS_TOMORROW:
            hass.states.async_remove(entity)
        snap = await coord._async_compute(MORNING)  # today and tomorrow are both without arrays
        assert snap.warnings.count("Solar array forecast unavailable: no solar credit.") == 1

    async def test_missing_today_arrays_warn_in_a_morning_run(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        snap = await coord._async_compute(MORNING)
        assert "Solar array forecast unavailable: no solar credit." in snap.warnings
        assert NO_HOURLY in snap.warnings


class TestEntityIds:
    def test_the_live_entity_ids(self):
        assert E_SUN == "sun.sun"
        assert E_FORECAST_SCALE == "input_number.solar_advice_forecast_scale"
        assert E_ARRAYS_TODAY == ("sensor.energy_production_today_2", "sensor.energy_production_today_3")
        assert E_ARRAYS_TOMORROW == ("sensor.energy_production_tomorrow_2", "sensor.energy_production_tomorrow_3")
        assert E_PEAKS_TODAY == ("sensor.power_highest_peak_time_today_2", "sensor.power_highest_peak_time_today_3")
        assert E_PEAKS_TOMORROW == (
            "sensor.power_highest_peak_time_tomorrow_2", "sensor.power_highest_peak_time_tomorrow_3")


class TestProviderHoursWin:
    async def test_real_hours_are_used_and_the_curve_is_not(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)  # forecast_solar provider, watts on Jan 6..11
        _sun(hass)
        _tomorrow(hass)
        snap = await coord._async_compute(NOW)
        assert snap.inputs["forecast_source"] == "provider"
        surplus = seen[-1][0][0].hourly_surplus_kwh
        assert surplus[12] == pytest.approx(5.5)  # 6 kWh provider hour - 0.5 kWh house
        assert surplus[8] == 0.0

    async def test_a_provider_without_watts_falls_back_to_the_curve(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _sun(hass)
        _tomorrow(hass)
        hass.states.async_set(FORECAST, "5", {"unit_of_measurement": "kWh", "device_class": "energy"})
        snap = await coord._async_compute(NOW)
        assert snap.inputs["forecast_source"] == "shaped"
        assert snap.result.credit_kwh > 0

    async def test_hours_for_some_days_only_mix_the_sources(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _sun(hass)
        _today(hass)
        _tomorrow(hass)
        hass.states.async_set(FORECAST, "5", {"watts": {"2026-01-06T10:00:00+00:00": 6000}})
        snap = await coord._async_compute(MORNING)
        rows = {r["date"]: r for r in snap.days}
        assert snap.inputs["forecast_source"] == "mixed"
        assert rows["2026-01-06"]["forecast_kwh"] == pytest.approx(5.5)
        assert rows["2026-01-07"]["forecast_kwh"] > 5.5

    async def test_the_scale_does_not_touch_provider_hours(self, hass: HomeAssistant, seen):
        coord, _ = await _make(hass)
        hass.states.async_set(E_FORECAST_SCALE, "0.5")
        await coord._async_compute(NOW)
        assert seen[-1][0][0].hourly_surplus_kwh[12] == pytest.approx(5.5)

    async def test_an_empty_hour_list_counts_as_no_hours(self, hass: HomeAssistant):
        coord, _ = await _make(hass)
        _sun(hass)
        _tomorrow(hass)
        hass.states.async_set(FORECAST, "5", {"watts": {}})
        snap = await coord._async_compute(NOW)
        assert snap.inputs["forecast_source"] == "shaped"


class TestSource:
    async def test_no_forecast_at_all_is_none(self, hass: HomeAssistant):
        coord, _ = await _make(hass, **{CONF_FORECAST_PROVIDER: "none"})
        snap = await coord._async_compute(NOW)
        assert snap.inputs["forecast_source"] == "none"

    async def test_the_source_is_a_plain_token(self, hass: HomeAssistant):
        coord, _ = await _shaped(hass)
        snap = await coord._async_compute(NOW)
        assert snap.inputs["forecast_source"] in {"provider", "shaped", "mixed", "none"}
