"""per-appliance averaging windows follow the real controller interval.

The optimizer converted ``averaging_window`` (seconds) to history entries with a
hard-coded 30 s, while live runs ``controller_interval`` 60 s: the pool pump's 120 s
window really covered 4 min and the Tesla's 300 s covered 10 min.

W1 the window length in cycles comes from the coordinator's update_interval, passed
   to every optimize() call (no second copy of the interval).
W2 a window that holds fewer cycles than min_good_samples (120 s at 60 s = 2) is not
   discarded: it needs every one of its cycles to be good.
W3 a configured window without enough good readings does not start an off appliance on
   the global (60-cycle) average; a running appliance keeps today's behaviour.
W4 SHED's short sustained-import window (SHED_COOLDOWN_BYPASS_WINDOW_S) converts the same way.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from custom_components.pv_excess_control.const import (
    DEFAULT_CONTROLLER_INTERVAL,
    SHED_COOLDOWN_BYPASS_WINDOW_S,
)
from custom_components.pv_excess_control.models import Action
from tests.test_start_gates import LIVE_EXCESS, _IDX_0957, _heater, _history, _pool, _ps, _run
from tests.test_optimizer import _make_appliance, _make_state, _optimizer_for_tests

_WINDOW_REASON = "Waiting for excess readings over its averaging window"


def _ramp(n: int = 30) -> list[float]:
    """100, 200, ... n*100 W: the mean of the last k entries is unique for every k."""
    return [100.0 * i for i in range(1, n + 1)]


def _mean_last(values: list[float], k: int) -> float:
    return sum(values[-k:]) / k


def _tesla(**kw):
    app = _make_appliance(
        id="tesla", name="Tesla", priority=1, nominal_power=7800.0, dynamic_current=True,
        min_current=6.0, max_current=32.0, current_entity="number.tesla_amps", **kw,
    )
    return replace(app, averaging_window=300)


# ---------------------------------------------------------------------------
# W1: entries = window / real controller interval
# ---------------------------------------------------------------------------

class TestWindowFollowsControllerInterval:
    @pytest.mark.parametrize(
        ("window", "interval", "entries"),
        [
            (120, 60, 2),    # live pool pump
            (300, 60, 5),    # live Tesla
            (120, 30, 4),    # default interval: unchanged
            (300, 30, 10),
            (600, 60, 10),
            (90, 60, 1),     # partial cycle rounds down, as before
            (30, 60, 1),     # window shorter than a cycle: the current reading
            (120, 120, 1),
        ],
    )
    def test_entries_per_window(self, window, interval, entries):
        opt = _optimizer_for_tests(min_good_samples=1)
        values = _ramp()
        history = _history(values)
        _run(opt, history[-1], history, [_pool(averaging_window=window, min_battery_soc_start=None)],
             [_make_state(id="pool")], controller_interval=interval)
        assert opt._appliance_avg_excess["pool"] == pytest.approx(_mean_last(values, entries))

    def test_live_pool_window_at_60s_is_two_cycles(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        values = _ramp()
        history = _history(values)
        _run(opt, history[-1], history, [_pool(min_battery_soc_start=None)], [_make_state(id="pool")],
             controller_interval=60)
        assert opt._appliance_avg_excess["pool"] == pytest.approx(_mean_last(values, 2))

    def test_live_tesla_window_at_60s_is_five_cycles(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        values = _ramp()
        history = _history(values)
        _run(opt, history[-1], history, [_tesla()], [_make_state(id="tesla")], controller_interval=60)
        assert opt._appliance_avg_excess["tesla"] == pytest.approx(_mean_last(values, 5))

    def test_float_interval_from_timedelta(self):
        """The coordinator passes update_interval.total_seconds(), a float."""
        opt = _optimizer_for_tests(min_good_samples=3)
        values = _ramp()
        history = _history(values)
        _run(opt, history[-1], history, [_pool(min_battery_soc_start=None)], [_make_state(id="pool")],
             controller_interval=60.0)
        assert opt._appliance_avg_excess["pool"] == pytest.approx(_mean_last(values, 2))

    def test_default_is_the_coordinator_default(self):
        """A caller that passes no interval gets the coordinator's default (30 s), not a third value."""
        assert DEFAULT_CONTROLLER_INTERVAL == 30
        opt = _optimizer_for_tests(min_good_samples=3)
        values = _ramp()
        history = _history(values)
        _run(opt, history[-1], history, [_pool(min_battery_soc_start=None)], [_make_state(id="pool")])
        assert opt._appliance_avg_excess["pool"] == pytest.approx(_mean_last(values, 4))

    @pytest.mark.parametrize("bad", [0, -60, None])
    def test_invalid_interval_falls_back_to_default(self, bad):
        opt = _optimizer_for_tests(min_good_samples=3)
        values = _ramp()
        history = _history(values)
        _run(opt, history[-1], history, [_pool(min_battery_soc_start=None)], [_make_state(id="pool")],
             controller_interval=bad)
        assert opt._appliance_avg_excess["pool"] == pytest.approx(_mean_last(values, 4))

    def test_short_history_uses_what_is_there(self):
        opt = _optimizer_for_tests(min_good_samples=1)
        history = _history([500.0])
        _run(opt, history[-1], history, [_tesla()], [_make_state(id="tesla")], controller_interval=60)
        assert opt._appliance_avg_excess["tesla"] == pytest.approx(500.0)


