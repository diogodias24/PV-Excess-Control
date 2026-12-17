"""Daily runtime / energy / activations survive a restart.

Pure tests for ``daily_counters`` and the optimizer's reading of restored
runtime, plus coordinator tests that use an in-memory stand-in for the HA
``Store`` (and one against the real ``Store`` via ``hass_storage``).
"""
from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.pv_excess_control.const import DOMAIN
from custom_components.pv_excess_control.daily_counters import (
    STORAGE_VERSION,
    DailyCounters,
    build_payload,
    parse_payload,
)
from custom_components.pv_excess_control.models import (
    ApplianceState,
    BatteryStrategy,
    BatteryTarget,
    Plan,
    PowerState,
    TariffInfo,
)
from custom_components.pv_excess_control.optimizer import Optimizer

TODAY = date(2026, 11, 3)
TOMORROW = date(2026, 11, 4)


# ---------------------------------------------------------------------------
# Pure serialisation
# ---------------------------------------------------------------------------

class TestPayload:
    def test_round_trip_same_day(self):
        counters = {
            "pump": DailyCounters(runtime_seconds=12240.0, energy_kwh=3.4, activations=2),
            "tesla": DailyCounters(runtime_seconds=0.0, energy_kwh=0.0, activations=0),
        }
        payload = build_payload(TODAY, counters)
        assert parse_payload(payload, TODAY, {"pump", "tesla"}) == counters

    def test_stored_date_not_today_starts_at_zero(self):
        payload = build_payload(TODAY, {"pump": DailyCounters(100.0, 1.0, 1)})
        assert parse_payload(payload, TOMORROW, {"pump"}) == {}

    def test_ids_that_no_longer_exist_are_ignored(self):
        payload = build_payload(
            TODAY,
            {"pump": DailyCounters(100.0, 1.0, 1), "gone": DailyCounters(50.0, 0.5, 4)},
        )
        assert set(parse_payload(payload, TODAY, {"pump"})) == {"pump"}

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            [],
            "garbage",
            42,
            {},
            {"date": TODAY.isoformat()},
            {"date": TODAY.isoformat(), "appliances": "x"},
            {"date": 20261103, "appliances": {}},
        ],
    )
    def test_corrupt_or_missing_payload_gives_empty(self, raw):
        assert parse_payload(raw, TODAY, {"pump"}) == {}

    @pytest.mark.parametrize(
        "entry",
        [
            None,
            "x",
            {},
            {"runtime_seconds": "5", "energy_kwh": 1.0, "activations": 1},
            {"runtime_seconds": -1.0, "energy_kwh": 1.0, "activations": 1},
            {"runtime_seconds": math.nan, "energy_kwh": 1.0, "activations": 1},
            {"runtime_seconds": math.inf, "energy_kwh": 1.0, "activations": 1},
            {"runtime_seconds": 1.0, "energy_kwh": -0.1, "activations": 1},
            {"runtime_seconds": 1.0, "energy_kwh": 1.0, "activations": -1},
            {"runtime_seconds": 1.0, "energy_kwh": 1.0, "activations": 1.5},
            {"runtime_seconds": True, "energy_kwh": 1.0, "activations": 1},
            {"runtime_seconds": 1.0, "energy_kwh": 1.0, "activations": True},
        ],
    )
    def test_malformed_entry_dropped_others_kept(self, entry):
        payload = {
            "date": TODAY.isoformat(),
            "appliances": {
                "bad": entry,
                "good": {"runtime_seconds": 60.0, "energy_kwh": 0.1, "activations": 1},
            },
        }
        assert parse_payload(payload, TODAY, {"bad", "good"}) == {
            "good": DailyCounters(60.0, 0.1, 1)
        }

    def test_runtime_is_capped_at_one_day(self):
        payload = {
            "date": TODAY.isoformat(),
            "appliances": {
                "pump": {"runtime_seconds": 999999.0, "energy_kwh": 1.0, "activations": 1}
            },
        }
        assert parse_payload(payload, TODAY, {"pump"})["pump"].runtime_seconds == 86400.0

    def test_integer_values_accepted(self):
        payload = {
            "date": TODAY.isoformat(),
            "appliances": {"pump": {"runtime_seconds": 30, "energy_kwh": 0, "activations": 0}},
        }
        assert parse_payload(payload, TODAY, {"pump"}) == {"pump": DailyCounters(30.0, 0.0, 0)}


