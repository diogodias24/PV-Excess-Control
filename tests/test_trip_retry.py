"""Tests for the setup-time retry of the trip planner: a restart finds the calendar not ready, the plan must follow.

A fake clock (freezer plus fired timers) drives the back-off. Synthetic data only.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, HomeAssistant, ServiceCall, State, SupportsResponse
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.pv_excess_control import trip_coordinator as trip_module
from custom_components.pv_excess_control.const import CONF_TRIP_CALENDAR, CONF_TRIP_WAZE_ENTRY
from custom_components.pv_excess_control.trip_coordinator import (
    MSG_NO_CALENDAR,
    MSG_NO_CALENDAR_RETRYING,
    MSG_NO_ROUTES,
    MSG_NOT_CONFIGURED,
    RETRY_DELAYS,
    TripCoordinator,
    TripSnapshot,
)
from tests.test_trip_coordinator import (  # noqa: F401 - the autouse fixture must be visible here
    CALENDAR,
    NOW,
    Fakes,
    _make,
    _no_waze_unload,
)

_STARTED: list[TripCoordinator] = []
CUMULATIVE = [sum(RETRY_DELAYS[: i + 1]) for i in range(len(RETRY_DELAYS))]


@pytest.fixture(autouse=True)
def _no_service_timeout(monkeypatch):
    """Moving the fake clock also fires asyncio timeouts; the slow services here are meant to be slow."""
    monkeypatch.setattr(trip_module, "SERVICE_TIMEOUT_S", 10**7)


@pytest.fixture(autouse=True)
def _unload_like_ha(hass: HomeAssistant):
    """Setup stops the retry on unload; the tests do the same so no timer outlives them."""
    yield
    while _STARTED:
        _STARTED.pop().async_stop_retry()


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def _at(hass: HomeAssistant, freezer, seconds: float) -> None:
    """Move the fake clock to NOW + seconds and run whatever is due."""
    moment = NOW + timedelta(seconds=seconds)
    freezer.move_to(moment)
    async_fire_time_changed(hass, moment)
    await _settle(hass)


def _fire(hass: HomeAssistant, freezer, seconds: float) -> None:
    """Move the fake clock and fire the due timers without waiting for the tasks they start."""
    moment = NOW + timedelta(seconds=seconds)
    freezer.move_to(moment)
    async_fire_time_changed(hass, moment)


async def _start(hass: HomeAssistant, freezer, *, calendar_state: str | None = None, **entry_over):
    freezer.move_to(NOW)
    coord, fakes = await _make(hass, **entry_over)
    _STARTED.append(coord)
    if calendar_state is not None:
        hass.states.async_set(CALENDAR, calendar_state)
    return coord, fakes


def _calls(fakes: Fakes) -> int:
    return len(fakes.calendar_calls)


class TestRetryTable:
    def test_the_back_off_is_one_two_five_ten_minutes_then_fifteen_for_about_two_hours(self):
        assert RETRY_DELAYS[:5] == (60, 120, 300, 600, 900)
        assert set(RETRY_DELAYS[4:]) == {900}
        assert 110 * 60 <= sum(RETRY_DELAYS) <= 130 * 60

    async def test_calendar_ready_at_setup_means_one_compute_and_no_retry(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        await coord.async_first_plan()
        assert coord.data.has_plan and coord.data.status != MSG_NO_CALENDAR_RETRYING
        assert not coord.data.inputs_pending
        assert _calls(fakes) == 1
        assert coord._retry_timer is None and coord._retry_listener is None and not coord._retrying
        await _at(hass, freezer, 3600)
        assert _calls(fakes) == 1

    async def test_calendar_ready_after_three_minutes_is_planned_at_three_minutes(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        assert not coord.data.has_plan and coord.data.status == MSG_NO_CALENDAR_RETRYING
        assert _calls(fakes) == 1
        await _at(hass, freezer, 59)
        assert _calls(fakes) == 1
        await _at(hass, freezer, 60)
        assert _calls(fakes) == 2 and not coord.data.has_plan
        assert coord.data.status == MSG_NO_CALENDAR_RETRYING
        fakes.calendar_fails = False
        await _at(hass, freezer, 179)
        assert _calls(fakes) == 2
        await _at(hass, freezer, 180)
        assert _calls(fakes) == 3
        assert coord.data.has_plan and coord.data.target is not None
        assert coord._retry_timer is None and coord._retry_listener is None and not coord._retrying
        await _at(hass, freezer, 7200)
        assert _calls(fakes) == 3

    @pytest.mark.parametrize("index", range(len(RETRY_DELAYS)))
    async def test_never_ready_retries_on_the_schedule_then_stops(self, hass: HomeAssistant, freezer, index: int):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        for i in range(index):
            await _at(hass, freezer, CUMULATIVE[i])
        assert _calls(fakes) == 1 + index
        await _at(hass, freezer, CUMULATIVE[index] - 1)
        assert _calls(fakes) == 1 + index
        await _at(hass, freezer, CUMULATIVE[index])
        assert _calls(fakes) == 2 + index
        last = index == len(RETRY_DELAYS) - 1
        assert coord.data.status == (MSG_NO_CALENDAR if last else MSG_NO_CALENDAR_RETRYING)
        assert (coord._retry_timer is None) == last
        assert coord._retrying != last

    async def test_never_ready_is_bounded_and_goes_quiet(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        for seconds in CUMULATIVE:
            await _at(hass, freezer, seconds)
        assert _calls(fakes) == 1 + len(RETRY_DELAYS)
        assert coord.data.status == MSG_NO_CALENDAR and not coord.data.has_plan
        assert coord._retry_timer is None and coord._retry_listener is None and coord._retry_task is None
        await _at(hass, freezer, CUMULATIVE[-1] + 86400)
        assert _calls(fakes) == 1 + len(RETRY_DELAYS)
        hass.states.async_set(CALENDAR, "off")
        await _settle(hass)
        assert _calls(fakes) == 1 + len(RETRY_DELAYS)

    async def test_a_calendar_back_after_the_budget_is_left_to_the_2055_run(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        for seconds in CUMULATIVE:
            await _at(hass, freezer, seconds)
        fakes.calendar_fails = False
        await coord.async_refresh()
        assert coord.data.has_plan


class TestListener:
    async def test_the_calendar_becoming_available_recomputes_at_once(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        assert coord._retry_listener is not None
        fakes.calendar_fails = False
        hass.states.async_set(CALENDAR, "off")
        await _settle(hass)
        assert _calls(fakes) == 2
        assert coord.data.has_plan
        assert coord._retry_listener is None and coord._retry_timer is None and not coord._retrying
        await _at(hass, freezer, 7200)
        assert _calls(fakes) == 2

    @pytest.mark.parametrize("state", ["unavailable", "unknown", ""])
    async def test_an_unavailable_calendar_state_does_not_fire_it(self, hass: HomeAssistant, freezer, state: str):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        hass.states.async_set(CALENDAR, state)
        await _settle(hass)
        assert _calls(fakes) == 1
        assert coord._retry_listener is not None

    async def test_the_removed_calendar_does_not_fire_it(self, hass: HomeAssistant, freezer, caplog):
        coord, fakes = await _start(hass, freezer, calendar_state="unavailable")
        fakes.calendar_fails = True
        await coord.async_first_plan()
        hass.states.async_remove(CALENDAR)
        await _settle(hass)
        assert _calls(fakes) == 1
        assert not [r for r in caplog.records if r.levelname == "ERROR"]
        assert coord._retry_listener is not None

    async def test_a_calendar_that_starts_unavailable_gets_the_listener_and_fires_on_its_first_state(
        self, hass: HomeAssistant, freezer
    ):
        coord, fakes = await _start(hass, freezer, calendar_state="unavailable")
        fakes.calendar_fails = True
        await coord.async_first_plan()
        assert coord._retry_listener is not None
        fakes.calendar_fails = False
        hass.states.async_set(CALENDAR, "off")
        await _settle(hass)
        assert _calls(fakes) == 2 and coord.data.has_plan

    async def test_no_calendar_configured_means_no_listener_and_no_retry(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, **{CONF_TRIP_CALENDAR: None})
        await coord.async_first_plan()
        assert coord.data.status == MSG_NOT_CONFIGURED and not coord.data.inputs_pending
        assert coord._retry_listener is None and coord._retry_timer is None and not coord._retrying

    async def test_a_state_change_that_arrives_after_the_stop_does_nothing(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        coord.async_stop_retry()
        fakes.calendar_fails = False
        coord._on_calendar_state(Event("state_changed", {"new_state": State(CALENDAR, "off")}))
        await _settle(hass)
        assert _calls(fakes) == 1 and coord._retry_task is None

    async def test_the_listener_fires_once_even_when_the_compute_still_fails(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        hass.states.async_set(CALENDAR, "off")
        await _settle(hass)
        assert _calls(fakes) == 2 and coord._retry_listener is None
        hass.states.async_set(CALENDAR, "on")
        await _settle(hass)
        assert _calls(fakes) == 2
        assert coord._retry_timer is not None and coord._retrying  # the timer chain carries on
        await _at(hass, freezer, 60)
        assert _calls(fakes) == 3
        await _at(hass, freezer, 179)
        assert _calls(fakes) == 3  # one timer at a time: the listener run did not arm a second chain
        await _at(hass, freezer, 180)
        assert _calls(fakes) == 4

    async def test_a_calendar_that_is_already_there_arms_no_listener(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        fakes.calendar_fails = True
        await coord.async_first_plan()
        assert coord._retry_listener is None and coord._retry_timer is not None
        hass.states.async_set(CALENDAR, "on")
        await _settle(hass)
        assert _calls(fakes) == 1

    async def test_a_state_that_arrives_during_the_first_compute_is_not_missed(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        gate = asyncio.Event()

        async def slow_events(call: ServiceCall) -> dict:
            fakes.calendar_calls.append(dict(call.data))
            await gate.wait()
            raise RuntimeError("calendar down")

        hass.services.async_register("calendar", "get_events", slow_events, supports_response=SupportsResponse.ONLY)
        task = hass.async_create_task(coord.async_first_plan())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        hass.states.async_set(CALENDAR, "off")
        fakes.register(waze=False)  # the real fake answers from now on
        gate.set()
        await task
        await _settle(hass)
        assert _calls(fakes) == 2 and coord.data.has_plan


class TestStopAndUnload:
    async def test_unload_cancels_the_timer_and_the_listener(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        assert coord._retry_timer is not None and coord._retry_listener is not None
        coord.async_stop_retry()
        assert coord._retry_timer is None and coord._retry_listener is None and not coord._retrying
        fakes.calendar_fails = False
        hass.states.async_set(CALENDAR, "off")
        await _at(hass, freezer, 7200)
        assert _calls(fakes) == 1

    async def test_unload_cancels_a_retry_that_is_running(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_events(call: ServiceCall) -> dict:
            started.set()
            await gate.wait()
            return {CALENDAR: {"events": fakes.events}}

        hass.services.async_register("calendar", "get_events", slow_events, supports_response=SupportsResponse.ONLY)
        freezer.move_to(NOW + timedelta(seconds=60))
        async_fire_time_changed(hass, NOW + timedelta(seconds=60))
        await started.wait()
        task = coord._retry_task
        assert task is not None and not task.done()
        coord.async_stop_retry()
        await asyncio.sleep(0)
        assert task.cancelled() or task.done()
        assert coord._retry_task is None
        gate.set()
        await _settle(hass)
        assert not coord.data.has_plan

    async def test_a_retry_that_succeeds_finishes_normally_and_is_not_cancelled_by_its_own_stop(
        self, hass: HomeAssistant, freezer
    ):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        tasks = []
        real = coord.config_entry.async_create_background_task

        def record(hass_, coro, name):
            tasks.append(real(hass_, coro, name))
            return tasks[-1]

        coord.config_entry.async_create_background_task = record
        fakes.calendar_fails = False
        await _at(hass, freezer, 60)
        assert coord.data.has_plan and len(tasks) == 1
        assert tasks[0].done() and not tasks[0].cancelled() and tasks[0].exception() is None

    async def test_stop_is_idempotent_and_safe_before_any_start(self, hass: HomeAssistant, freezer):
        coord, _ = await _start(hass, freezer)
        coord.async_stop_retry()
        coord.async_stop_retry()
        assert not coord._retrying

    async def test_a_new_first_plan_restarts_the_budget(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        await _at(hass, freezer, 60)
        await coord.async_first_plan()
        assert coord._retry_count == 1
        await _at(hass, freezer, 120)
        assert _calls(fakes) == 4  # setup, retry 1, setup again, its first retry


class TestManualRefresh:
    async def test_a_manual_refresh_that_succeeds_ends_the_retry(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        fakes.calendar_fails = False
        await coord.async_refresh()
        assert coord.data.has_plan and _calls(fakes) == 2
        assert coord._retry_timer is None and coord._retry_listener is None and not coord._retrying
        await _at(hass, freezer, 7200)
        assert _calls(fakes) == 2

    async def test_a_manual_refresh_that_fails_leaves_the_retry_running(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        await coord.async_refresh()
        assert coord.data.status == MSG_NO_CALENDAR_RETRYING
        assert coord._retry_timer is not None and coord._retrying
        await _at(hass, freezer, 60)
        assert _calls(fakes) == 3

    async def test_a_retry_firing_during_a_manual_refresh_does_not_compute_again(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_events(call: ServiceCall) -> dict:
            fakes.calendar_calls.append(dict(call.data))
            started.set()
            await gate.wait()
            return {CALENDAR: {"events": fakes.events}}

        hass.services.async_register("calendar", "get_events", slow_events, supports_response=SupportsResponse.ONLY)
        manual = hass.async_create_task(coord.async_refresh())
        await started.wait()
        freezer.move_to(NOW + timedelta(seconds=60))
        async_fire_time_changed(hass, NOW + timedelta(seconds=60))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert _calls(fakes) == 2  # the manual refresh is the only compute in flight
        gate.set()
        await manual
        await _settle(hass)
        assert coord.data.has_plan
        assert _calls(fakes) == 2
        assert coord._retry_timer is None and not coord._retrying

    async def test_a_failing_manual_refresh_during_a_retry_does_not_double_compute(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_events(call: ServiceCall) -> dict:
            fakes.calendar_calls.append(dict(call.data))
            started.set()
            await gate.wait()
            raise RuntimeError("calendar down")

        hass.services.async_register("calendar", "get_events", slow_events, supports_response=SupportsResponse.ONLY)
        manual = hass.async_create_task(coord.async_refresh())
        await started.wait()
        freezer.move_to(NOW + timedelta(seconds=60))
        async_fire_time_changed(hass, NOW + timedelta(seconds=60))
        await asyncio.sleep(0)
        gate.set()
        await manual
        await _settle(hass)
        assert _calls(fakes) == 3  # the manual compute, then the one retry that was due: never two at once
        assert coord._retry_timer is not None

    async def test_a_refresh_outside_a_retry_starts_none(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_refresh()
        assert coord.data.status == MSG_NO_CALENDAR and coord.data.inputs_pending
        assert coord._retry_timer is None and coord._retry_listener is None and not coord._retrying
        await _at(hass, freezer, 7200)
        assert _calls(fakes) == 1


class TestSameOutput:
    async def test_the_plan_is_the_same_as_a_plain_compute_for_the_same_inputs(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        plain = await coord._async_compute(NOW)
        await coord.async_first_plan()
        assert dataclasses.replace(coord.data, computed_at=None) == dataclasses.replace(plain, computed_at=None)

    async def test_a_plan_found_by_a_retry_equals_the_one_found_at_setup(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        plain = await coord._async_compute(NOW)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        fakes.calendar_fails = False
        await _at(hass, freezer, 60)
        assert dataclasses.replace(coord.data, computed_at=None) == dataclasses.replace(plain, computed_at=None)

    async def test_the_failed_snapshot_differs_only_in_the_status_text(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        plain = await coord._async_compute(NOW)
        await coord.async_first_plan()
        assert plain.status == MSG_NO_CALENDAR
        assert dataclasses.replace(coord.data, computed_at=None, status="") == dataclasses.replace(
            plain, computed_at=None, status=""
        )

    async def test_the_message_says_calendar_not_available_retrying(self):
        assert "calendar not available" in MSG_NO_CALENDAR_RETRYING and "retrying" in MSG_NO_CALENDAR_RETRYING
        assert MSG_NO_CALENDAR == "Trip planner: calendar not available, nothing planned."


class TestRouteServiceRetry:
    async def _waze_down(self, hass: HomeAssistant, coord: TripCoordinator) -> None:
        coord.hass.config_entries.async_get_entry(coord.config_entry.data[CONF_TRIP_WAZE_ENTRY]).mock_state(
            hass, ConfigEntryState.NOT_LOADED
        )

    async def test_a_route_service_that_is_not_ready_is_retried_and_then_used(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        await self._waze_down(hass, coord)
        await coord.async_first_plan()
        assert coord.data.has_plan and MSG_NO_ROUTES in coord.data.warnings and coord.data.inputs_pending
        assert coord.data.status != MSG_NO_CALENDAR_RETRYING
        assert coord._retry_timer is not None and coord._retry_listener is None
        estimated_km = coord.data.km
        fakes.waze_km = 100.0
        coord.hass.config_entries.async_get_entry(coord.config_entry.data[CONF_TRIP_WAZE_ENTRY]).mock_state(
            hass, ConfigEntryState.LOADED
        )
        await _at(hass, freezer, 60)
        assert MSG_NO_ROUTES not in coord.data.warnings and not coord.data.inputs_pending
        assert coord.data.km == pytest.approx(200.0) and coord.data.km != estimated_km
        assert not coord._retrying and coord._retry_timer is None

    async def test_no_route_service_configured_means_no_retry(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off", **{CONF_TRIP_WAZE_ENTRY: None})
        await coord.async_first_plan()
        assert coord.data.has_plan and MSG_NO_ROUTES in coord.data.warnings
        assert not coord.data.inputs_pending and coord._retry_timer is None and not coord._retrying

    async def test_no_trip_needing_a_route_means_no_retry(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        await self._waze_down(hass, coord)
        fakes.events = []
        await coord.async_first_plan()
        assert coord.data.has_plan and MSG_NO_ROUTES not in coord.data.warnings
        assert not coord.data.inputs_pending and coord._retry_timer is None

    async def test_a_route_service_that_never_comes_is_bounded_and_keeps_the_estimated_plan(
        self, hass: HomeAssistant, freezer
    ):
        coord, fakes = await _start(hass, freezer, calendar_state="off")
        await self._waze_down(hass, coord)
        await coord.async_first_plan()
        for seconds in CUMULATIVE:
            await _at(hass, freezer, seconds)
        assert _calls(fakes) == 1 + len(RETRY_DELAYS)
        assert coord.data.has_plan and MSG_NO_ROUTES in coord.data.warnings
        assert coord._retry_timer is None and not coord._retrying
        await _at(hass, freezer, CUMULATIVE[-1] + 86400)
        assert _calls(fakes) == 1 + len(RETRY_DELAYS)


class TestStopDetails:
    def test_a_fresh_snapshot_is_not_pending(self):
        assert TripSnapshot().inputs_pending is False

    @pytest.mark.parametrize("state", ["unknown", "unavailable", ""])
    async def test_a_calendar_not_ready_at_setup_is_waited_for(self, hass: HomeAssistant, freezer, state: str):
        coord, fakes = await _start(hass, freezer, calendar_state=state)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        assert coord._retry_listener is not None and coord._retry_timer is not None

    async def test_a_compute_that_crashes_is_not_retried(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)

        async def crash(now):
            raise RuntimeError("bug")

        coord._async_compute = crash
        await coord.async_first_plan()
        assert not coord.data.inputs_pending
        assert coord._retry_timer is None and coord._retry_listener is None and not coord._retrying
        await _at(hass, freezer, 7200)
        assert _calls(fakes) == 0

    async def test_stop_resets_the_back_off_so_a_new_first_plan_starts_at_one_minute(
        self, hass: HomeAssistant, freezer
    ):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        await _at(hass, freezer, CUMULATIVE[0])
        await _at(hass, freezer, CUMULATIVE[1])
        assert coord._retry_count == 3
        coord.async_stop_retry()
        assert coord._retry_count == 0
        before = _calls(fakes)
        await coord.async_first_plan()
        assert _calls(fakes) == before + 1
        await _at(hass, freezer, CUMULATIVE[1] + 59)
        assert _calls(fakes) == before + 1
        await _at(hass, freezer, CUMULATIVE[1] + 60)
        assert _calls(fakes) == before + 2

    async def test_stop_unsubscribes_the_listener_and_the_timer(self, hass: HomeAssistant, freezer, monkeypatch):
        unsubs = []
        real = trip_module.async_track_state_change_event

        def spy(hass_, entities, action):
            unsub = MagicMock(side_effect=real(hass_, entities, action))
            if entities == [CALENDAR]:
                unsubs.append(unsub)
            return unsub

        monkeypatch.setattr(trip_module, "async_track_state_change_event", spy)
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        assert len(unsubs) == 1 and not unsubs[0].called
        coord.async_stop_retry()
        unsubs[0].assert_called_once_with()

    async def test_stop_forgets_the_running_retry_at_once(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_events(call: ServiceCall) -> dict:
            started.set()
            await gate.wait()
            raise RuntimeError("calendar down")

        hass.services.async_register("calendar", "get_events", slow_events, supports_response=SupportsResponse.ONLY)
        _fire(hass, freezer, 60)
        await started.wait()
        assert coord._retry_task is not None and coord._retry_timer is None
        coord.async_stop_retry()
        assert coord._retry_task is None
        gate.set()
        await _settle(hass)

    async def test_a_slow_retry_that_succeeds_is_not_cancelled_by_its_own_stop(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_events(call: ServiceCall) -> dict:
            started.set()
            await gate.wait()
            return {CALENDAR: {"events": fakes.events}}

        hass.services.async_register("calendar", "get_events", slow_events, supports_response=SupportsResponse.ONLY)
        _fire(hass, freezer, 60)
        await started.wait()
        task = coord._retry_task
        assert task is not None and not task.done()
        gate.set()
        await _settle(hass)
        assert task.done() and not task.cancelled() and task.exception() is None
        assert coord.data.has_plan and coord._retry_task is None and not coord._retrying

    async def test_a_calendar_event_after_the_stop_starts_nothing(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        coord.async_stop_retry()
        fakes.calendar_fails = False
        spawn = coord.config_entry.async_create_background_task = MagicMock()
        coord._on_calendar_state(Event("state_changed", {"new_state": State(CALENDAR, "off")}))
        coord._on_retry_timer(NOW)
        await _settle(hass)
        spawn.assert_not_called()
        assert _calls(fakes) == 1 and coord._retry_task is None

    async def test_an_older_retry_finishing_does_not_forget_the_newer_one(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        newer = hass.async_create_background_task(asyncio.sleep(3600), "newer")
        coord._retry_task = newer
        await coord._async_retry(rearm=False)
        assert coord._retry_task is newer
        newer.cancel()
        await asyncio.gather(newer, return_exceptions=True)
        coord._retry_task = None


class TestSlowManualRefresh:
    async def test_a_manual_refresh_that_succeeds_while_a_retry_is_due_leaves_no_second_compute(
        self, hass: HomeAssistant, freezer
    ):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_events(call: ServiceCall) -> dict:
            fakes.calendar_calls.append(dict(call.data))
            started.set()
            await gate.wait()
            return {CALENDAR: {"events": fakes.events}}

        hass.services.async_register("calendar", "get_events", slow_events, supports_response=SupportsResponse.ONLY)
        manual = hass.async_create_task(coord.async_refresh())
        await started.wait()
        _fire(hass, freezer, 60)
        await asyncio.sleep(0)
        gate.set()
        await manual
        await _settle(hass)
        assert _calls(fakes) == 2  # the first plan, then the manual compute: the due retry is cancelled by the success
        assert coord.data.has_plan and coord._retry_timer is None and not coord._retrying

    async def test_an_orphaned_retry_waiting_for_the_lock_finds_nothing_left_to_do(self, hass: HomeAssistant, freezer):
        coord, fakes = await _start(hass, freezer)
        fakes.calendar_fails = True
        await coord.async_first_plan()
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_events(call: ServiceCall) -> dict:
            fakes.calendar_calls.append(dict(call.data))
            started.set()
            await gate.wait()
            return {CALENDAR: {"events": fakes.events}}

        hass.services.async_register("calendar", "get_events", slow_events, supports_response=SupportsResponse.ONLY)
        manual = hass.async_create_task(coord.async_refresh())
        await started.wait()
        _fire(hass, freezer, 60)  # the timer starts a retry that waits for the lock
        await asyncio.sleep(0)
        hass.states.async_set(CALENDAR, "off")  # the listener starts a second one; only that one is remembered
        await asyncio.sleep(0)
        gate.set()
        await manual
        await _settle(hass)
        assert _calls(fakes) == 2
        assert coord.data.has_plan and not coord._retrying and coord._retry_task is None


class TestManifest:
    def test_the_version_is_at_least_0_4_2(self):
        path = Path(__file__).parent.parent / "custom_components" / "pv_excess_control" / "manifest.json"
        version = tuple(int(p) for p in json.loads(path.read_text())["version"].split("."))
        assert version >= (0, 4, 2)