# ---------------------------------------------------------------------------
# W2: a 2-cycle window survives min_good_samples=3
# ---------------------------------------------------------------------------

class TestShortWindowSampleFloor:
    def test_two_good_samples_fill_a_two_cycle_window(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        history = _history([1500.0] * 20 + [100.0, 300.0])
        _run(opt, history[-1], history, [_pool(min_battery_soc_start=None)], [_make_state(id="pool")],
             controller_interval=60)
        assert opt._appliance_avg_excess["pool"] == pytest.approx(200.0)

    def test_one_missing_reading_empties_a_two_cycle_window(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        history = _history([1500.0] * 20 + [None, 300.0])
        _run(opt, history[-1], history, [_pool(min_battery_soc_start=None)], [_make_state(id="pool")],
             controller_interval=60)
        assert "pool" not in opt._appliance_avg_excess

    def test_long_window_keeps_min_good_samples(self):
        """Tesla 300 s at 60 s = 5 cycles: 3 good of 5 still averages, 2 good does not."""
        opt = _optimizer_for_tests(min_good_samples=3)
        history = _history([1500.0] * 20 + [None, 600.0, None, 900.0, 1200.0])
        _run(opt, history[-1], history, [_tesla()], [_make_state(id="tesla")], controller_interval=60)
        assert opt._appliance_avg_excess["tesla"] == pytest.approx(900.0)
        opt = _optimizer_for_tests(min_good_samples=3)
        history = _history([1500.0] * 20 + [None, 600.0, None, None, 1200.0])
        _run(opt, history[-1], history, [_tesla()], [_make_state(id="tesla")], controller_interval=60)
        assert "tesla" not in opt._appliance_avg_excess

    def test_pool_judged_on_its_own_two_cycles_not_the_hour(self):
        """hour mean ~1500 W, own 2 cycles 400/640 -> no start."""
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(640.0)
        history = _history([1500.0] * 57 + [-150.0, 400.0]) + [current]
        d = _run(opt, current, history, [_pool(min_battery_soc_start=None)], [_make_state(id="pool")],
                 controller_interval=60)
        assert opt._appliance_avg_excess["pool"] == pytest.approx(520.0)
        assert d["pool"].action == Action.IDLE
        assert d["pool"].reason.startswith("Insufficient excess")


# ---------------------------------------------------------------------------
# W3: no start on the global average when the own window has too few readings
# ---------------------------------------------------------------------------

class TestWindowWithoutReadingsDoesNotStart:
    def _cycle(self, is_on=False, apps=None, states=None):
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(1500.0)
        # The cycle before had no reading; the hour mean is well above the pump's 1200 W.
        history = _history([1500.0] * 20 + [None]) + [current]
        apps = apps or [_pool(min_battery_soc_start=None)]
        states = states or [_make_state(id="pool", is_on=is_on, current_power=1000.0 if is_on else 0.0)]
        return opt, _run(opt, current, history, apps, states, controller_interval=60)

    def test_off_appliance_waits(self):
        opt, d = self._cycle()
        assert "pool" not in opt._appliance_avg_excess
        assert d["pool"].action == Action.IDLE
        assert d["pool"].reason == _WINDOW_REASON

    def test_running_appliance_unchanged(self):
        _, d = self._cycle(is_on=True)
        assert d["pool"].action == Action.ON

    def test_preempt_does_not_start_it(self):
        apps = [_pool(min_battery_soc_start=None), _heater()]
        states = [_make_state(id="pool"), _make_state(id="heater", is_on=True, current_power=600.0)]
        _, d = self._cycle(apps=apps, states=states)
        assert d["pool"].action == Action.IDLE
        assert d["heater"].action == Action.ON
        assert "Preempted" not in d["heater"].reason

    def test_preempt_skips_it_when_global_average_is_short(self):
        """Global 1100 W < 1200 W -> IDLE 'Insufficient excess', a PREEMPT candidate. Shedding the
        600 W heater would cover it on the global average, but its own window has no full reading."""
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(1100.0)
        history = _history([1100.0] * 20 + [None]) + [current]
        apps = [_pool(min_battery_soc_start=None), _heater()]
        states = [_make_state(id="pool"), _make_state(id="heater", is_on=True, current_power=600.0)]
        d = _run(opt, current, history, apps, states, controller_interval=60)
        assert d["pool"].action == Action.IDLE
        assert d["heater"].action == Action.ON
        assert "Preempted" not in d["heater"].reason

    def test_preempt_still_works_with_a_full_window(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(1100.0)
        history = _history([1100.0] * 21) + [current]
        apps = [_pool(min_battery_soc_start=None), _heater()]
        states = [_make_state(id="pool"), _make_state(id="heater", is_on=True, current_power=600.0)]
        d = _run(opt, current, history, apps, states, controller_interval=60)
        assert "Preempted" in d["heater"].reason
        assert d["pool"].action == Action.ON

    def test_override_still_acts(self):
        _, d = self._cycle(apps=[_pool(min_battery_soc_start=None, override_active=True)])
        assert d["pool"].action == Action.ON

    def test_appliance_without_window_unchanged(self):
        """No own window: the global average decides, as before."""
        _, d = self._cycle(apps=[_pool(min_battery_soc_start=None, averaging_window=None)])
        assert d["pool"].action == Action.ON

    def test_starts_once_window_is_full_again(self):
        opt = _optimizer_for_tests(min_good_samples=3)
        current = _ps(1500.0)
        history = _history([1500.0] * 20 + [None, 1500.0]) + [current]
        d = _run(opt, current, history, [_pool(min_battery_soc_start=None)], [_make_state(id="pool")],
                 controller_interval=60)
        assert d["pool"].action == Action.ON

    def test_dependency_not_started_for_waiting_dependent(self):
        pump = _make_appliance(id="pump", name="Pump", priority=600, nominal_power=300.0)
        heat = replace(
            _make_appliance(id="heat", name="Heat", priority=400, nominal_power=1000.0,
                            requires_appliance="pump"),
            averaging_window=120,
        )
        _, d = self._cycle(apps=[pump, heat], states=[_make_state(id="pump"), _make_state(id="heat")])
        assert d["heat"].action == Action.IDLE
        assert d["heat"].reason == _WINDOW_REASON
        assert "Started as dependency" not in d["pump"].reason


# ---------------------------------------------------------------------------
# W4: SHED's sustained-import windows at 60 s
# ---------------------------------------------------------------------------

def _shed_cycle_60(upto: int, app=None):
    """As test_start_gates._shed_cycle, but with the live 60 s interval."""
    window = list(LIVE_EXCESS[: upto + 1])
    history = _history([1300.0] * (60 - len(window)) + window, soc=96.0)[-60:]
    opt = _optimizer_for_tests(min_good_samples=3, off_threshold=-50)
    app = app or _pool()
    state = _make_state(id=app.id, is_on=True, current_power=1100.0)
    return opt, _run(opt, history[-1], history, [app], [state], controller_interval=60)[app.id]


class TestShedWindowsAt60s:
    def test_short_default_window_is_two_cycles(self):
        assert SHED_COOLDOWN_BYPASS_WINDOW_S == 120
        opt, _ = _shed_cycle_60(_IDX_0957 + 1, app=_pool(averaging_window=None, min_battery_soc_start=None))
        assert opt._short_window_avg_excess == pytest.approx((-2570.0 - 3560.0) / 2)

    def test_pool_own_window_bypasses_at_first_deep_import_cycle(self):
        """09:57:26 at 60 s: own window = 740, -2570 -> mean -915 W < -200 W -> immediate OFF.
        With the hard-coded 30 s (4 cycles: 430, 1000, 740, -2570 -> -100 W) it was held."""
        opt, d = _shed_cycle_60(_IDX_0957)
        assert opt._appliance_avg_excess["pool"] == pytest.approx(-915.0)
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is True

    def test_short_default_window_bypasses_at_60s(self):
        """Without an own window: 2 good cycles at 60 s are enough (min_good_samples=3 no longer voids it)."""
        _, d = _shed_cycle_60(_IDX_0957 + 1, app=_pool(averaging_window=None, min_battery_soc_start=None))
        assert d.action == Action.OFF
        assert d.bypasses_cooldown is True

    def test_dip_then_recovery_is_not_sustained(self):
        """09:53:26 (-250 after the missing 09:52 reading): own window is not full -> no bypass on it."""
        idx = LIVE_EXCESS.index(-250.0)
        opt, d = _shed_cycle_60(idx, app=_pool(min_battery_soc_start=None))
        assert "pool" not in opt._appliance_avg_excess
        assert d.bypasses_cooldown is False