# ---------------------------------------------------------------------------
# Optimizer: restored runtime must not produce a deadline must-run
# ---------------------------------------------------------------------------

def _pump_config(sample_appliance_config, **overrides):
    return replace(
        sample_appliance_config,
        id="pump",
        name="Pool pump",
        entity_id="switch.pool_pump",
        priority=500,
        min_daily_runtime=timedelta(hours=6),
        schedule_deadline=time(18, 30),
        **overrides,
    )


def _run_optimizer(config, state):
    now = datetime(2026, 11, 3, 18, 24, 0, tzinfo=timezone.utc)
    power = PowerState(
        pv_production=0, grid_export=0, grid_import=800, load_power=800,
        excess_power=-800, battery_soc=60, battery_power=-800, ev_soc=None,
        timestamp=now,
    )
    plan = Plan(
        created_at=now, horizon=timedelta(hours=8), entries=[],
        battery_target=BatteryTarget(
            target_soc=80, target_time=now, strategy=BatteryStrategy.BALANCED
        ),
        confidence=0.75,
    )
    tariff = TariffInfo(
        current_price=0.2, feed_in_tariff=0.08,
        cheap_price_threshold=0.15, battery_charge_price_threshold=0.1,
    )
    opt = Optimizer(now_provider=lambda tz=None: now, min_good_samples=1)
    return opt.optimize(
        power_state=power, appliances=[config], appliance_states=[state],
        plan=plan, power_history=[power], tariff=tariff,
    )


def _idle_state(runtime):
    return ApplianceState(
        appliance_id="pump", is_on=False, current_power=0.0, current_amperage=None,
        runtime_today=runtime, energy_today=0.0, last_state_change=None,
        ev_connected=None,
    )


class TestDeadlineMustRunAfterRestore:
    def test_zeroed_runtime_triggers_deadline_must_run(self, sample_appliance_config):
        """The bug: runtime reset to 0 at 18:24 makes the 18:30 deadline fire."""
        result = _run_optimizer(
            _pump_config(sample_appliance_config), _idle_state(timedelta())
        )
        assert "Deadline must-run" in result.decisions[0].reason

    def test_restored_runtime_over_minimum_has_no_must_run(self, sample_appliance_config):
        result = _run_optimizer(
            _pump_config(sample_appliance_config), _idle_state(timedelta(hours=6, minutes=10))
        )
        assert all("Deadline must-run" not in d.reason for d in result.decisions)


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------

class FakeStore:
    """In-memory stand-in for homeassistant.helpers.storage.Store."""

    def __init__(self, data=None, load_error: Exception | None = None):
        self.data = data
        self.load_error = load_error
        self.saves = 0
        self.delayed = []

    async def async_load(self):
        if self.load_error is not None:
            raise self.load_error
        return self.data

    async def async_save(self, data):
        self.saves += 1
        self.data = data

    def async_delay_save(self, data_func, delay=0):
        self.delayed.append((data_func, delay))

    def flush(self):
        """Run the most recent delayed save, as the timer would."""
        data_func, _ = self.delayed.pop()
        self.data = data_func()


def _build(coordinator_factory, store, *, ids=("pump", "tesla")):
    coord = coordinator_factory()
    coord.config_entry.subentries = {i: MagicMock() for i in ids}
    coord._daily_store = store
    coord._counters_date = TODAY
    coord._daily_save_pending = False
    coord._last_saved_payload = None
    return coord


def _on_state(entity_id="switch.pool_pump", state="on"):
    return SimpleNamespace(state=state, attributes={})


def _config(sample_appliance_config, appliance_id="pump", entity="switch.pool_pump"):
    return replace(sample_appliance_config, id=appliance_id, entity_id=entity)


@pytest.fixture
def today(monkeypatch):
    """Pin the coordinator's notion of 'today' (HA local date)."""
    clock = {"day": TODAY}

    def _now():
        d = clock["day"]
        return datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        "custom_components.pv_excess_control.coordinator.dt_util.now", _now
    )
    return clock


