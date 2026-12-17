"""Runtime "Min Battery SoC to Start" number: read path, writes, seeding, cleanup, no reload, gate."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pv_excess_control import _async_update_listener
from custom_components.pv_excess_control.const import (
    CONF_APPLIANCE_ENTITY,
    CONF_APPLIANCE_NAME,
    CONF_MIN_BATTERY_SOC_START,
    DOMAIN,
)
from custom_components.pv_excess_control.coordinator import PvExcessCoordinator
from custom_components.pv_excess_control.models import Action, PowerState
from custom_components.pv_excess_control.number import ApplianceMinBatterySocStartNumber

from .test_optimizer import (
    _empty_plan,
    _make_appliance,
    _make_state,
    _make_tariff,
    _optimizer_for_tests,
)

TESLA = {
    CONF_APPLIANCE_NAME: "Tesla",
    CONF_APPLIANCE_ENTITY: "switch.tesla_charger",
    CONF_MIN_BATTERY_SOC_START: 30,
}


def _sub(data):
    sub = MagicMock()
    sub.data = data
    return sub


def _number(runtime=None, sub_data=None):
    coord = MagicMock()
    coord.config_entry.entry_id = "e1"
    coord.config_entry.subentries = {"tesla": _sub(sub_data or {})}
    coord.appliance_min_battery_soc_start = {} if runtime is None else runtime
    num = ApplianceMinBatterySocStartNumber(coord, "tesla", "Tesla")
    num.hass = MagicMock()
    num.async_write_ha_state = MagicMock()
    return coord, num


class TestNumberEntity:
    def test_shape(self):
        _, num = _number()
        assert (num.native_min_value, num.native_max_value, num.native_step) == (0.0, 100.0, 1.0)
        assert num.native_unit_of_measurement == "%"
        assert num.name == "Tesla Min Battery SoC to Start"
        assert num.unique_id == "e1_tesla_min_battery_soc_start"

    def test_falls_through_to_subentry(self):
        _, num = _number(sub_data={CONF_MIN_BATTERY_SOC_START: 30})
        assert num.native_value == 30.0

    def test_runtime_wins(self):
        _, num = _number(runtime={"tesla": 85.0}, sub_data={CONF_MIN_BATTERY_SOC_START: 30})
        assert num.native_value == 85.0

    def test_none_override_reads_zero(self):
        _, num = _number(runtime={"tesla": None}, sub_data={CONF_MIN_BATTERY_SOC_START: 30})
        assert num.native_value == 0.0

    def test_unset_reads_zero(self):
        _, num = _number()
        assert num.native_value == 0.0

    @pytest.mark.asyncio
    async def test_write_persists_to_subentry(self):
        coord, num = _number(sub_data={CONF_MIN_BATTERY_SOC_START: 30, "x": 1})
        await num.async_set_native_value(72)
        assert coord.appliance_min_battery_soc_start["tesla"] == 72.0
        kw = num.hass.config_entries.async_update_subentry.call_args.kwargs
        assert kw["data"] == {CONF_MIN_BATTERY_SOC_START: 72.0, "x": 1}
        num.async_write_ha_state.assert_called_once()

    @pytest.mark.asyncio
    async def test_zero_turns_gate_off(self):
        coord, num = _number(sub_data={CONF_MIN_BATTERY_SOC_START: 30, "x": 1})
        await num.async_set_native_value(0)
        assert coord.appliance_min_battery_soc_start["tesla"] is None
        kw = num.hass.config_entries.async_update_subentry.call_args.kwargs
        assert kw["data"] == {"x": 1}

    @pytest.mark.asyncio
    async def test_clamps(self):
        coord, num = _number()
        await num.async_set_native_value(150)
        assert coord.appliance_min_battery_soc_start["tesla"] == 100.0

    @pytest.mark.asyncio
    async def test_persist_failure_is_not_swallowed(self):
        _, num = _number(sub_data={CONF_MIN_BATTERY_SOC_START: 30})
        num.hass.config_entries.async_update_subentry.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            await num.async_set_native_value(50)


class TestCoordinatorReadPath:
    """Both ApplianceConfig build sites read the runtime dict first."""

    def _coord(self, coordinator_factory, runtime, sub_data=None):
        coord = coordinator_factory()
        coord.config_entry.subentries = {"tesla": _sub(dict(TESLA if sub_data is None else sub_data))}
        coord.appliance_min_battery_soc_start = runtime
        return coord

    @staticmethod
    def _both(coord):
        by_id = coord._get_appliance_config_by_id("tesla").min_battery_soc_start
        listed = coord._get_appliance_configs()[0].min_battery_soc_start
        assert by_id == listed
        return by_id

    def test_missing_key_falls_through_to_subentry(self, coordinator_factory):
        assert self._both(self._coord(coordinator_factory, {})) == 30

    def test_missing_key_and_no_subentry_value_is_gate_off(self, coordinator_factory):
        coord = self._coord(
            coordinator_factory, {},
            sub_data={CONF_APPLIANCE_NAME: "Tesla", CONF_APPLIANCE_ENTITY: "switch.tesla_charger"},
        )
        assert self._both(coord) is None

    def test_runtime_override(self, coordinator_factory):
        assert self._both(self._coord(coordinator_factory, {"tesla": 88.0})) == 88.0

    def test_runtime_none_is_gate_off_even_with_subentry_value(self, coordinator_factory):
        assert self._both(self._coord(coordinator_factory, {"tesla": None})) is None

    def test_runtime_zero_is_gate_off(self, coordinator_factory):
        assert self._both(self._coord(coordinator_factory, {"tesla": 0.0})) is None

    def test_subentry_zero_is_gate_off(self, coordinator_factory):
        coord = self._coord(coordinator_factory, {}, sub_data={**TESLA, CONF_MIN_BATTERY_SOC_START: 0})
        assert self._both(coord) is None

    def test_stale_runtime_entry_removed_for_deleted_appliance(self, coordinator_factory):
        coord = self._coord(coordinator_factory, {"tesla": 80.0, "deleted_one": 60.0})
        coord._get_appliance_configs()
        assert coord.appliance_min_battery_soc_start == {"tesla": 80.0}

    def test_stale_none_entry_removed_too(self, coordinator_factory):
        coord = self._coord(coordinator_factory, {"deleted_one": None})
        coord._get_appliance_configs()
        assert coord.appliance_min_battery_soc_start == {}


def _tesla_entry(hass: HomeAssistant, data=None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"pv_power": "sensor.pv"},
        subentries_data=[{
            "data": dict(TESLA if data is None else data),
            "subentry_type": "appliance",
            "title": "Tesla",
            "unique_id": None,
            "subentry_id": "tesla",
        }],
    )
    entry.add_to_hass(hass)
    return entry


def _real_number(hass: HomeAssistant, entry: MockConfigEntry) -> ApplianceMinBatterySocStartNumber:
    num = ApplianceMinBatterySocStartNumber(PvExcessCoordinator(hass, entry), "tesla", "Tesla")
    num.hass = hass
    num.async_write_ha_state = MagicMock()
    return num


class TestSeedingAndPersistence:
    async def test_seeded_from_subentry_value(self, hass: HomeAssistant):
        coord = PvExcessCoordinator(hass, _tesla_entry(hass))
        assert coord.appliance_min_battery_soc_start == {"tesla": 30}

    async def test_not_seeded_when_subentry_has_no_value(self, hass: HomeAssistant):
        coord = PvExcessCoordinator(hass, _tesla_entry(hass, data={CONF_APPLIANCE_NAME: "Tesla"}))
        assert coord.appliance_min_battery_soc_start == {}

    async def test_written_value_survives_a_new_coordinator(self, hass: HomeAssistant):
        entry = _tesla_entry(hass)
        num = _real_number(hass, entry)
        await num.async_set_native_value(85)
        assert entry.subentries["tesla"].data[CONF_MIN_BATTERY_SOC_START] == 85.0
        assert PvExcessCoordinator(hass, entry).appliance_min_battery_soc_start == {"tesla": 85.0}
        await num.async_set_native_value(0)
        assert CONF_MIN_BATTERY_SOC_START not in entry.subentries["tesla"].data
        assert PvExcessCoordinator(hass, entry).appliance_min_battery_soc_start == {}


class TestNoReload:
    """Decided by _async_update_listener (custom_components/pv_excess_control/__init__.py).

    The listener reloads only when entry.data (minus _RUNTIME_STATE_KEYS) or the subentry COUNT
    differs from the snapshot taken at setup. It never looks inside a subentry's data, so a
    number write, which only rewrites subentry.data, takes the "skip reload" branch.
    """

    @staticmethod
    def _wire(hass: HomeAssistant, entry: MockConfigEntry) -> AsyncMock:
        hass.data.setdefault(DOMAIN, {}).update({
            f"{entry.entry_id}_config_snapshot": dict(entry.data),
            f"{entry.entry_id}_subentry_count": len(entry.subentries),
        })
        reload = AsyncMock()
        hass.config_entries.async_reload = reload
        entry.add_update_listener(_async_update_listener)
        return reload

    async def test_number_write_does_not_reload(self, hass: HomeAssistant):
        entry = _tesla_entry(hass)
        reload = self._wire(hass, entry)
        fired = []

        async def _spy(h, e):
            fired.append(dict(e.subentries["tesla"].data))

        entry.add_update_listener(_spy)
        num = _real_number(hass, entry)

        for value in (85, 70, 0, 30):
            await num.async_set_native_value(value)
            await hass.async_block_till_done()

        assert len(fired) == 4, "the update listener must really have run for every write"
        reload.assert_not_called()
        assert entry.subentries["tesla"].data[CONF_MIN_BATTERY_SOC_START] == 30.0

    async def test_form_edit_reaches_the_coordinator_without_reload(self, hass: HomeAssistant):
        entry = _tesla_entry(hass)
        reload = self._wire(hass, entry)
        coord = PvExcessCoordinator(hass, entry)
        hass.data[DOMAIN][entry.entry_id] = coord
        subentry = entry.subentries["tesla"]

        def seen():
            return coord._get_appliance_config_by_id("tesla")

        hass.config_entries.async_update_subentry(
            entry, subentry,
            data={**TESLA, CONF_MIN_BATTERY_SOC_START: 95, "min_daily_runtime": 60, "appliance_priority": 7},
        )
        await hass.async_block_till_done()
        assert (seen().min_battery_soc_start, seen().priority) == (95, 7)
        assert seen().min_daily_runtime == timedelta(minutes=60)

        cleared = {k: v for k, v in TESLA.items() if k != CONF_MIN_BATTERY_SOC_START}
        hass.config_entries.async_update_subentry(entry, subentry, data=cleared)
        await hass.async_block_till_done()
        assert seen().min_battery_soc_start is None
        assert seen().min_daily_runtime is None
        reload.assert_not_called()

    async def test_control_adding_a_subentry_still_reloads(self, hass: HomeAssistant):
        entry = _tesla_entry(hass)
        reload = self._wire(hass, entry)
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            data=MappingProxyType({CONF_APPLIANCE_NAME: "Pool"}),
            subentry_type="appliance", title="Pool", unique_id=None,
        ))
        await hass.async_block_till_done()
        reload.assert_awaited_once()


def _power(soc: float) -> PowerState:
    return PowerState(
        pv_production=4000, grid_export=2000, grid_import=0, load_power=2000, excess_power=2000,
        battery_soc=soc, battery_power=None, ev_soc=None, timestamp=datetime.now(timezone.utc),
    )


class TestGateFollowsTheNumber:
    """Number value -> coordinator config -> optimizer: blocks OFF->ON only, never stops a run."""

    def _decide(self, coordinator_factory, runtime, soc, is_on):
        coord = coordinator_factory()
        coord.config_entry.subentries = {"tesla": _sub(dict(TESLA))}
        coord.appliance_min_battery_soc_start = runtime
        cfg = coord._get_appliance_config_by_id("tesla")
        app = _make_appliance(id="tesla", nominal_power=1000.0, min_battery_soc_start=cfg.min_battery_soc_start)
        state = _make_state(id="tesla", is_on=is_on, current_power=1000.0 if is_on else 0.0)
        power = _power(soc)
        return _optimizer_for_tests().optimize(
            power_state=power, appliances=[app], appliance_states=[state],
            plan=_empty_plan(), power_history=[power], tariff=_make_tariff(),
        ).decisions[0]

    def test_off_appliance_waits_below_the_number(self, coordinator_factory):
        d = self._decide(coordinator_factory, {"tesla": 85.0}, soc=60.0, is_on=False)
        assert d.action == Action.IDLE
        assert "60%" in d.reason and "85%" in d.reason

    def test_off_appliance_starts_once_the_number_is_lowered_to_the_soc(self, coordinator_factory):
        d = self._decide(coordinator_factory, {"tesla": 60.0}, soc=60.0, is_on=False)
        assert d.action in (Action.ON, Action.SET_CURRENT)

    def test_off_appliance_starts_when_number_is_zero(self, coordinator_factory):
        d = self._decide(coordinator_factory, {"tesla": None}, soc=5.0, is_on=False)
        assert d.action in (Action.ON, Action.SET_CURRENT)

    def test_running_charge_is_not_stopped_when_number_is_raised_above_soc(self, coordinator_factory):
        before = self._decide(coordinator_factory, {}, soc=60.0, is_on=True)
        assert before.action not in (Action.IDLE, Action.OFF)
        for raised in (61.0, 85.0, 100.0):
            d = self._decide(coordinator_factory, {"tesla": raised}, soc=60.0, is_on=True)
            assert d.action not in (Action.IDLE, Action.OFF), (raised, d)

    async def test_running_charge_not_stopped_after_a_real_number_write(self, coordinator_factory):
        coord = coordinator_factory()
        coord.config_entry.subentries = {"tesla": _sub(dict(TESLA))}
        num = ApplianceMinBatterySocStartNumber(coord, "tesla", "Tesla")
        num.hass = MagicMock()
        num.async_write_ha_state = MagicMock()
        await num.async_set_native_value(95)
        cfg = coord._get_appliance_config_by_id("tesla")
        assert cfg.min_battery_soc_start == 95.0
        app = _make_appliance(id="tesla", nominal_power=1000.0, min_battery_soc_start=cfg.min_battery_soc_start)
        state = _make_state(id="tesla", is_on=True, current_power=1000.0)
        power = _power(50.0)
        d = _optimizer_for_tests().optimize(
            power_state=power, appliances=[app], appliance_states=[state],
            plan=_empty_plan(), power_history=[power], tariff=_make_tariff(),
        ).decisions[0]
        assert d.action not in (Action.IDLE, Action.OFF)
