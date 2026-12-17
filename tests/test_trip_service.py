"""Tests for the trip_plan_refresh service and the 20:55 timer wiring in __init__."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.pv_excess_control import (
    _async_trip_plan_refresh,
    async_setup_entry,
    async_unload_entry,
    trip_key,
)
from custom_components.pv_excess_control.const import (
    DOMAIN,
    SERVICE_TRIP_PLAN_REFRESH,
    TRIP_COMPUTE_HOUR,
    TRIP_COMPUTE_MINUTE,
)
from custom_components.pv_excess_control.coordinator import PvExcessCoordinator
from custom_components.pv_excess_control.trip_coordinator import TripCoordinator
from tests.test_init import MockHass, _make_config_entry

KEY = (DOMAIN, SERVICE_TRIP_PLAN_REFRESH)


async def _setup(hass, entry):
    timers = []

    def track(_hass, action, **kwargs):
        timers.append((action, kwargs))
        return lambda: None

    entry.async_create_background_task.side_effect = lambda _h, coro, _n: coro.close()
    with patch.object(PvExcessCoordinator, "async_config_entry_first_refresh", new_callable=AsyncMock), \
            patch("custom_components.pv_excess_control.async_track_time_change", side_effect=track), \
            patch.object(TripCoordinator, "async_refresh", new_callable=AsyncMock) as refresh:
        assert await async_setup_entry(hass, entry) is True
    return timers, refresh


class TestRegistration:
    async def test_setup_registers_the_service_and_the_2055_timer(self):
        hass, entry = MockHass(), _make_config_entry()
        timers, _ = await _setup(hass, entry)
        assert hass.services.has_service(*KEY)
        assert isinstance(hass.data[DOMAIN][trip_key(entry.entry_id)], TripCoordinator)
        assert (TRIP_COMPUTE_HOUR, TRIP_COMPUTE_MINUTE) == (20, 55)
        assert any(k == {"hour": 20, "minute": 55, "second": 0} for _, k in timers)

    async def test_timer_action_refreshes_the_plan(self):
        hass, entry = MockHass(), _make_config_entry()
        timers, _ = await _setup(hass, entry)
        action = next(a for a, k in timers if k.get("hour") == 20)
        with patch.object(TripCoordinator, "async_refresh", new_callable=AsyncMock) as refresh, \
                patch.object(TripCoordinator, "async_first_plan", new_callable=AsyncMock) as first:
            await action(None)
        first.assert_awaited_once()  # the one with retries: a calendar hiccup at 20:55 must not cost the night
        refresh.assert_not_awaited()

    async def test_service_is_registered_once_for_two_entries(self):
        hass = MockHass()
        await _setup(hass, _make_config_entry(entry_id="a"))
        handler = hass.services.registered[KEY]
        await _setup(hass, _make_config_entry(entry_id="b"))
        assert hass.services.registered[KEY] is handler

    async def test_unload_keeps_the_service_while_another_entry_remains(self):
        hass = MockHass()
        a, b = _make_config_entry(entry_id="a"), _make_config_entry(entry_id="b")
        await _setup(hass, a)
        await _setup(hass, b)
        with patch.object(PvExcessCoordinator, "async_save_daily_counters", new_callable=AsyncMock):
            assert await async_unload_entry(hass, a) is True
            assert hass.services.has_service(*KEY)
            assert trip_key("a") not in hass.data[DOMAIN]
            assert await async_unload_entry(hass, b) is True
        assert not hass.services.has_service(*KEY)

    async def test_failed_unload_keeps_the_service(self):
        hass, entry = MockHass(), _make_config_entry()
        await _setup(hass, entry)
        with patch.object(hass.config_entries, "async_unload_platforms", new_callable=AsyncMock, return_value=False):
            assert await async_unload_entry(hass, entry) is False
        assert hass.services.has_service(*KEY)
        assert trip_key(entry.entry_id) in hass.data[DOMAIN]


class TestHandler:
    async def test_refreshes_every_trip_coordinator_only(self):
        one, two = MagicMock(spec=TripCoordinator), MagicMock(spec=TripCoordinator)
        one.async_first_plan, two.async_first_plan = AsyncMock(), AsyncMock()
        hass = MockHass()
        hass.data[DOMAIN] = {"a": object(), "a_trip": one, "b_config_snapshot": {"x": 1}, "b_trip": two}
        await _async_trip_plan_refresh(hass, MagicMock())
        one.async_first_plan.assert_awaited_once()
        two.async_first_plan.assert_awaited_once()

    async def test_nothing_set_up_is_a_no_op(self):
        await _async_trip_plan_refresh(MockHass(), MagicMock())

    async def test_registered_handler_runs_the_refresh(self):
        hass, entry = MockHass(), _make_config_entry()
        await _setup(hass, entry)
        with patch.object(TripCoordinator, "async_refresh", new_callable=AsyncMock) as again:
            await hass.services.registered[KEY](MagicMock())
        again.assert_awaited_once()


class TestKeyAndFirstPlan:
    def test_the_data_key_is_the_entry_id_plus_trip(self):
        assert trip_key("abc") == "abc_trip"

    async def test_the_coordinator_is_stored_under_that_key_with_the_main_coordinator_as_assist_source(self):
        hass, entry = MockHass(), _make_config_entry()
        await _setup(hass, entry)
        trip = hass.data[DOMAIN][f"{entry.entry_id}_trip"]
        assert trip is hass.data[DOMAIN][trip_key(entry.entry_id)]
        assert trip._assist_source is hass.data[DOMAIN][entry.entry_id]

    async def test_the_first_plan_runs_as_a_named_background_task(self):
        hass, entry = MockHass(), _make_config_entry()
        started = []
        entry.async_create_background_task.side_effect = lambda _h, coro, name: (started.append(name), coro.close())
        with patch.object(PvExcessCoordinator, "async_config_entry_first_refresh", new_callable=AsyncMock), \
                patch("custom_components.pv_excess_control.async_track_time_change", return_value=lambda: None), \
                patch.object(TripCoordinator, "async_refresh", new_callable=AsyncMock):
            assert await async_setup_entry(hass, entry) is True
        assert started == [f"{DOMAIN}_trip_first_plan"]

    async def test_the_first_plan_is_the_retrying_one(self):
        hass, entry = MockHass(), _make_config_entry()
        entry.async_create_background_task.side_effect = lambda _h, coro, _n: asyncio.get_event_loop().create_task(coro)
        with patch.object(PvExcessCoordinator, "async_config_entry_first_refresh", new_callable=AsyncMock), \
                patch("custom_components.pv_excess_control.async_track_time_change", return_value=lambda: None), \
                patch.object(TripCoordinator, "async_first_plan", new_callable=AsyncMock) as first, \
                patch.object(TripCoordinator, "async_refresh", new_callable=AsyncMock) as refresh:
            assert await async_setup_entry(hass, entry) is True
            await asyncio.sleep(0)
        first.assert_awaited_once()
        refresh.assert_not_awaited()

    async def test_unload_of_the_entry_stops_the_retry(self):
        hass, entry = MockHass(), _make_config_entry()
        await _setup(hass, entry)
        trip = hass.data[DOMAIN][trip_key(entry.entry_id)]
        assert trip.async_stop_retry in [c.args[0] for c in entry.async_on_unload.call_args_list]

    async def test_setup_does_not_wait_for_the_first_plan(self):
        hass, entry = MockHass(), _make_config_entry()
        _, refresh = await _setup(hass, entry)
        refresh.assert_not_awaited()

    async def test_unload_drops_the_trip_coordinator_and_the_service(self):
        hass, entry = MockHass(), _make_config_entry()
        await _setup(hass, entry)
        with patch.object(PvExcessCoordinator, "async_save_daily_counters", new_callable=AsyncMock):
            assert await async_unload_entry(hass, entry) is True
        assert f"{entry.entry_id}_trip" not in hass.data[DOMAIN]
        assert not hass.services.has_service(*KEY)