class TestCoordinatorRestore:
    async def test_restart_mid_day_keeps_runtime_energy_activations(
        self, coordinator_factory, sample_appliance_config, today
    ):
        store = FakeStore()
        before = _build(coordinator_factory, store)
        before.appliance_states["pump"] = replace(
            _idle_state(timedelta(hours=3, minutes=24)),
            energy_today=2.5, activations_today=3,
        )
        before._activations_today["pump"] = 3
        await before.async_save_daily_counters()

        after = _build(coordinator_factory, store)
        await after.async_restore_daily_counters()

        restored = after.appliance_states["pump"]
        assert restored.runtime_today == timedelta(hours=3, minutes=24)
        assert restored.energy_today == pytest.approx(2.5)
        assert restored.activations_today == 3
        assert after._activations_today["pump"] == 3

    async def test_first_cycle_continues_from_restored_values(
        self, coordinator_factory, sample_appliance_config, today
    ):
        store = FakeStore(build_payload(TODAY, {"pump": DailyCounters(3600.0, 1.0, 2)}))
        coord = _build(coordinator_factory, store)
        await coord.async_restore_daily_counters()
        coord.hass.states.get = MagicMock(return_value=_on_state())

        states = coord._get_appliance_states([_config(sample_appliance_config)])

        assert states["pump"].runtime_today == timedelta(hours=1, seconds=30)
        assert states["pump"].activations_today == 2  # ON at startup is not a new activation

    async def test_activation_counted_after_restore_on_real_off_to_on(
        self, coordinator_factory, sample_appliance_config, today
    ):
        store = FakeStore(build_payload(TODAY, {"pump": DailyCounters(0.0, 0.0, 2)}))
        coord = _build(coordinator_factory, store)
        await coord.async_restore_daily_counters()
        config = _config(sample_appliance_config)

        coord.hass.states.get = MagicMock(return_value=_on_state(state="off"))
        coord._get_appliance_states([config])
        coord.hass.states.get = MagicMock(return_value=_on_state(state="on"))
        states = coord._get_appliance_states([config])

        assert states["pump"].activations_today == 3

    async def test_restart_after_midnight_starts_at_zero(
        self, coordinator_factory, today
    ):
        store = FakeStore(build_payload(TODAY, {"pump": DailyCounters(3600.0, 1.0, 2)}))
        today["day"] = TOMORROW
        coord = _build(coordinator_factory, store)
        await coord.async_restore_daily_counters()

        assert coord.appliance_states == {}
        assert coord._activations_today == {}
        assert coord._counters_date == TOMORROW

    @pytest.mark.parametrize("stored", [None, "garbage", [1, 2], {"date": "nope"}])
    async def test_corrupt_or_missing_store_starts_at_zero(
        self, coordinator_factory, today, stored
    ):
        coord = _build(coordinator_factory, FakeStore(stored))
        await coord.async_restore_daily_counters()
        assert coord.appliance_states == {}
        assert coord._activations_today == {}

    async def test_store_read_error_starts_at_zero_without_raising(
        self, coordinator_factory, today
    ):
        coord = _build(coordinator_factory, FakeStore(load_error=ValueError("bad json")))
        await coord.async_restore_daily_counters()
        assert coord.appliance_states == {}

    async def test_removed_appliance_is_not_restored(self, coordinator_factory, today):
        store = FakeStore(
            build_payload(
                TODAY,
                {"pump": DailyCounters(60.0, 0.1, 1), "gone": DailyCounters(60.0, 0.1, 9)},
            )
        )
        coord = _build(coordinator_factory, store, ids=("pump",))
        await coord.async_restore_daily_counters()
        assert set(coord.appliance_states) == {"pump"}
        assert "gone" not in coord._activations_today

    async def test_no_store_is_a_no_op(self, coordinator_factory):
        coord = coordinator_factory()
        await coord.async_restore_daily_counters()
        await coord.async_save_daily_counters()
        coord._schedule_daily_save()
        assert coord.appliance_states == {}

    async def test_restored_pump_over_minimum_gets_no_deadline_must_run(
        self, coordinator_factory, sample_appliance_config, today
    ):
        store = FakeStore(
            build_payload(TODAY, {"pump": DailyCounters(6.2 * 3600, 5.0, 1)})
        )
        coord = _build(coordinator_factory, store)
        await coord.async_restore_daily_counters()

        result = _run_optimizer(
            _pump_config(sample_appliance_config), coord.appliance_states["pump"]
        )
        assert all("Deadline must-run" not in d.reason for d in result.decisions)


