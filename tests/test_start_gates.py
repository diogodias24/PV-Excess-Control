"""every start path enforces the start gates; shed-OFF is not held below the start SoC.

The case behind it: the battery inverter drops out for a minute, so a cycle sees battery SoC
None and excess None. The pool pump (start gate SoC >= 95 %, battery at 42 %) was started by
PREEMPT with nothing to shed, then held on by switch_interval on the battery.

D1 PREEMPT: needs a real shed, re-checks the candidate's start gates, uses ALLOCATE's budget.
D2 SoC start gate fails closed when a SoC sensor is configured but unavailable.
D3 no start in a cycle without a current excess reading.
D4 shed-OFF bypasses switch_interval on sustained import (most recent readings) and when
   the battery is clearly below the appliance's own start SoC.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, time as dtime, timedelta
from unittest.mock import MagicMock

import pytest

from custom_components.pv_excess_control.models import (
    Action,
    BatteryDischargeAction,
    ControlDecision,
    OptimizerResult,
    PowerState,
)
from tests.test_init import MockState, _make_config_entry, _make_coordinator
from tests.test_optimizer import (
    _empty_plan,
    _make_appliance,
    _make_state,
    _make_tariff,
    _optimizer_for_tests,
    _utcnow,
)


def _ps(excess: float | None, soc: float | None = None) -> PowerState:
    return PowerState(
        pv_production=4000.0, grid_export=None, grid_import=None, load_power=4000.0,
        excess_power=excess, battery_soc=soc, battery_power=None, ev_soc=None,
        timestamp=_utcnow(),
    )


def _history(values: list[float | None], soc: float | None = None) -> list[PowerState]:
    return [_ps(v, soc) for v in values]


def _pool(**kw):
    """A pool pump: priority 500, 1000 W, start gate 95 %, own 120 s window."""
    gate = kw.pop("min_battery_soc_start", 95.0)
    window = kw.pop("averaging_window", 120)
    app = _make_appliance(
        id="pool", name="Pool Pump", priority=500, nominal_power=1000.0,
        min_battery_soc_start=gate, **kw,
    )
    return replace(app, averaging_window=window, switch_interval=900, restart_interval=900)


def _heater(**kw):
    """A running lower-priority load that PREEMPT may shed."""
    return _make_appliance(id="heater", name="Heater", priority=700, nominal_power=600.0, **kw)


def _run(opt, current, history, apps, states, **kw):
    result = opt.optimize(
        power_state=current, appliances=apps, appliance_states=states,
        plan=_empty_plan(), power_history=history, **{"tariff": _make_tariff(), **kw},
    )
    return {d.appliance_id: d for d in result.decisions}


# 56 sunny samples then a dip: global mean ~1440 W, the pump's
# own window (4 entries) only sees the dip.
_SUNNY_THEN_DIP = [1500.0] * 56 + [-150.0, 400.0, 640.0]


# ---------------------------------------------------------------------------
# D1: PREEMPT
# ---------------------------------------------------------------------------

class TestPreemptNeedsARealShed:
    def test_nothing_to_shed_does_not_start(self):
        """No lower-priority load running: PREEMPT must not start the pump on the global average."""
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(640.0)
        d = _run(opt, current, _history(_SUNNY_THEN_DIP) + [current],
                 [_pool(min_battery_soc_start=None)], [_make_state(id="pool")])
        assert d["pool"].action == Action.IDLE
        assert d["pool"].reason.startswith("Insufficient excess")
        assert "Preemption" not in d["pool"].reason

    def test_nothing_to_shed_soc_below_gate_does_not_start(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(640.0, soc=42.0)
        d = _run(opt, current, _history(_SUNNY_THEN_DIP, soc=42.0) + [current],
                 [_pool()], [_make_state(id="pool")])
        assert d["pool"].action == Action.IDLE
        assert d["pool"].reason == "Waiting for battery SoC 42% >= 95%"

    def test_soc_and_excess_unavailable_does_not_start(self):
        """SoC None (sensor configured), excess None, history good."""
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(None, soc=None)
        d = _run(opt, current, _history(_SUNNY_THEN_DIP, soc=42.0) + [current],
                 [_pool()], [_make_state(id="pool")], battery_soc_configured=True)
        assert d["pool"].action == Action.IDLE
        assert d["pool"].reason == "Waiting for battery SoC (sensor unavailable)"


class TestPreemptRechecksStartGates:
    def _setup(self, soc):
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(1100.0, soc=soc)
        history = _history([1100.0] * 10, soc=soc) + [current]
        apps = [_pool(averaging_window=None), _heater()]
        states = [_make_state(id="pool"), _make_state(id="heater", is_on=True, current_power=600.0)]
        return opt, current, history, apps, states

    def test_soc_unavailable_neither_starts_candidate_nor_sheds_lower(self):
        opt, current, history, apps, states = self._setup(soc=None)
        d = _run(opt, current, history, apps, states, battery_soc_configured=True)
        assert d["pool"].action == Action.IDLE
        assert d["heater"].action == Action.ON
        assert "Preempted" not in d["heater"].reason

    def test_soc_below_gate_neither_starts_candidate_nor_sheds_lower(self):
        opt, current, history, apps, states = self._setup(soc=42.0)
        d = _run(opt, current, history, apps, states)
        assert d["pool"].action == Action.IDLE
        assert d["heater"].action == Action.ON

    def test_soc_ok_still_preempts(self):
        """Control: with the gate met, 1100 + 600 >= 1200 and the heater is preempted."""
        opt, current, history, apps, states = self._setup(soc=96.0)
        d = _run(opt, current, history, apps, states)
        assert d["pool"].action == Action.ON
        assert d["pool"].reason == "Preemption: started after shedding lower-priority appliances"
        assert d["heater"].action == Action.OFF
        assert d["heater"].reason == "Preempted for higher-priority Pool Pump"

    @pytest.mark.parametrize("gate", ["soc", "activations", "window"])
    def test_preempt_phase_rechecks_gates_itself(self, gate):
        """Defence in depth: even an 'insufficient excess' IDLE handed to PREEMPT is re-gated."""
        opt = _optimizer_for_tests(min_good_samples=1)
        pool = _pool(averaging_window=None)
        pool_state = _make_state(id="pool")
        soc = 96.0
        if gate == "soc":
            soc = 42.0
        elif gate == "activations":
            pool = replace(pool, max_daily_activations=1)
            pool_state = _make_state(id="pool", activations_today=1)
        else:
            opt = _optimizer_for_tests(min_good_samples=1, now_provider=lambda tz=None: datetime(2026, 11, 23, 20, 0))
            pool = replace(pool, end_before=dtime(19, 20))
        heater = _heater()
        heater_state = _make_state(id="heater", is_on=True, current_power=600.0)
        apps = [pool, heater]
        state_by_id = {"pool": pool_state, "heater": heater_state}
        opt._config_by_id = {a.id: a for a in apps}
        opt._state_by_id = state_by_id
        opt._reverse_deps = {}
        opt._appliance_avg_excess = {}
        opt._battery_soc = soc
        opt._battery_soc_configured = True
        opt._avg_excess = 1100.0
        decisions = [
            ControlDecision("pool", Action.IDLE, None, "Insufficient excess (1100W < 1200W needed)", False),
            ControlDecision("heater", Action.ON, None, "Staying on", False),
        ]
        opt._preempt(decisions, apps, state_by_id, 1100.0, 1100.0)
        by_id = {d.appliance_id: d for d in decisions}
        assert by_id["pool"].action == Action.IDLE
        assert by_id["heater"].action == Action.ON


class TestPreemptUsesAllocateBudget:
    def test_per_appliance_window_budget_is_used(self):
        """ALLOCATE judged the pump on its own 4-entry window (~380 W). PREEMPT must too:
        380 + 600 freed < 1200, so no preemption, although the global mean (~1440 W) would pass."""
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(640.0)
        d = _run(
            opt, current, _history(_SUNNY_THEN_DIP) + [current],
            [_pool(min_battery_soc_start=None), _heater()],
            [_make_state(id="pool"), _make_state(id="heater", is_on=True, current_power=600.0)],
        )
        assert d["pool"].action == Action.IDLE
        assert d["heater"].action == Action.ON

    def test_global_budget_used_when_no_window(self):
        """Control: without a per-appliance window the global mean applies (today's behaviour)."""
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(1100.0)
        d = _run(
            opt, current, _history([1100.0] * 10) + [current],
            [_pool(min_battery_soc_start=None, averaging_window=None), _heater()],
            [_make_state(id="pool"), _make_state(id="heater", is_on=True, current_power=600.0)],
        )
        assert d["pool"].action == Action.ON
        assert d["heater"].action == Action.OFF


class TestPreemptDisplacesStartsDecidedThisCycle:
    """An appliance ALLOCATE decided to start this cycle is not running: displacing it is
    priority reordering. It stays off (IDLE, no OFF command) and is labelled as deferred."""

    def test_displaced_start_is_idle_and_labelled(self):
        opt = _optimizer_for_tests(min_good_samples=1)
        current = _ps(1100.0)
        fan = _make_appliance(id="fan", name="Fan", priority=800, nominal_power=300.0)
        d = _run(
            opt, current, [current],
            [_pool(min_battery_soc_start=None, averaging_window=None), _heater(), fan],
            [_make_state(id="pool"), _make_state(id="heater", is_on=True, current_power=600.0),
             _make_state(id="fan")],
        )
        assert d["pool"].action == Action.ON
        assert d["pool"].reason == "Preemption: started after shedding lower-priority appliances"
        assert d["heater"].action == Action.OFF
        assert d["fan"].action == Action.IDLE
        assert d["fan"].reason == "Deferred for higher-priority Pool Pump"

    def test_only_displaced_starts_label_says_instead(self):
        opt = _optimizer_for_tests(min_good_samples=1)
        pool = _pool(min_battery_soc_start=None, averaging_window=None)
        fan = _make_appliance(id="fan", name="Fan", priority=800, nominal_power=300.0)
        apps = [pool, fan]
        state_by_id = {"pool": _make_state(id="pool"), "fan": _make_state(id="fan")}
        opt._config_by_id = {a.id: a for a in apps}
        opt._state_by_id = state_by_id
        opt._reverse_deps = {}
        opt._appliance_avg_excess = {}
        opt._battery_soc = None
        opt._battery_soc_configured = False
        opt._avg_excess = 1000.0
        decisions = [
            ControlDecision("pool", Action.IDLE, None, "Insufficient excess (1000W < 1200W needed)", False),
            ControlDecision("fan", Action.ON, None, "Excess available (1300W >= 500W needed)", False),
        ]
        opt._preempt(decisions, apps, state_by_id, 1000.0, 1000.0)
        by_id = {d.appliance_id: d for d in decisions}
        assert by_id["pool"].action == Action.ON
        assert by_id["pool"].reason == "Preemption: started instead of lower-priority appliances"
        assert by_id["fan"].action == Action.IDLE


# ---------------------------------------------------------------------------
# D2: SoC start gate fails closed when the configured sensor is unavailable
# ---------------------------------------------------------------------------

class TestSocGateFailsClosed:
    def _run1(self, soc, configured, is_on=False):
        opt = _optimizer_for_tests()
        current = _ps(2000.0, soc=soc)
        kw = {"battery_soc_configured": configured} if configured is not None else {}
        state = _make_state(id="pool", is_on=is_on, current_power=1000.0 if is_on else 0.0)
        return _run(opt, current, [current], [_pool(averaging_window=None)], [state], **kw)["pool"]

    def test_configured_sensor_unavailable_blocks_start(self):
        d = self._run1(soc=None, configured=True)
        assert d.action == Action.IDLE
        assert d.reason == "Waiting for battery SoC (sensor unavailable)"

    def test_no_sensor_configured_keeps_graceful_no_op(self):
        d = self._run1(soc=None, configured=False)
        assert d.action == Action.ON

    def test_default_is_not_configured(self):
        d = self._run1(soc=None, configured=None)
        assert d.action == Action.ON

    def test_running_appliance_unaffected(self):
        d = self._run1(soc=None, configured=True, is_on=True)
        assert d.action == Action.ON

    def test_safety_only_path_also_fails_closed(self):
        """Too few good samples (ASSESS None): the gate still reports the unavailable sensor."""
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(None, soc=None)
        d = _run(opt, current, [current], [_pool(averaging_window=None)], [_make_state(id="pool")],
                 battery_soc_configured=True)
        assert d["pool"].action == Action.IDLE
        assert d["pool"].reason == "Waiting for battery SoC (sensor unavailable)"


# ---------------------------------------------------------------------------
# D3: no start in a cycle without a current excess reading
# ---------------------------------------------------------------------------

_NO_EXCESS_REASON = "Waiting for current excess reading (sensor unavailable)"


class TestNoStartWithoutCurrentExcess:
    def test_standard_appliance_not_started_on_average(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(None)
        d = _run(opt, current, _history([1520.0] * 10) + [current],
                 [_pool(min_battery_soc_start=None, averaging_window=None)], [_make_state(id="pool")])
        assert d["pool"].action == Action.IDLE
        assert d["pool"].reason == _NO_EXCESS_REASON

    def test_dynamic_appliance_not_started_on_average(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        car = _make_appliance(
            id="car", dynamic_current=True, min_current=6.0, max_current=16.0,
            current_entity="number.car_current", nominal_power=3680.0,
        )
        current = _ps(None)
        d = _run(opt, current, _history([3000.0] * 10) + [current], [car], [_make_state(id="car")])
        assert d["car"].action == Action.IDLE
        assert d["car"].reason == _NO_EXCESS_REASON

    def test_running_appliance_is_not_stopped(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(None)
        d = _run(opt, current, _history([1520.0] * 10) + [current],
                 [_pool(min_battery_soc_start=None, averaging_window=None)],
                 [_make_state(id="pool", is_on=True, current_power=1000.0)])
        assert d["pool"].action == Action.ON

    def test_preempt_does_not_run(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(None)
        d = _run(opt, current, _history([1100.0] * 10) + [current],
                 [_pool(min_battery_soc_start=None, averaging_window=None), _heater()],
                 [_make_state(id="pool"), _make_state(id="heater", is_on=True, current_power=600.0)])
        assert d["pool"].action == Action.IDLE
        assert d["heater"].action == Action.ON

    def test_dependency_not_started_for_blocked_dependent(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        pump = _make_appliance(id="pump", name="Pump", priority=600, nominal_power=300.0)
        heat = _make_appliance(id="heat", name="Heat", priority=400, nominal_power=1000.0,
                               requires_appliance="pump")
        current = _ps(None)
        d = _run(opt, current, _history([3000.0] * 10) + [current], [pump, heat],
                 [_make_state(id="pump"), _make_state(id="heat")])
        assert d["heat"].action == Action.IDLE
        assert d["pump"].action == Action.IDLE

    def test_manual_override_still_acts(self):
        """An explicit user override is a command, not an excess decision."""
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(None)
        d = _run(opt, current, _history([1520.0] * 10) + [current],
                 [_pool(min_battery_soc_start=None, averaging_window=None, override_active=True)],
                 [_make_state(id="pool")])
        assert d["pool"].action == Action.ON

    def test_start_allowed_again_when_reading_returns(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(1520.0)
        d = _run(opt, current, _history([1520.0] * 10) + [current],
                 [_pool(min_battery_soc_start=None, averaging_window=None)], [_make_state(id="pool")])
        assert d["pool"].action == Action.ON


# ---------------------------------------------------------------------------
# D4: shed-OFF cooldown bypasses
# ---------------------------------------------------------------------------

# One reading a minute: a cloudy morning, one missing reading, then steady import.
CLOUDY_THEN_IMPORT = [
    1230.0, 1360.0, 1580.0, 1320.0, 780.0, 510.0, 1230.0, 1310.0, 1490.0, 940.0, 840.0,
    880.0, 1410.0, 1350.0, 1740.0, 1920.0, 1540.0, 1510.0, 1520.0, -150.0, 400.0, 640.0,
    None, -250.0, 430.0, 1000.0, 740.0, -2570.0, -3560.0, -3570.0, -4320.0, -4160.0,
    -4400.0, -3880.0, -1850.0, -3000.0, -3520.0, -2980.0,
]
_FIRST_DEEP_IMPORT = CLOUDY_THEN_IMPORT.index(-2570.0)


def _shed_cycle(upto: int, soc: float | None, app=None, pre: float = 1300.0):
    """Run the cycle whose current sample is CLOUDY_THEN_IMPORT[upto]; 60-entry history."""
    window = [v for v in CLOUDY_THEN_IMPORT[: upto + 1]]
    history = _history([pre] * (60 - len(window)) + window, soc=soc)[-60:]
    opt = _optimizer_for_tests(min_good_samples=3, off_threshold=-50)
    app = app or _pool()
    state = _make_state(id=app.id, is_on=True, current_power=1100.0)
    return _run(opt, history[-1], history, [app], [state], controller_interval=60)[app.id]


class TestSustainedImportBypass:
    def test_global_hour_average_stays_positive(self):
        """Why the global average is not enough: the 60-sample mean is still > -200 W at the end."""
        hist = [1300.0] * (60 - len(CLOUDY_THEN_IMPORT)) + CLOUDY_THEN_IMPORT
        good = [v for v in hist if v is not None]
        assert sum(good) / len(good) > -200.0

    def test_first_import_sample_is_transient(self):
        d = _shed_cycle(_FIRST_DEEP_IMPORT, soc=96.0)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is False

    def test_sustained_import_over_own_window_bypasses(self):
        """The fifth import reading in a row (5 min at 60 s): immediate OFF."""
        d = _shed_cycle(_FIRST_DEEP_IMPORT + 4, soc=96.0)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is True

    @pytest.mark.parametrize("offset", range(1, 3))
    def test_shorter_import_keeps_hold(self, offset):
        d = _shed_cycle(_FIRST_DEEP_IMPORT + offset, soc=96.0)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is False

    @pytest.mark.parametrize("offset", range(3, 11))
    def test_every_later_import_cycle_bypasses(self, offset):
        d = _shed_cycle(_FIRST_DEEP_IMPORT + offset, soc=96.0)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is True

    def test_appliance_without_window_uses_short_default_window(self):
        app = _pool(averaging_window=None, min_battery_soc_start=None)
        d = _shed_cycle(_FIRST_DEEP_IMPORT + 4, soc=96.0, app=app)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is True


class TestBelowStartSocBypass:
    def test_running_below_own_start_soc_shed_bypasses(self):
        """Instant -250 W, SoC 43 < 95 -> shed-OFF is not held."""
        d = _shed_cycle(CLOUDY_THEN_IMPORT.index(-250.0), soc=43.0)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is True

    def test_at_or_above_start_soc_keeps_hold(self):
        d = _shed_cycle(CLOUDY_THEN_IMPORT.index(-250.0), soc=95.0)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is False

    def test_soc_unknown_keeps_hold(self):
        d = _shed_cycle(CLOUDY_THEN_IMPORT.index(-250.0), soc=None)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is False

    def test_appliance_without_start_gate_unchanged(self):
        app = _make_appliance(id="ev", name="EV", priority=500, nominal_power=1000.0)
        d = _shed_cycle(CLOUDY_THEN_IMPORT.index(-250.0), soc=10.0, app=app)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is False

    def test_no_deficit_no_shed(self):
        """The bypass only acts on a real deficit: positive excess keeps the pump on."""
        d = _shed_cycle(CLOUDY_THEN_IMPORT.index(430.0), soc=43.0)
        assert d.action == Action.ON

    def test_no_flapping_after_below_soc_shed(self):
        """After the OFF, good excess does not restart it: the start gate holds (SoC 94 < 95)."""
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(2500.0, soc=94.0)
        d = _run(opt, current, _history([2500.0] * 10, soc=94.0) + [current],
                 [_pool()], [_make_state(id="pool")])
        assert d["pool"].action == Action.IDLE
        assert d["pool"].reason == "Waiting for battery SoC 94% >= 95%"


# ---------------------------------------------------------------------------
# Coordinator: the bypass flag reaches turn_off inside the interval; SoC configured flag
# ---------------------------------------------------------------------------

_POOL_SUB = {
    "appliance_name": "Pool Pump",
    "appliance_entity": "switch.pool_pump",
    "appliance_priority": 500,
    "nominal_power": 1000.0,
    "phases": 1,
    "dynamic_current": False,
    "switch_interval": 900,
    "restart_interval": 900,
    "averaging_window": 120.0,
    "min_battery_soc_start": 95.0,
    "on_only": False,
    "allow_grid_supplement": False,
    "is_big_consumer": False,
}


def _pool_coordinator(states, data_extra=None):
    sub = MagicMock()
    sub.data = dict(_POOL_SUB)
    entry = _make_config_entry(subentries={"pool": sub})
    if data_extra:
        entry.data = {**entry.data, **data_extra}
    coord = _make_coordinator(states=states, entry=entry)
    coord._startup_time = datetime.now() - timedelta(hours=1)
    return coord


class TestCoordinatorCooldownBypass:
    def test_bypass_decision_reaches_turn_off_inside_switch_interval(self):
        coord = _pool_coordinator({"switch.pool_pump": MockState("on")})
        coord._get_appliance_configs()
        coord._last_state_change["pool"] = datetime.now() - timedelta(seconds=360)
        for bypass, expected in ((False, 0), (True, 1)):
            coord.hass.services.calls.clear()
            result = OptimizerResult(
                decisions=[ControlDecision("pool", Action.OFF, None, "Shed", False, bypasses_cooldown=bypass)],
                battery_discharge_action=BatteryDischargeAction(should_limit=False),
            )
            asyncio.get_event_loop().run_until_complete(coord._apply_decisions(result))
            offs = [c for c in coord.hass.services.calls if c[1] == "turn_off"]
            assert len(offs) == expected

    @pytest.mark.asyncio
    async def test_full_cycle_sustained_import_turns_off_inside_interval(self):
        """Pump on for 6 min, fifth import reading: the cycle itself issues turn_off."""
        states = {
            "switch.pool_pump": MockState("on"),
            "sensor.pv_power": MockState("1000"),
            "sensor.grid_export": MockState("0"),
            "sensor.load_power": MockState("4560"),
            "sensor.battery_soc": MockState("96"),
        }
        coord = _pool_coordinator(states, {"battery_soc": "sensor.battery_soc"})
        coord.update_interval = timedelta(seconds=60)
        coord.optimizer = _optimizer_for_tests(min_good_samples=3, off_threshold=-50)
        coord._last_state_change["pool"] = datetime.now() - timedelta(seconds=360)
        hist = [1300.0] * 40 + [-250.0, 430.0, 1000.0, 740.0, -2570.0, -3560.0, -3570.0, -4320.0]
        coord.power_history = _history(hist, soc=96.0)
        await coord._async_update_data()
        offs = [c for c in coord.hass.services.calls if c[1] == "turn_off"]
        assert offs and offs[0][2]["entity_id"] == "switch.pool_pump"

    @pytest.mark.asyncio
    async def test_full_cycle_soc_sensor_unavailable_does_not_start(self):
        states = {
            "switch.pool_pump": MockState("off"),
            "sensor.pv_power": MockState("4000"),
            "sensor.grid_export": MockState("2500"),
            "sensor.load_power": MockState("1500"),
            "sensor.battery_soc": MockState("unavailable"),
        }
        coord = _pool_coordinator(states, {"battery_soc": "sensor.battery_soc"})
        coord.optimizer = _optimizer_for_tests(min_good_samples=3)
        coord.power_history = _history([2500.0] * 10, soc=42.0)
        await coord._async_update_data()
        assert not [c for c in coord.hass.services.calls if c[1] == "turn_on"]
        pool = next(d for d in coord.control_decisions if d.appliance_id == "pool")
        assert pool.reason == "Waiting for battery SoC (sensor unavailable)"

    @pytest.mark.asyncio
    async def test_full_cycle_no_soc_sensor_configured_still_starts(self):
        states = {
            "switch.pool_pump": MockState("off"),
            "sensor.pv_power": MockState("4000"),
            "sensor.grid_export": MockState("2500"),
            "sensor.load_power": MockState("1500"),
        }
        coord = _pool_coordinator(states)
        coord.optimizer = _optimizer_for_tests(min_good_samples=3)
        coord.power_history = _history([2500.0] * 10)
        await coord._async_update_data()
        ons = [c for c in coord.hass.services.calls if c[1] == "turn_on"]
        assert ons and ons[0][2]["entity_id"] == "switch.pool_pump"


class TestPreemptBookkeeping:
    """Review findings on the PREEMPT rewrite."""

    def test_deferred_start_refunds_what_allocate_reserved(self):
        """EV started by ALLOCATE at 6 A x 3 = 4140 W, nominal 11000 W. Deferring it frees
        4140 W, not 11000 W: 4500 W of excess cannot start a 5200 W pool."""
        pool = _make_appliance(id="pool", name="Pool", priority=500, nominal_power=5000.0)
        ev = _make_appliance(id="ev", name="EV", priority=800, nominal_power=11000.0, phases=3,
                             dynamic_current=True, min_current=6.0, max_current=16.0,
                             current_entity="number.ev", on_threshold=0)
        current = _ps(4500.0)
        d = _run(_optimizer_for_tests(), current, [current], [pool, ev],
                 [_make_state(id="pool"), _make_state(id="ev")])
        assert d["pool"].action == Action.IDLE
        assert d["ev"].action == Action.SET_CURRENT

    @pytest.mark.parametrize("helper_only", [True, False])
    def test_dependency_never_left_on_for_a_deferred_dependent(self, helper_only):
        pump = _make_appliance(id="pump", name="Pump", priority=600, nominal_power=300.0,
                               helper_only=helper_only)
        heat = _make_appliance(id="heat", name="Heat", priority=800, nominal_power=1400.0,
                               requires_appliance="pump")
        fan = _make_appliance(id="fan", name="Fan", priority=900, nominal_power=600.0)
        pool = _make_appliance(id="pool", name="Pool", priority=500, nominal_power=1850.0)
        current = _ps(2000.0)
        d = _run(_optimizer_for_tests(), current, [current], [pump, heat, fan, pool],
                 [_make_state(id="pump"), _make_state(id="heat"),
                  _make_state(id="fan", is_on=True, current_power=600.0), _make_state(id="pool")])
        started_for_heat = d["pump"].action in (Action.ON, Action.SET_CURRENT) and (
            d["pump"].reason.startswith(("Started as dependency", "Helper-only"))
        )
        if started_for_heat:
            assert d["heat"].action in (Action.ON, Action.SET_CURRENT)
        assert "Deferred" not in d["heat"].reason

    def test_dynamic_candidate_needs_the_instant_reading_too(self):
        """ALLOCATE starts a stopped dynamic load only if instant AND average clear the
        minimum; PREEMPT must not give up a running heater for a start SHED then cancels."""
        ev = _make_appliance(id="ev", name="EV", priority=500, nominal_power=11000.0, phases=3,
                             dynamic_current=True, min_current=6.0, max_current=16.0,
                             current_entity="number.ev")
        heater = _make_appliance(id="heater", name="Heater", priority=700, nominal_power=1500.0)
        current = _ps(200.0)
        d = _run(_optimizer_for_tests(), current, _history([3000.0] * 9) + [current], [ev, heater],
                 [_make_state(id="ev"), _make_state(id="heater", is_on=True, current_power=1500.0)])
        assert d["heater"].action == Action.ON
        assert d["ev"].action == Action.IDLE

    def test_dynamic_candidate_preempts_when_instant_also_clears(self):
        """Control: instant and average both short alone, both clear with the heater freed."""
        ev = _make_appliance(id="ev", name="EV", priority=500, nominal_power=11000.0, phases=3,
                             dynamic_current=True, min_current=6.0, max_current=16.0,
                             current_entity="number.ev")
        heater = _make_appliance(id="heater", name="Heater", priority=700, nominal_power=1500.0)
        current = _ps(3000.0)
        d = _run(_optimizer_for_tests(), current, _history([3000.0] * 9) + [current], [ev, heater],
                 [_make_state(id="ev"), _make_state(id="heater", is_on=True, current_power=1500.0)])
        assert d["heater"].action == Action.OFF
        assert d["ev"].action == Action.SET_CURRENT