class TestCoordinatorSave:
    async def test_midnight_reset_overwrites_the_store(
        self, coordinator_factory, today
    ):
        store = FakeStore(build_payload(TODAY, {"pump": DailyCounters(3600.0, 1.0, 2)}))
        coord = _build(coordinator_factory, store)
        await coord.async_restore_daily_counters()
        today["day"] = TOMORROW

        coord.reset_daily()
        store.flush()

        assert store.data == build_payload(
            TOMORROW, {"pump": DailyCounters(0.0, 0.0, 0)}
        )
        # And a restart right after midnight starts at zero.
        again = _build(coordinator_factory, store)
        await again.async_restore_daily_counters()
        assert again.appliance_states["pump"].runtime_today == timedelta()
        assert again.appliance_states["pump"].activations_today == 0

    async def test_save_is_debounced_and_skipped_when_unchanged(
        self, coordinator_factory, today
    ):
        store = FakeStore()
        coord = _build(coordinator_factory, store)
        coord.appliance_states["pump"] = _idle_state(timedelta(minutes=5))

        coord._schedule_daily_save()
        coord._schedule_daily_save()  # one write already pending
        assert len(store.delayed) == 1

        store.flush()
        coord._schedule_daily_save()  # nothing changed since the write
        assert store.delayed == []

        coord.appliance_states["pump"] = _idle_state(timedelta(minutes=6))
        coord._schedule_daily_save()
        assert len(store.delayed) == 1

    async def test_unload_saves_immediately(self, coordinator_factory, today):
        from custom_components.pv_excess_control import async_unload_entry

        store = FakeStore()
        coord = _build(coordinator_factory, store)
        coord.appliance_states["pump"] = _idle_state(timedelta(hours=1))
        coord._schedule_daily_save()  # a delayed write is pending
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coord}},
            config_entries=SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True)),
            services=SimpleNamespace(async_remove=MagicMock()),
        )

        assert await async_unload_entry(hass, SimpleNamespace(entry_id="entry"))

        assert store.saves == 1
        assert store.data["appliances"]["pump"]["runtime_seconds"] == 3600.0
        assert coord._daily_save_pending is False

    async def test_setup_restores_and_registers_stop_save(self, coordinator_factory, today):
        store = FakeStore(build_payload(TODAY, {"pump": DailyCounters(60.0, 0.1, 1)}))
        coord = _build(coordinator_factory, store)

        await coord._async_setup()

        assert coord.appliance_states["pump"].runtime_today == timedelta(seconds=60)
        coord.hass.bus.async_listen_once.assert_called_once()
        await coord._async_save_on_stop(MagicMock())
        assert store.saves == 1

    async def test_persisting_never_touches_config_entry_data(
        self, coordinator_factory, today
    ):
        """Runtime-state rule: no entry update, so no reload (see _RUNTIME_STATE_KEYS)."""
        store = FakeStore()
        coord = _build(coordinator_factory, store)
        coord.hass.config_entries.async_update_entry = MagicMock()
        data_before = dict(coord.config_entry.data)

        await coord.async_restore_daily_counters()
        coord.appliance_states["pump"] = _idle_state(timedelta(minutes=5))
        coord._schedule_daily_save()
        store.flush()
        coord.reset_daily()
        await coord.async_save_daily_counters()

        coord.hass.config_entries.async_update_entry.assert_not_called()
        assert dict(coord.config_entry.data) == data_before


async def test_real_store_round_trip(hass, hass_storage, coordinator_factory, today):
    """Same flow against the real HA Store (storage key, version, JSON shape)."""
    from homeassistant.helpers.storage import Store

    key = f"{DOMAIN}.entry.daily_counters"
    first = _build(coordinator_factory, Store(hass, STORAGE_VERSION, key))
    first.appliance_states["pump"] = replace(
        _idle_state(timedelta(hours=2)), energy_today=1.5, activations_today=1
    )
    first._activations_today["pump"] = 1
    await first.async_save_daily_counters()
    assert hass_storage[key]["version"] == STORAGE_VERSION

    second = _build(coordinator_factory, Store(hass, STORAGE_VERSION, key))
    await second.async_restore_daily_counters()
    assert second.appliance_states["pump"].runtime_today == timedelta(hours=2)
    assert second.appliance_states["pump"].energy_today == pytest.approx(1.5)
    assert second._activations_today["pump"] == 1
