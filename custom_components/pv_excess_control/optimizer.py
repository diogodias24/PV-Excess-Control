"""Optimizer for PV Excess Control. Pure logic engine - no Home Assistant dependencies.

Runs 5 phases per cycle:
  Phase 1:   ASSESS  - Calculate averaged excess, apply hysteresis, check constraints
  Phase 2:   ALLOCATE - Assign excess power to appliances by priority
  Phase 2.5: PREEMPT - Shed lower-priority ON appliances to start higher-priority IDLE ones
  Phase 3:   SHED - Reduce/turn off lowest-priority appliances when excess is negative
  Phase 4:   BATTERY DISCHARGE PROTECTION - Limit battery discharge for big consumers
"""
from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, time
from zoneinfo import ZoneInfo

from custom_components.pv_excess_control.const import (
    BATTERY_ASSIST_SOC_HYSTERESIS,
    DEFAULT_CONTROLLER_INTERVAL,
    DEFAULT_DYNAMIC_ON_THRESHOLD,
    DEFAULT_GRID_VOLTAGE,
    DEFAULT_NOT_DRAWING_THRESHOLD_W,
    DEFAULT_OFF_THRESHOLD,
    DEFAULT_ON_THRESHOLD,
    MAX_BATTERY_ASSIST_SHARE,
    MAX_HISTORY_SIZE,
    NOT_DRAWING_GRACE_SECONDS,
    MAX_DROPOUT_S,
    SHED_COOLDOWN_BYPASS_IMPORT_W,
    SHED_COOLDOWN_BYPASS_SHARE,
    SHED_COOLDOWN_BYPASS_SOC_MARGIN,
    SHED_COOLDOWN_BYPASS_WINDOW_S,
)
from custom_components.pv_excess_control.models import (
    Action,
    ApplianceConfig,
    ApplianceState,
    BatteryDischargeAction,
    ControlDecision,
    OptimizerResult,
    Plan,
    PowerState,
    TariffInfo,
)
from custom_components.pv_excess_control.status_formatter import (
    format_battery_assist_active,
    format_battery_assist_paused,
    format_battery_assist_waiting,
    format_duration,
)

_LOGGER = logging.getLogger(__name__)


def _step_floor(value: float, step: float) -> float:
    """Round down to nearest multiple of step."""
    return math.floor(value / step) * step


@dataclass
class _Anchor:
    """What was known when the excess sensor last worked, to go on without it.

    ``available`` holds excess plus managed draw of the last readings: the power
    there is for the appliances. Unlike the excess it does not change when an
    appliance is switched, so it can be used again every cycle. ``draws`` is each
    appliance's (is_on, watts, amps) at the last reading.
    """

    timestamp: datetime
    available: list[float]
    draws: dict[str, tuple[bool, float, float | None]]


class Optimizer:
    """Pure-logic optimization engine.

    Takes power state, appliance configs/states, plan, and tariff data as input.
    Returns control decisions and battery actions as output.
    No side effects, no HA dependencies.
    """

    def __init__(
        self,
        grid_voltage: int = DEFAULT_GRID_VOLTAGE,
        timezone_str: str | None = None,
        enable_preemption: bool = True,
        off_threshold: int = DEFAULT_OFF_THRESHOLD,
        min_good_samples: int = 3,
        now_provider=None,
    ) -> None:
        self.grid_voltage = grid_voltage
        self._tz = ZoneInfo(timezone_str) if timezone_str else None
        self.enable_preemption = enable_preemption
        self._off_threshold = off_threshold
        self._min_good_samples = min_good_samples
        # Injectable wall clock (defaults to datetime.now). Every time-based
        # decision (deadline windows, plan windows, EV grace period) reads the
        # time through this provider, so tests can pin it and the logic is
        # fully deterministic. A provider must accept an optional `tz` arg,
        # matching datetime.now's signature.
        self._now: Callable[..., datetime] = (
            now_provider if now_provider is not None else datetime.now
        )
        # Initialised here for safety; optimize() overwrites both on every cycle.
        self._plan_influence: str = "none"
        self._grid_supplement_count: int = 0
        # Battery Assist floor hysteresis. Appliance IDs whose assist dropped
        # below the SoC floor; they re-engage only at floor + hysteresis. Lives
        # on the Optimizer instance, which the coordinator keeps across cycles.
        self._assist_blocked: set[str] = set()
        self._battery_soc: float | None = None
        # Whether a battery SoC sensor is configured at all. With one configured,
        # a None SoC means "sensor unavailable" and the start gate fails closed.
        self._battery_soc_configured: bool = False
        self._avg_excess: float | None = None
        self._appliance_avg_excess: dict[str, float] = {}
        # Appliances with their own averaging_window that has too few good
        # readings this cycle: they must not start on the global average.
        self._window_short: set[str] = set()
        # Most readings of the last SHED_COOLDOWN_BYPASS_WINDOW_S show import.
        self._sustained_import: bool = False
        # No usable excess this cycle: the sensor is unavailable, or only just back.
        self._no_reading: bool = False
        # Lives across cycles, see _continue_without_reading.
        self._anchor: _Anchor | None = None
        # When the current dropout began, and whether it has lasted too long.
        self._no_reading_since: datetime | None = None
        self._dropout_expired: bool = False
        # Running appliances the tariff lets draw from the grid, lowest priority
        # first, with the watts that may come from it; see _grid_shares.
        self._grid_draws: dict[str, float] = {}
        self._own_grid_share: tuple[float, float] = (0.0, 0.0)
        self._force_charge: bool = False
        # On/off appliances running on cheap grid power; lives across cycles.
        self._on_grid: set[str] = set()
        # A dynamic start sized on the instant view happened this cycle: what is
        # left of a higher average is not there, so later starts see both views.
        self._cap_starts_at_instant: bool = False
        self._min_battery_soc: float | None = None
        self._blocked_starts: Mapping[str, str] = {}
        # Power each appliance's ALLOCATE decision reserved this cycle; PREEMPT
        # refunds exactly this when it defers a start that is not running yet.
        self._allocated_power: dict[str, float] = {}

    def optimize(
        self,
        power_state: PowerState,
        appliances: list[ApplianceConfig],
        appliance_states: list[ApplianceState],
        plan: Plan,
        power_history: list[PowerState],
        tariff: TariffInfo,
        plan_influence: str = "none",
        min_battery_soc: float | None = None,
        min_battery_soc_hysteresis: float = 0.0,
        battery_protection_active: bool = False,
        force_charge: bool = False,
        auto_grid_charge_engaged: bool = False,
        battery_soc_configured: bool = False,
        controller_interval: float | None = DEFAULT_CONTROLLER_INTERVAL,
        blocked_starts: Mapping[str, str] | None = None,
    ) -> OptimizerResult:
        """Run the optimization cycle and return decisions.

        Phase 1:   ASSESS - compute averaged excess, apply hysteresis
        Phase 2:   ALLOCATE - assign excess to appliances by priority
        Phase 2.5: PREEMPT - shed lower-priority ON appliances for higher-priority IDLE ones
        Phase 3:   SHED - reduce/turn off lowest priority when over-budget
        Phase 4:   BATTERY DISCHARGE PROTECTION - limit discharge for big consumers

        ``battery_soc_configured`` tells the SoC start gate whether a None
        ``battery_soc`` is an unavailable sensor (fail closed) or no battery
        sensor at all (gate is a no-op).

        ``controller_interval`` is the seconds between two ``power_history``
        entries (the coordinator's update_interval); it converts the
        averaging windows, configured in seconds, to history entries.

        ``blocked_starts`` (appliance id -> reason) may not be started this
        cycle. The coordinator runs a cycle again with it when a start does
        not fit under the grid import cap, so that dependencies, preemption
        and the battery limit follow from what really happens.
        """
        self._plan_influence = plan_influence
        self._blocked_starts = blocked_starts or {}
        self._grid_supplement_count = 0
        self._battery_soc = power_state.battery_soc
        self._battery_soc_configured = battery_soc_configured
        self._min_battery_soc = min_battery_soc

        # Build lookup of appliance states by ID
        state_by_id: dict[str, ApplianceState] = {
            s.appliance_id: s for s in appliance_states
        }

        # Dependency resolution lookups
        self._config_by_id: dict[str, ApplianceConfig] = {a.id: a for a in appliances}
        self._state_by_id = state_by_id
        self._pending_dep_decisions: dict[str, ControlDecision] = {}

        # Reverse dependency map: dependency_id -> [dependent_ids]
        self._reverse_deps: dict[str, list[str]] = {}
        for a in appliances:
            if a.requires_appliance and a.requires_appliance in self._config_by_id:
                self._reverse_deps.setdefault(a.requires_appliance, []).append(a.id)

        # Phase 1: ASSESS
        avg_excess = self._calculate_average_excess(power_history[-MAX_HISTORY_SIZE:])
        self._avg_excess = avg_excess
        self._no_reading = power_state.excess_power is None or avg_excess is None
        self._appliance_avg_excess = {}
        self._window_short = set()
        self._sustained_import = False
        self._cap_starts_at_instant = False
        self._allocated_power = {}
        self._force_charge = force_charge
        if not self._no_reading:
            self._no_reading_since = None
        elif self._no_reading_since is None:
            self._no_reading_since = power_state.timestamp
        self._dropout_expired = (
            self._no_reading_since is not None
            and power_state.timestamp.timestamp() - self._no_reading_since.timestamp() > MAX_DROPOUT_S
        )

        _LOGGER.debug(
            "Optimizer start: %d appliances, avg_excess=%s, current_excess=%s",
            len(appliances),
            f"{avg_excess:.0f}W" if avg_excess is not None else "unavailable",
            f"{power_state.excess_power:.0f}W" if power_state.excess_power is not None else "unavailable",
        )

        # Sort appliances by (helper_only, priority, id):
        #   - non-helpers (helper_only=False=0) first, helpers (=1) last
        #   - within each group, by priority (1=highest)
        #   - secondary sort by id ensures deterministic ordering for ties
        # Hoisted above the None-routing so both the normal path and the
        # safety-only path use the same deterministic order. Helpers must
        # evaluate AFTER their dependents so the helper-only short-circuit
        # in _apply_safety_rules can find dependent decisions in the
        # in-progress decisions list.
        sorted_appliances = sorted(appliances, key=lambda a: (a.helper_only, a.priority, a.id))

        excess_now = power_state.excess_power
        if self._no_reading:
            live_states = dict(state_by_id)
            excess_now = self._continue_without_reading(power_history, appliances, state_by_id)
            if self._dropout_expired:
                # The old readings say nothing about now: count on no sun at all
                # and go by what the appliances draw now, not at the last reading.
                for a in appliances:
                    state = live_states.get(a.id)
                    if state is not None and state.is_on and state.power_unavailable and not a.dynamic_current:
                        live_states[a.id] = replace(state, current_power=a.nominal_power)
                state_by_id.update(live_states)
                excess_now = -sum(
                    self._draw(a, state_by_id[a.id])[1] for a in appliances if a.id in state_by_id
                )
        elif not force_charge:  # force charge fakes the excess
            if self._anchor is not None and any(
                ps.excess_power is not None and ps.timestamp > self._anchor.timestamp
                for ps in power_history[:-1]
            ):
                self._anchor = None  # readings went by unused: the old ones must not outvote this one
            self._set_anchor(power_state, appliances, state_by_id)

        # No trustworthy excess and nothing to go on with: take the safety-only
        # path, which runs safety checks and Phase 4 and skips Phases 2/2.5/3.
        if excess_now is None:
            return self._optimize_safety_only(
                state_by_id=state_by_id,
                sorted_appliances=sorted_appliances,
                power_state=power_state,
                min_battery_soc=min_battery_soc,
                min_battery_soc_hysteresis=min_battery_soc_hysteresis,
                battery_protection_active=battery_protection_active,
                force_charge=force_charge,
                auto_grid_charge_engaged=auto_grid_charge_engaged,
            )
        if avg_excess is None or self._dropout_expired:  # the anchor outlives the average
            avg_excess = excess_now

        # What a running appliance imports on a cheap tariff is wanted. Without
        # this it would look like a deficit next cycle and be shed again.
        self._grid_draws = self._grid_supported_draws(sorted_appliances, state_by_id, tariff, excess_now)
        raw_avg, raw_now = avg_excess, excess_now
        avg_excess += sum(self._grid_shares(raw_avg).values())
        excess_now += sum(self._grid_shares(raw_now).values())
        self._avg_excess = avg_excess

        # Pre-compute per-appliance averaged excess for those with custom windows.
        # If the window has too few good samples (see _window_average_excess)
        # no per-appliance entry is recorded: a running appliance uses the main
        # avg_budget fallback, an off one is not started this cycle (below).
        if controller_interval is None or controller_interval <= 0:
            controller_interval = DEFAULT_CONTROLLER_INTERVAL
        raw_window: dict[str, float] = {}  # without the grid shares
        for app in appliances:
            if app.averaging_window is not None and app.averaging_window > 0:
                per_app_avg = self._window_average_excess(
                    power_history, app.averaging_window, controller_interval,
                )
                if per_app_avg is not None:
                    raw_window[app.id] = per_app_avg
                    self._appliance_avg_excess[app.id] = per_app_avg + sum(
                        self._grid_shares(per_app_avg).values()
                    )
                else:
                    self._window_short.add(app.id)
        # Count readings, not only their average: one large reading (a kettle)
        # would pass for sustained import. A missing reading says nothing either
        # way, but at least half of the window has to be there, and the newest
        # reading must show that the import is still going on.
        entries = max(2, int(SHED_COOLDOWN_BYPASS_WINDOW_S / controller_interval))
        recent = [
            None if ps.excess_power is None
            else ps.excess_power + sum(self._grid_shares(ps.excess_power).values())
            for ps in power_history[-entries:]
        ]
        known = [x for x in recent if x is not None]
        importing = sum(x < -SHED_COOLDOWN_BYPASS_IMPORT_W for x in known)
        self._sustained_import = (
            len(recent) == entries
            and recent[-1] is not None
            and recent[-1] < -SHED_COOLDOWN_BYPASS_IMPORT_W
            and len(known) >= max(2, entries / 2)
            and importing >= SHED_COOLDOWN_BYPASS_SHARE * len(known)
            and sum(known) / len(known) < -SHED_COOLDOWN_BYPASS_IMPORT_W
        )

        # Phase 2: ALLOCATE — dual budget model.
        # avg_budget tracks the averaged excess (used for turn-on gates
        # and as the bump-ceiling in already-ON dynamic-current
        # adjustments). instant_budget tracks the instantaneous excess
        # (used by Phase 3 SHED and as the reactive reading for dynamic
        # current reductions). Both are debited by the same power_delta
        # for each allocation and stay in lockstep relative to each
        # other — only their starting points differ.
        decisions: list[ControlDecision] = []
        avg_budget: float = avg_excess
        instant_budget: float = excess_now

        total_consumed = 0.0  # Track total power consumed by all appliances
        for appliance in sorted_appliances:
            state = state_by_id.get(appliance.id)
            if state is None:
                # No state found for this appliance - skip with IDLE
                decisions.append(ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.IDLE,
                    target_current=None,
                    reason="No state data available",
                    overrides_plan=False,
                ))
                continue

            # Use per-appliance averaged excess if configured, adjusted by prior consumption
            if appliance.id in self._appliance_avg_excess:
                app_avg_budget = self._appliance_avg_excess[appliance.id] - total_consumed
            else:
                app_avg_budget = avg_budget
            if self._cap_starts_at_instant and not state.is_on:
                app_avg_budget = min(app_avg_budget, instant_budget)
            own_avg_raw = raw_window.get(appliance.id, raw_avg)
            if self._no_reading and state.is_on:
                # The frozen average would be applied again every cycle
                app_avg_budget = instant_budget
                own_avg_raw = raw_now
            self._own_grid_share = (
                self._grid_shares(own_avg_raw).get(appliance.id, 0.0),
                self._grid_shares(raw_now).get(appliance.id, 0.0),
            )

            pending_before = set(self._pending_dep_decisions)
            decision, power_consumed = self._allocate_appliance(
                appliance, state, app_avg_budget, instant_budget, plan, tariff,
                decisions=decisions,
                state_by_id=state_by_id,
                battery_soc=power_state.battery_soc,
            )
            # No current excess reading (sensor glitch), or the appliance's own
            # averaging window lacks readings: the global averaged history alone
            # must not start anything this cycle. Running appliances keep today's
            # behaviour; a manual override and a helper serving a running dependent
            # are commands, not excess decisions.
            no_reading = self._no_reading
            if (
                (no_reading or appliance.id in self._window_short)
                and not state.is_on
                and decision.action in (Action.ON, Action.SET_CURRENT)
                and not appliance.override_active
                and not appliance.helper_only
            ):
                for dep_id in set(self._pending_dep_decisions) - pending_before:
                    del self._pending_dep_decisions[dep_id]
                decision = ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.IDLE,
                    target_current=None,
                    reason=(
                        "Waiting for current excess reading (sensor unavailable)"
                        if no_reading
                        else "Waiting for excess readings over its averaging window"
                    ),
                    overrides_plan=False,
                )
                power_consumed = 0.0
            decisions.append(decision)
            self._allocated_power[appliance.id] = power_consumed
            if (
                decision.action == Action.SET_CURRENT
                and not state.is_on
                and "grid supplement" not in decision.reason.lower()
            ):
                self._cap_starts_at_instant = True
            _LOGGER.debug(
                "  Allocate %s (p=%d, %sW): avg=%.0fW inst=%.0fW -> %s (%s)",
                appliance.name, appliance.priority, appliance.nominal_power,
                avg_budget, instant_budget, decision.action, decision.reason,
            )
            avg_budget -= power_consumed
            instant_budget -= power_consumed
            total_consumed += power_consumed

        # Inject dependency decisions (replace IDLE decisions for dependencies)
        for dep_id, dep_decision in self._pending_dep_decisions.items():
            for i, d in enumerate(decisions):
                if d.appliance_id == dep_id and d.action == Action.IDLE:
                    decisions[i] = dep_decision
                    break

        # Phase 2.5: PREEMPT - shed lower-priority for higher-priority.
        # PREEMPT is a turn-on decision, so feasibility checks read
        # avg_budget. It mutates instant_budget in lockstep: both are
        # threaded through and returned. It only starts things, so it is
        # skipped in a cycle without a usable excess reading.
        if self.enable_preemption and not self._no_reading:
            avg_budget, instant_budget = self._preempt(
                decisions, sorted_appliances, state_by_id,
                avg_budget, instant_budget,
            )

        # Phase 3: SHED — reads the instantaneous budget (physical reality).
        # avg_excess is passed so a shed-OFF can bypass the switch_interval cooldown
        # when we are in SUSTAINED grid import (not just a transient instant dip).
        instant_budget = self._shed(
            decisions, sorted_appliances, state_by_id, instant_budget,
            force_shed=force_charge,
            avg_excess=avg_excess,
        )

        # Phase 4: BATTERY DISCHARGE PROTECTION
        battery_action = self._battery_discharge_protection(
            decisions, sorted_appliances,
            battery_soc=power_state.battery_soc,
            min_battery_soc=min_battery_soc,
            min_battery_soc_hysteresis=min_battery_soc_hysteresis,
            battery_protection_active=battery_protection_active,
            force_charge=force_charge,
            auto_grid_charge_engaged=auto_grid_charge_engaged,
        )

        # Dependency consistency: no dependent may run while its required
        # dependency is off or turning off this cycle (no-flow protection).
        self._enforce_dependency_offs(decisions, state_by_id)

        if self._dropout_expired:
            for i, d in enumerate(decisions):
                state = state_by_id.get(d.appliance_id)
                if state is not None and state.is_on and d.reason.startswith("Shed: insufficient excess"):
                    decisions[i] = replace(
                        d, reason=f"Shed: excess sensor unavailable for over {format_duration(MAX_DROPOUT_S)}",
                    )
        if self._no_reading:
            # The numbers in these texts are not live: say so
            for i, d in enumerate(decisions):
                state = state_by_id.get(d.appliance_id)
                if (
                    state is not None and state.is_on and not d.overrides_plan
                    and d.action in (Action.ON, Action.SET_CURRENT)
                    and "excess sensor unavailable" not in d.reason
                ):
                    decisions[i] = replace(d, reason=f"{d.reason} (excess sensor unavailable)")

        return OptimizerResult(
            decisions=decisions,
            battery_discharge_action=battery_action,
        )

    def _draw(self, appliance: ApplianceConfig, state: ApplianceState) -> tuple[bool, float, float | None]:
        """(is_on, watts, amps) of an appliance: watts measured, else from its current, else nominal."""
        amps = state.current_amperage if appliance.dynamic_current else None
        if not state.is_on:
            return False, 0.0, amps
        if state.current_power > 0:
            watts = state.current_power
        elif amps is not None and amps > 0:
            watts = amps * self.grid_voltage * max(appliance.phases, 1)
        elif appliance.actual_power_entity and not appliance.dynamic_current:
            watts = 0.0  # a satisfied thermostat, not a missing value to fill in
        else:
            watts = appliance.nominal_power
        return True, watts, amps

    def _set_anchor(
        self, reading: PowerState, appliances: list[ApplianceConfig], state_by_id: dict[str, ApplianceState],
    ) -> None:
        """Remember a cycle with a reading."""
        draws = {a.id: self._draw(a, state_by_id[a.id]) for a in appliances if a.id in state_by_id}
        available = reading.excess_power + sum(watts for _, watts, _ in draws.values())
        same_set = self._anchor is not None and self._anchor.draws.keys() == draws.keys()
        earlier = self._anchor.available if same_set else []
        if same_set and self._anchor.timestamp == reading.timestamp:
            earlier = earlier[:-1]  # the same cycle run again
        earlier = earlier[-2:]
        self._anchor = _Anchor(reading.timestamp, [*earlier, available], draws)

    def _continue_without_reading(
        self,
        power_history: list[PowerState],
        appliances: list[ApplianceConfig],
        state_by_id: dict[str, ApplianceState],
    ) -> float | None:
        """Estimate the excess for a cycle without a reading, None if there is nothing to go by.

        The power available at the last readings minus what the appliances are set
        to now. Their draw is worked out from switches and current settings, and
        ``state_by_id`` is changed to match: power sensors often fail together with
        the excess sensor, and a value that jumps to 0 is not a change in draw.
        """
        known = [ps for ps in power_history if ps.excess_power is not None]
        if len(known) >= self._min_good_samples and (
            self._anchor is None or known[-1].timestamp > self._anchor.timestamp
        ):
            # Restarted, or not run while readings came in: start from those. One
            # or two are not enough, an inverter often starts with odd values.
            middle = statistics.median(ps.excess_power for ps in known[-3:])
            self._anchor = None
            self._set_anchor(replace(known[-1], excess_power=middle), appliances, state_by_id)
        anchor = self._anchor
        if anchor is None:
            return None
        # The middle of three, so that a kettle or an inverter's last odd value does not count
        estimate = statistics.median(anchor.available)
        for appliance in appliances:
            state = state_by_id.get(appliance.id)
            if state is None:
                continue
            is_on, watts, amps = self._draw(appliance, state)
            if appliance.id not in anchor.draws:
                # New since the dropout began: its draw is part of the house load so far
                anchor.draws[appliance.id] = (is_on, watts, amps)
                anchor.available = [x + watts for x in anchor.available]
                estimate += watts
            was_on, old_watts, old_amps = anchor.draws[appliance.id]
            if is_on and was_on:
                if amps and old_watts < DEFAULT_NOT_DRAWING_THRESHOLD_W <= state.current_power:
                    pass  # a car that slept at the last reading charges now: that is real
                elif amps and old_amps:
                    watts = old_watts * amps / old_amps
                elif appliance.dynamic_current and 0 < state.current_power < old_watts:
                    pass  # no current setting to go by: take the lower
                else:
                    watts = old_watts
            state_by_id[appliance.id] = replace(state, current_power=watts)
            estimate -= watts
        return estimate

    def _calculate_average_excess(
        self,
        power_history: list[PowerState],
        min_samples: int | None = None,
    ) -> float | None:
        """Calculate the average excess power from the history window.

        Returns ``None`` when fewer than ``min_samples`` (default
        ``self._min_good_samples``) good samples are available. A "good"
        sample is one whose ``excess_power`` is not ``None``, not NaN,
        and not Infinity.

        ``None`` signals to the optimizer's main entry that the
        current excess is untrustworthy and Phase 2/3 should be
        skipped. See the safety-only path in ``optimize()``.
        """
        if min_samples is None:
            min_samples = self._min_good_samples
        good_samples = [
            ps.excess_power
            for ps in power_history
            if ps.excess_power is not None
            and not math.isnan(ps.excess_power)
            and not math.isinf(ps.excess_power)
        ]
        if len(good_samples) < min_samples:
            return None
        return sum(good_samples) / len(good_samples)

    def _window_average_excess(
        self,
        power_history: list[PowerState],
        window_s: float,
        controller_interval: float,
    ) -> float | None:
        """Average excess over the last ``window_s`` seconds of history.

        The window holds ``window_s / controller_interval`` entries (at least
        one). A window that holds fewer entries than ``min_good_samples``
        needs all of them good; otherwise ``min_good_samples`` applies.
        """
        entries = max(1, int(window_s / controller_interval))
        return self._calculate_average_excess(
            power_history[-entries:],
            min_samples=min(self._min_good_samples, entries),
        )

    def _plan_says_on(self, appliance_id: str, plan: Plan) -> bool:
        """Check if the plan has an ON entry for this appliance in the current time window."""
        # Use HA timezone if configured, otherwise fall back to system local timezone.
        now = self._now(self._tz) if self._tz else self._now().astimezone()
        for entry in plan.entries:
            if entry.appliance_id != appliance_id:
                continue
            if entry.action in (Action.ON, Action.SET_CURRENT):
                if entry.window:
                    window_start = entry.window.start
                    window_end = entry.window.end
                    try:
                        if window_start <= now <= window_end:
                            return True
                    except TypeError:
                        # Mixed naive/aware — compare as naive
                        now_naive = now.replace(tzinfo=None)
                        start_naive = window_start.replace(tzinfo=None) if window_start.tzinfo else window_start
                        end_naive = window_end.replace(tzinfo=None) if window_end.tzinfo else window_end
                        if start_naive <= now_naive <= end_naive:
                            return True
        return False

    def _has_running_dependent(
        self,
        helper_id: str,
        decisions: list[ControlDecision],
        state_by_id: dict[str, ApplianceState],
    ) -> bool:
        """Return True if any appliance with requires_appliance=helper_id is
        running this cycle.

        "Running this cycle" means either:
          - The dependent has an ON or SET_CURRENT decision in the in-progress
            ``decisions`` list (normal allocation path).
          - The dependent has no decision yet OR has an IDLE decision, AND is
            currently physically ON (safety-only path, or transient IDLE from
            a safety rule like max_daily_activations — in both cases the
            controller treats IDLE as "no change this cycle").

        An ``Action.OFF`` decision is treated as authoritative: even if HA
        still reports the dependent as physically on (state lag), we respect
        the optimizer's intent to stop it and return False for that dependent.
        """
        dependent_ids = self._reverse_deps.get(helper_id, [])
        if not dependent_ids:
            return False
        decision_by_id = {d.appliance_id: d for d in decisions}
        for dep_id in dependent_ids:
            dec = decision_by_id.get(dep_id)
            if dec is not None and dec.action in (Action.ON, Action.SET_CURRENT):
                return True
            if dec is not None and dec.action == Action.OFF:
                # Authoritative OFF: optimizer has decided to stop this dependent.
                # Do not fall back to state (HA may still report is_on=True due
                # to lag; we trust the optimizer's intent).
                continue
            # dec is None (safety-only path, no rule fired) OR
            # dec.action == Action.IDLE (no change this cycle → trust current state).
            # In both cases, fall back to the dependent's physical state.
            dep_state = state_by_id.get(dep_id)
            if dep_state is not None and dep_state.is_on:
                return True
        return False

    def _enforce_dependency_offs(
        self,
        decisions: list[ControlDecision],
        state_by_id: dict[str, ApplianceState],
    ) -> None:
        """Force dependents OFF when their required dependency is not running.

        Mirror of ``_has_running_dependent``: the helper protects a
        dependency from being stopped while a dependent runs; this pass
        protects a dependent from running without its dependency, which
        would otherwise leave the dependent running dry (no flow) — e.g. a
        heat pump that requires a circulation pump whose operating window
        just ended. The dependency check in ``_apply_safety_rules`` only
        guards against a *missing* dependency, not a dependency that is
        decided OFF (window end, shed, battery protection) this cycle.

        A dependent is forced OFF (bypassing cooldown) when its required
        dependency is either decided OFF this cycle, or has no/IDLE decision
        and is physically off. Runs as a fixpoint so dependency chains
        (A needs B, B needs C) resolve within one call. Manually overridden
        dependents are left alone — the user's explicit choice wins.
        """
        decision_by_id = {d.appliance_id: d for d in decisions}
        changed = True
        while changed:
            changed = False
            for appliance in self._config_by_id.values():
                if not appliance.requires_appliance:
                    continue
                if appliance.override_active:
                    continue
                dec = decision_by_id.get(appliance.id)
                if dec is None:
                    # No decision this cycle. Only trust a *present* physical
                    # state: a missing state entry (transient collection miss)
                    # is not evidence the appliance stopped, and force-OFFing
                    # a running dependent on it would be a false positive.
                    state = state_by_id.get(appliance.id)
                    running = state is not None and state.is_on
                elif dec.action in (Action.ON, Action.SET_CURRENT):
                    running = True
                elif dec.action == Action.OFF:
                    # Already stopping, unless its switch interval still holds it on
                    state = state_by_id.get(appliance.id)
                    running = (
                        state is not None and state.is_on and not dec.bypasses_cooldown
                        and self._held_by_interval(appliance, state)
                    )
                else:  # Action.IDLE — no change this cycle, trust physical state
                    state = state_by_id.get(appliance.id)
                    running = state is not None and state.is_on
                if not running:
                    continue
                dep_id = appliance.requires_appliance
                dep_dec = decision_by_id.get(dep_id)
                if dep_dec is not None and dep_dec.action in (Action.ON, Action.SET_CURRENT):
                    continue  # dependency is on this cycle
                if dep_dec is not None and dep_dec.action == Action.OFF:
                    dep_off = True
                else:  # dep_dec is None or IDLE — fall back to *present* physical state
                    dep_state = state_by_id.get(dep_id)
                    if dep_state is None:
                        # Cannot confirm the dependency is off (transient state
                        # miss) — leave the dependent alone this cycle.
                        continue
                    dep_off = not dep_state.is_on
                if not dep_off:
                    continue
                dep_cfg = self._config_by_id.get(dep_id)
                dep_name = dep_cfg.name if dep_cfg else dep_id
                off_decision = ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.OFF,
                    target_current=None,
                    reason=f"Dependency '{dep_name}' not running (no-flow protection)",
                    overrides_plan=False,
                    bypasses_cooldown=True,
                )
                if dec is None:
                    decisions.append(off_decision)
                else:
                    for i, d in enumerate(decisions):
                        if d.appliance_id == appliance.id:
                            decisions[i] = off_decision
                            break
                decision_by_id[appliance.id] = off_decision
                changed = True

    def _apply_safety_rules(
        self,
        appliance: ApplianceConfig,
        state: ApplianceState,
        decisions: list[ControlDecision],
        state_by_id: dict[str, ApplianceState],
        battery_soc: float | None = None,
    ) -> tuple[ControlDecision, float] | None:
        """Apply excess-independent safety rules to a single appliance.

        Checks (in order): max_daily_runtime, max_daily_activations,
        manual override, helper_only short-circuit, EV connected,
        EV SoC target, on_only, dependency availability, time window,
        battery SoC start gate.

        ``decisions`` and ``state_by_id`` are needed for the helper_only
        short-circuit to inspect dependent state. Other rules ignore them.

        Returns a ``(ControlDecision, power_consumed)`` tuple if any
        rule fires, or ``None`` if no safety rule applies (allocation
        logic should proceed).

        Used by both the normal allocation path and the safety-only
        path triggered when ASSESS returns None.
        """
        # Max daily runtime check: if exceeded, turn OFF (safety limit - overrides everything)
        if (
            appliance.max_daily_runtime is not None
            and state.runtime_today >= appliance.max_daily_runtime
        ):
            if appliance.on_only:
                _LOGGER.info("Max daily runtime overrides on_only for %s", appliance.name)
            if appliance.override_active:
                _LOGGER.info("Max daily runtime overrides manual override for %s", appliance.name)
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.OFF,
                    target_current=None,
                    reason=f"Max daily runtime reached ({state.runtime_today} >= {appliance.max_daily_runtime})",
                    overrides_plan=False,
                    bypasses_cooldown=True,
                ),
                0.0,
            )

        # Max daily activations check: if reached and appliance is OFF, block turn-on
        if (
            appliance.max_daily_activations is not None
            and not state.is_on
            and state.activations_today >= appliance.max_daily_activations
        ):
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.IDLE,
                    target_current=None,
                    reason=f"Max daily activations reached ({state.activations_today}/{appliance.max_daily_activations})",
                    overrides_plan=False,
                    bypasses_cooldown=True,
                ),
                0.0,
            )

        # Manual override check (runs before EV connected check so overrides work
        # even when EV is disconnected — user explicitly asked to override)
        if appliance.override_active:
            if appliance.dynamic_current and appliance.current_entity:
                # Dynamic current appliance: set to max current instead of plain ON
                phases = max(appliance.phases, 1)
                if state.is_on:
                    if state.current_power > 0:
                        current_power = state.current_power
                    elif state.current_amperage is not None and state.current_amperage > 0:
                        current_power = state.current_amperage * self.grid_voltage * phases
                    else:
                        current_power = appliance.nominal_power
                    target_power = appliance.max_current * self.grid_voltage * phases
                    power_consumed = max(target_power - current_power, 0.0)
                else:
                    power_consumed = appliance.max_current * self.grid_voltage * phases
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=Action.SET_CURRENT,
                        target_current=appliance.max_current,
                        reason="Manual override active (dynamic current at max)",
                        overrides_plan=True,
                        # A manual override is an explicit "act now" command:
                        # bypass the switch interval and the dynamic-current
                        # throttle so the change is applied immediately.
                        bypasses_cooldown=True,
                    ),
                    power_consumed,
                )
            power_consumed = appliance.nominal_power if not state.is_on else 0.0
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.ON,
                    target_current=None,
                    reason="Manual override active",
                    overrides_plan=True,
                    bypasses_cooldown=True,
                ),
                power_consumed,
            )

        # Helper-only short-circuit: appliance never runs on its own,
        # only as a slave to its dependents. Placed AFTER manual override
        # (override always wins) and BEFORE EV connected / on_only / time
        # window so those rules don't apply to helpers (helpers have no
        # agency of their own — see design spec for rationale).
        if appliance.helper_only:
            if self._has_running_dependent(appliance.id, decisions, state_by_id):
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=Action.ON,
                        target_current=None,
                        reason="Helper-only: dependent is running",
                        overrides_plan=False,
                    ),
                    0.0,  # Power already credited via dep injection in _allocate_on
                )
            else:
                action = Action.OFF if state.is_on else Action.IDLE
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=action,
                        target_current=None,
                        reason="Helper-only: no dependent running",
                        overrides_plan=False,
                        bypasses_cooldown=True,
                    ),
                    0.0,
                )

        # EV connected check: only proceed if ev_connected is explicitly True.
        # If the sensor is unavailable (None) or disconnected (False), stop if ON or skip if OFF.
        # Placed after override check so manual overrides still work for disconnected EVs.
        if appliance.ev_connected_entity and state.ev_connected is not True:
            action = Action.OFF if state.is_on else Action.IDLE
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=action,
                    target_current=None,
                    reason="EV not confirmed connected (sensor: %s)" % (
                        "unavailable" if state.ev_connected is None else "disconnected"
                    ),
                    overrides_plan=False,
                    bypasses_cooldown=True,
                ),
                0.0,
            )

        # EV home-presence gate: only manage the EV while it's at home. An away car
        # (e.g. at a remote charger) must never be driven ON/SET_CURRENT, so it never
        # becomes a shed candidate. Opt-in: only applies when ev_home_entity is set.
        #
        # Tri-state: True → manage normally. False (explicitly away) → shed. None
        # (tracker unavailable/unknown) → never START a new charge, but do not
        # interrupt an ongoing one either. Failing closed on a transient tracker
        # outage would yank the car off mid-session on every HA restart.
        if appliance.ev_home_entity and state.ev_at_home is not True:
            if state.ev_at_home is False or not state.is_on:
                reason = (
                    "EV not at home"
                    if state.ev_at_home is False
                    else "EV location unknown"
                )
                action = Action.OFF if state.is_on else Action.IDLE
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=action,
                        target_current=None,
                        reason=reason,
                        overrides_plan=False,
                        bypasses_cooldown=True,
                    ),
                    0.0,
                )

        # EV SoC target check: stop charging when target reached
        # Placed before on_only so that EV SoC target is respected even for on_only appliances
        if (appliance.ev_target_soc is not None
                and state.ev_soc is not None
                and state.ev_soc >= appliance.ev_target_soc):
            action = Action.OFF if state.is_on else Action.IDLE
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=action,
                    target_current=None,
                    reason=f"EV SoC target reached ({state.ev_soc:.0f}% >= {appliance.ev_target_soc:.0f}%)",
                    overrides_plan=False,
                    bypasses_cooldown=True,
                ),
                0.0,
            )

        # on_only check: if the appliance is already ON and is on_only, keep it ON
        if appliance.on_only and state.is_on:
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.ON,
                    target_current=None,
                    reason="on_only appliance - staying on",
                    overrides_plan=False,
                ),
                0.0,  # Already consuming power, no new allocation needed
            )

        # Dependency availability check
        # Note: this site deliberately does NOT set bypasses_cooldown=True.
        # A missing dependency is a configuration condition (the user
        # disabled or removed the dependency), not a runtime safety
        # constraint, and the existing behavior — respect the switch
        # interval — is the conservative default. If we ever want
        # immediate-OFF semantics here, set the flag and update the
        # bypass-flag test class.
        if appliance.requires_appliance:
            dep_config = self._config_by_id.get(appliance.requires_appliance)
            if dep_config is None:
                action = Action.OFF if state.is_on else Action.IDLE
                return (
                    ControlDecision(
                        appliance_id=appliance.id, action=action, target_current=None,
                        reason=f"Dependency '{appliance.requires_appliance}' unavailable (disabled or removed)",
                        overrides_plan=False,
                    ),
                    0.0,
                )
            blocker = None if state.is_on else self._dependency_blocker(dep_config, battery_soc, (appliance.id,))
            if blocker is not None:
                return (
                    ControlDecision(
                        appliance_id=appliance.id, action=Action.IDLE, target_current=None,
                        reason=f"Waiting: dependency '{dep_config.name}' may not run ({blocker})",
                        overrides_plan=False,
                    ),
                    0.0,
                )

        # Time window check: restrict appliance to specific operating hours
        if appliance.start_after is not None or appliance.end_before is not None:
            current_time = self._now(self._tz).time() if self._tz else self._now().time()
            if not self._is_within_time_window(current_time, appliance.start_after, appliance.end_before):
                action = Action.OFF if state.is_on else Action.IDLE
                # Build a descriptive reason
                window_parts: list[str] = []
                if appliance.start_after is not None:
                    window_parts.append(f"after {appliance.start_after.strftime('%H:%M')}")
                if appliance.end_before is not None:
                    window_parts.append(f"before {appliance.end_before.strftime('%H:%M')}")
                window_desc = " and ".join(window_parts)
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=action,
                        target_current=None,
                        reason=f"Outside operating window ({window_desc})",
                        overrides_plan=False,
                        bypasses_cooldown=True,
                    ),
                    0.0,
                )

        if appliance.id in self._blocked_starts and not state.is_on:
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.IDLE,
                    target_current=None,
                    reason=self._blocked_starts[appliance.id],
                    overrides_plan=False,
                ),
                0.0,
            )

        # Battery SoC start gate: don't start this appliance until the home
        # battery has at least this charge level. Only blocks OFF→ON — a
        # running appliance is not stopped (that's min_battery_soc's job).
        # No battery sensor configured → graceful no-op (allow start).
        # Sensor configured but unavailable → fail closed: a dropout must not
        # look like "no battery" and let the start through.
        # The same goes for the global min_battery_soc: without a reading nobody
        # knows whether the battery may be used.
        if (
            (appliance.min_battery_soc_start is not None or self._min_battery_soc)
            and battery_soc is None
            and self._battery_soc_configured
            and not state.is_on
        ):
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.IDLE,
                    target_current=None,
                    reason="Waiting for battery SoC (sensor unavailable)",
                    overrides_plan=False,
                    bypasses_cooldown=True,
                ),
                0.0,
            )
        if (
            appliance.min_battery_soc_start is not None
            and battery_soc is not None
            and not state.is_on
            and battery_soc < appliance.min_battery_soc_start
        ):
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.IDLE,
                    target_current=None,
                    reason=(
                        f"Waiting for battery SoC "
                        f"{battery_soc:.0f}% >= {appliance.min_battery_soc_start:.0f}%"
                    ),
                    overrides_plan=False,
                    bypasses_cooldown=True,
                ),
                0.0,
            )

        return None

    def _dependency_blocker(
        self, dependency: ApplianceConfig, battery_soc: float | None, seen: tuple[str, ...],
    ) -> str | None:
        """Why the dependency would be switched off if it ran now, such as its time window, else None.

        Without this, an appliance starts it, both are stopped in the next
        cycle, and that repeats. Follows what the dependency itself requires.
        """
        state = self._state_by_id.get(dependency.id)
        if state is None or dependency.id in seen:
            return None
        if dependency.helper_only:
            # Only its daily maximum stops a helper: without the other rules
            dependency = replace(
                dependency, helper_only=False, start_after=None, end_before=None,
                ev_connected_entity=None, ev_home_entity=None, ev_target_soc=None,
            )
        result = self._apply_safety_rules(dependency, replace(state, is_on=True), [], self._state_by_id, battery_soc)
        if result is not None and result[0].action == Action.OFF:
            return result[0].reason
        needs = self._config_by_id.get(dependency.requires_appliance or "")
        return self._dependency_blocker(needs, battery_soc, (*seen, dependency.id)) if needs else None

    def _optimize_safety_only(
        self,
        state_by_id: dict[str, ApplianceState],
        sorted_appliances: list[ApplianceConfig],
        power_state: PowerState,
        min_battery_soc: float | None,
        *,
        min_battery_soc_hysteresis: float = 0.0,
        battery_protection_active: bool = False,
        force_charge: bool = False,
        auto_grid_charge_engaged: bool = False,
    ) -> OptimizerResult:
        """Run safety checks and Phase 4 only; skip Phase 2/2.5/3.

        Called when ASSESS returns None. Appliances with no safety
        rule firing receive no decision in the result — the
        controller treats 'absent from result' as 'no change this
        cycle', keeping currently-ON appliances ON without Phase 3
        SHED deciding to turn them off on untrustworthy data.

        Exception: currently-ON big consumers that pass all safety
        checks emit an ON decision so Phase 4 (battery discharge
        protection) can see them and apply discharge limits.
        """
        decisions: list[ControlDecision] = []
        for appliance in sorted_appliances:
            state = state_by_id.get(appliance.id)
            if state is None:
                decisions.append(ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.IDLE,
                    target_current=None,
                    reason="No state data available",
                    overrides_plan=False,
                ))
                continue
            safety_result = self._apply_safety_rules(
                appliance, state,
                decisions=decisions,
                state_by_id=state_by_id,
                battery_soc=power_state.battery_soc,
            )
            if safety_result is not None:
                decision, _ = safety_result
                decisions.append(decision)
            elif state.is_on and appliance.is_big_consumer:
                # Emit a hold-ON decision so Phase 4 can see this big consumer
                # and apply battery discharge limits. Without a decision entry
                # _battery_discharge_protection would not detect it as active.
                decisions.append(ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.ON,
                    target_current=None,
                    reason="Excess unavailable - holding state",
                    overrides_plan=False,
                ))

        battery_action = self._battery_discharge_protection(
            decisions, sorted_appliances,
            battery_soc=power_state.battery_soc,
            min_battery_soc=min_battery_soc,
            min_battery_soc_hysteresis=min_battery_soc_hysteresis,
            battery_protection_active=battery_protection_active,
            force_charge=force_charge,
            auto_grid_charge_engaged=auto_grid_charge_engaged,
        )

        _LOGGER.info(
            "Optimizer safety-only path: %d decisions, battery_action=%s",
            len(decisions), battery_action,
        )

        # Dependency consistency: no dependent may run while its required
        # dependency is off or turning off this cycle (no-flow protection).
        self._enforce_dependency_offs(decisions, state_by_id)

        return OptimizerResult(
            decisions=decisions,
            battery_discharge_action=battery_action,
        )

    def _allocate_appliance(
        self,
        appliance: ApplianceConfig,
        state: ApplianceState,
        avg_budget: float,
        instant_budget: float,
        plan: Plan,
        tariff: TariffInfo,
        decisions: list[ControlDecision] | None = None,
        state_by_id: dict[str, ApplianceState] | None = None,
        battery_soc: float | None = None,
    ) -> tuple[ControlDecision, float]:
        """Determine the desired action for a single appliance.

        Budgets:
            avg_budget: per-appliance or global averaged excess. Used as
                the turn-on gate for currently-OFF appliances and as
                the upper bump ceiling (via ``min(instant, avg)``) for
                already-ON dynamic-current adjustments.
            instant_budget: instantaneous excess (from the latest
                power_state snapshot, decremented by each prior
                allocation's delta). Used as the reactive view for
                dynamic-current adjustments and as the physical-reality
                check read by Phase 3 SHED.

        Returns:
            A tuple of (ControlDecision, power_delta). power_delta is
            positive if the appliance commits more power from the
            budgets; negative if it frees power; zero if no budget
            change. The caller applies power_delta to both budgets.
        """
        # --- Pre-checks (highest priority, checked first) ---
        # All excess-independent safety rules live in _apply_safety_rules
        # so the safety-only optimizer path (triggered when ASSESS returns
        # None) can reuse them.
        safety_result = self._apply_safety_rules(
            appliance, state,
            decisions=decisions if decisions is not None else [],
            state_by_id=state_by_id if state_by_id is not None else {},
            battery_soc=battery_soc,
        )
        if safety_result is not None:
            return safety_result

        # --- Already-ON appliances ---
        # Note: instant_budget (from measured grid power) already reflects
        # these appliances' consumption. For non-dynamic appliances we
        # return power_delta=0 because the power is already in the
        # measurement. For dynamic-current adjustments we return the
        # delta between the new commanded power and the currently drawn
        # power — that delta is the new commitment on top of what the
        # grid measurement already reflects. The SHED phase uses
        # state.current_power to correctly calculate freed power when
        # turning off.
        if state.is_on:
            if appliance.dynamic_current and appliance.current_entity:
                # Guard: skip SET_CURRENT adjustments when the EV is not
                # actually charging (car at limit, asleep, or refused to
                # start). Prevents burning EV API quotas on current
                # rewrites that have no effect. The switch may be ON
                # ("charge enabled") without the car drawing power.
                # EV-scoped: only appliances with EV presence/charging
                # inputs can meaningfully "not be charging"; a generic
                # modulating load (heater etc.) with a low power reading
                # must keep its normal allocation.
                if (
                    (appliance.ev_connected_entity or appliance.ev_charging_entity)
                    and not self._ev_is_charging(appliance, state)
                ):
                    return (
                        ControlDecision(
                            appliance_id=appliance.id,
                            action=Action.ON,
                            target_current=None,
                            reason="Staying on - not drawing power",
                            overrides_plan=False,
                        ),
                        0.0,
                    )
                # Dual-budget bump clamp: use min(instant_budget, avg_budget)
                # as the excess view for target computation. Asymmetric by
                # design — reacts fast when instant_budget drops (physical
                # drop), refuses to bump upward past what avg_budget says
                # is sustainable (transient peak). Add current_power back
                # since it's already reflected in the grid measurement.
                phases = max(appliance.phases, 1)
                if state.current_power > 0:
                    current_power = state.current_power
                elif state.current_amperage is not None and state.current_amperage > 0:
                    current_power = state.current_amperage * self.grid_voltage * phases
                else:
                    current_power = appliance.nominal_power
                # Without its own grid share: only the sun may raise the current.
                own_avg_share, own_share = self._own_grid_share
                excess_for_adjustment = min(instant_budget - own_share, avg_budget - own_avg_share)
                solar_available = excess_for_adjustment + current_power
                assist_factor = self._battery_assist_factor(appliance, battery_soc)
                available = (
                    solar_available * assist_factor
                    if assist_factor > 1.0 and solar_available > 0
                    else solar_available
                )
                raw_amps = available / (self.grid_voltage * phases)
                target_amps = _step_floor(raw_amps, appliance.current_step)
                # An estimate is good enough to lower the current, not to raise it
                present_amps = current_power / (self.grid_voltage * phases)
                if self._no_reading and state.current_amperage:
                    present_amps = min(present_amps, state.current_amperage)
                hold = self._no_reading and target_amps > present_amps
                if hold:
                    target_amps = present_amps

                # Compute cheap-window override BEFORE the "below min_current"
                # early-return so a configured override keeps the appliance
                # running through transient negative-budget cycles instead of
                # falling back to a SHED-eligible "staying on" decision.
                override_amps = self._cheap_window_target_amps(appliance, tariff, phases)
                override_active = (
                    override_amps is not None
                    and override_amps > max(target_amps, appliance.min_current)
                )

                if hold and not override_active:
                    return (
                        ControlDecision(
                            appliance_id=appliance.id,
                            action=Action.ON,
                            target_current=None,
                            reason="Staying on - holding current (excess sensor unavailable)",
                            overrides_plan=False,
                        ),
                        # The deficit left is this appliance's own (the battery's
                        # share with Battery Assist, or a draw above its setting):
                        # credit it, or SHED would take it from another one.
                        own_share + min(excess_for_adjustment, 0.0),
                    )

                grid_supported = override_active or (
                    appliance.id in self._grid_draws and target_amps < appliance.min_current
                )
                if target_amps < appliance.min_current and not grid_supported:
                    # Not enough for minimum current and no override - SHED will handle turning off
                    reason = self._with_assist_note(
                        _format_staying_on_dynamic(
                            current_amperage=state.current_amperage,
                            current_power=current_power,
                            off_threshold=self._off_threshold,
                            instant_budget=instant_budget,
                        ),
                        appliance, battery_soc,
                    )
                    return (
                        ControlDecision(
                            appliance_id=appliance.id,
                            action=Action.ON,
                            target_current=None,
                            reason=reason,
                            overrides_plan=False,
                        ),
                        0.0,
                    )

                target_amps = max(appliance.min_current, min(target_amps, appliance.max_current))
                if override_active:
                    target_amps = override_amps  # already capped by helper
                power_at_target = target_amps * self.grid_voltage * phases
                power_delta = power_at_target - current_power
                assist_active = assist_factor > 1.0 and not grid_supported
                if assist_active:
                    # Only the solar-covered part is a claim on the solar budget;
                    # the battery covers the rest of the draw.
                    power_delta = min(solar_available, power_at_target) - current_power
                if grid_supported:
                    # The part above the sun comes from the grid on purpose. Tag the
                    # reason so SHED's grid-supplement guard skips this decision, and
                    # charge the budget only with what the new grid share leaves over.
                    label = "cheap-window target" if override_active else "minimum current"
                    reason = (
                        f"Grid supplement ({label}): {target_amps:.1f}A "
                        f"({power_at_target:.0f}W, {max(solar_available, 0.0):.0f}W solar-supportable)"
                    )
                    excess_after = instant_budget - own_share - power_delta
                    excess_after += min(
                        max(-excess_after, 0.0), power_at_target,
                        self._grid_target_watts(appliance, tariff),
                    )
                    return (
                        ControlDecision(
                            appliance_id=appliance.id,
                            action=Action.SET_CURRENT,
                            target_current=target_amps,
                            reason=reason,
                            overrides_plan=False,
                        ),
                        instant_budget - excess_after,
                    )
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=Action.SET_CURRENT,
                        target_current=target_amps,
                        reason=(
                            self._battery_assist_reason(
                                appliance, solar_available, power_at_target, battery_soc,
                            )
                            if assist_active
                            else self._with_assist_note(
                                f"Dynamic current adjustment: {target_amps:.1f}A "
                                f"({available:.0f}W available)",
                                appliance, battery_soc,
                            )
                        ),
                        overrides_plan=False,
                    ),
                    # The delta from current consumption. Its grid share in the budget
                    # goes too: it runs on the sun now.
                    power_delta + own_share,
                )
            else:
                # Non-dynamic: keep ON, no new allocation needed
                # Until the sun clearly covers it: around balance the battery's
                # discharge limit would be switched almost every cycle.
                grid_share = self._own_grid_share[1]
                if appliance.id in self._grid_draws and (
                    grid_share > 0
                    or (appliance.id in self._on_grid and instant_budget < DEFAULT_ON_THRESHOLD)
                ):
                    self._on_grid.add(appliance.id)
                else:
                    self._on_grid.discard(appliance.id)
                reason = (
                    f"Grid supplement: staying on, {grid_share:.0f}W from grid "
                    f"(tariff {tariff.current_price:.3f})"
                    if appliance.id in self._on_grid
                    else "Staying on - excess sensor unavailable"
                    if self._no_reading
                    else _format_staying_on_standard(
                        current_power=state.current_power,
                        off_threshold=self._off_threshold,
                        instant_budget=instant_budget,
                    )
                )
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=Action.ON,
                        target_current=None,
                        reason=reason,
                        overrides_plan=False,
                    ),
                    0.0,  # Already consuming, already in measured excess
                )

        # --- Opportunity cost check (currently OFF) ---
        # When grid price < feed-in tariff, it's more economical to export
        # the solar and let the appliance buy from the grid.  The appliance
        # should be turned ON with grid supplement; do NOT deduct from the
        # solar excess budget since the appliance draws from the grid while
        # solar is exported.  Limited to 3 grid-supplemented appliances per
        # cycle to prevent cascading.
        if (
            self._grid_allowed(appliance, tariff)
            and tariff.current_price < tariff.feed_in_tariff
            and self._grid_limit_allows(appliance, min(avg_budget, instant_budget))
            and self._grid_supplement_count < 3
        ):
            self._grid_supplement_count += 1
            dep_power = self._start_dependency(appliance)
            if appliance.dynamic_current and appliance.current_entity:
                # If the appliance has a cheap-window target current configured
                # AND this tariff qualifies as cheap for the appliance, use the
                # override target instead of min_current. Otherwise default to
                # min_current as before.
                phases = max(appliance.phases, 1)
                override_amps = self._cheap_window_target_amps(appliance, tariff, phases)
                # Grid and sun together cover the minimum (_grid_limit_allows)
                target_amps = max(override_amps or 0.0, appliance.min_current)
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=Action.SET_CURRENT,
                        target_current=target_amps,
                        reason=(
                            f"Grid supplement (export solar at {tariff.feed_in_tariff:.3f}, "
                            f"buy grid at {tariff.current_price:.3f}): {target_amps:.1f}A"
                        ),
                        overrides_plan=False,
                    ),
                    dep_power,  # Don't deduct from solar excess -- appliance runs from grid
                )
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.ON,
                    target_current=None,
                    reason=(
                        f"Grid supplement (export solar at {tariff.feed_in_tariff:.3f}, "
                        f"buy grid at {tariff.current_price:.3f})"
                    ),
                    overrides_plan=False,
                ),
                dep_power,  # Don't deduct from solar excess -- appliance runs from grid
            )

        # --- Dynamic current appliances (currently OFF) ---
        if appliance.dynamic_current:
            dep_power = self._dependency_power(appliance)
            decision, power = self._allocate_dynamic_current(
                appliance, state, avg_budget - dep_power, tariff, plan,
                battery_soc=battery_soc,
                instant_budget=instant_budget - dep_power,
            )
            if decision.action == Action.SET_CURRENT:
                power += self._start_dependency(appliance)
            return decision, power

        # --- Standard (on/off) appliances (currently OFF) ---
        return self._allocate_standard(
            appliance, state, avg_budget, tariff, plan,
            instant_budget=instant_budget,
        )

    def _dependency_power(self, appliance: ApplianceConfig) -> float:
        """Watts of the required appliance if it has to be started too, else 0."""
        dep_id = appliance.requires_appliance
        dep_state = self._state_by_id.get(dep_id) if dep_id else None
        dep_config = self._config_by_id.get(dep_id) if dep_id else None
        if dep_state is None or dep_state.is_on or dep_config is None or dep_id in self._pending_dep_decisions:
            return 0.0
        return dep_config.nominal_power

    def _start_dependency(self, appliance: ApplianceConfig) -> float:
        """Decide to start the required appliance if it is off; returns its watts."""
        dep_power = self._dependency_power(appliance)
        if dep_power > 0:
            self._pending_dep_decisions[appliance.requires_appliance] = ControlDecision(
                appliance_id=appliance.requires_appliance,
                action=Action.ON,
                target_current=None,
                reason=f"Started as dependency for {appliance.name}",
                overrides_plan=False,
            )
        return dep_power

    def _allocate_standard(
        self,
        appliance: ApplianceConfig,
        state: ApplianceState,
        avg_budget: float,
        tariff: TariffInfo,
        plan: Plan | None = None,
        instant_budget: float | None = None,
    ) -> tuple[ControlDecision, float]:
        """Allocate a standard on/off appliance using hysteresis thresholds.

        This is only called for appliances that are currently OFF, so the
        averaged view (``avg_budget``) is the right conservative gate for
        a new start. The power also has to be there now: otherwise SHED
        would cancel the start, after stopping lower-priority loads for it.

        Includes grid supplementation logic when tariff is cheap.
        """
        dep_power = self._dependency_power(appliance)

        # Determine plan-aware threshold
        plan_on = (
            self._plan_says_on(appliance.id, plan)
            if self._plan_influence != "none" and plan is not None
            else False
        )

        if plan_on and self._plan_influence == "light":
            # Plan says ON: reduced threshold (no buffer)
            threshold = appliance.nominal_power
        elif plan_on and self._plan_influence == "plan_follows":
            # Plan says ON: allow activation with minimal excess (but not zero)
            threshold = max(appliance.nominal_power * 0.1, 50.0)
        else:
            # Normal threshold
            on_buf = appliance.on_threshold if appliance.on_threshold is not None else DEFAULT_ON_THRESHOLD
            threshold = appliance.nominal_power + on_buf

        # Appliance is currently OFF - use computed threshold (plus dependency power if needed)
        power_needed = threshold + dep_power
        # For plan_follows, only count the solar portion when excess is less than
        # nominal_power -- the remainder is drawn from the grid as planned.
        power_consumed = appliance.nominal_power
        if plan_on and self._plan_influence == "plan_follows":
            power_consumed = min(avg_budget, power_consumed)
        enough_now = (
            instant_budget is None
            or instant_budget - power_consumed - dep_power >= self._off_threshold
            or self._never_shed(appliance, state)
        )
        if avg_budget >= power_needed and enough_now:
            # If dependency is OFF, inject a pending decision to turn it ON
            power_consumed += self._start_dependency(appliance)
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.ON,
                    target_current=None,
                    reason=f"Excess available ({avg_budget:.0f}W >= {power_needed:.0f}W needed)",
                    overrides_plan=False,
                ),
                power_consumed,
            )

        # --- Grid supplementation for standard appliances ---
        # If not enough excess but tariff is cheap, allow grid to fill the gap.
        # Only deduct the solar portion from the excess budget; the grid portion
        # is intentionally imported and should not make avg_budget negative.
        if (
            self._grid_allowed(appliance, tariff)
            and self._is_cheap_for_appliance(tariff, appliance)
        ):
            max_grid = appliance.max_grid_power if appliance.max_grid_power is not None else appliance.nominal_power
            solar_now = avg_budget if instant_budget is None else min(avg_budget, instant_budget)
            solar_portion = max(solar_now, 0.0)
            grid_supplement_needed = appliance.nominal_power - solar_portion
            if grid_supplement_needed <= max_grid:
                # If dependency is OFF, inject a pending decision to turn it ON
                grid_power_consumed = solar_portion + self._start_dependency(appliance)
                effective_threshold = appliance.cheap_price_threshold if appliance.cheap_price_threshold is not None else tariff.cheap_price_threshold
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=Action.ON,
                        target_current=None,
                        reason=(
                            f"Grid supplement: {grid_supplement_needed:.0f}W from grid "
                            f"(tariff {tariff.current_price:.3f} <= "
                            f"threshold {effective_threshold:.3f})"
                        ),
                        overrides_plan=False,
                    ),
                    grid_power_consumed,  # Solar portion + dependency power from excess budget
                )

        # Deadline must-run: force ON if deadline is approaching and min_runtime not met
        if (
            appliance.schedule_deadline is not None
            and appliance.min_daily_runtime is not None
            and state.runtime_today < appliance.min_daily_runtime
        ):
            current_time = self._now(self._tz).time() if self._tz else self._now().time()
            deadline = appliance.schedule_deadline
            remaining_runtime = (appliance.min_daily_runtime - state.runtime_today).total_seconds()

            # Calculate time until deadline
            now_seconds = current_time.hour * 3600 + current_time.minute * 60 + current_time.second
            deadline_seconds = deadline.hour * 3600 + deadline.minute * 60
            is_overnight = deadline_seconds <= now_seconds
            if is_overnight:
                deadline_seconds += 86400  # overnight deadline
            time_until_deadline = deadline_seconds - now_seconds

            if time_until_deadline <= remaining_runtime * 1.1:  # 10% buffer
                deadline_label = deadline.strftime("%H:%M") + (
                    " (tomorrow)" if is_overnight else ""
                )
                reason = (
                    f"Deadline must-run: {format_duration(remaining_runtime)} "
                    f"remaining, deadline {deadline_label} "
                    f"(in {format_duration(time_until_deadline)})"
                )
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=Action.ON,
                        target_current=None,
                        reason=reason,
                        overrides_plan=False,
                        bypasses_cooldown=True,
                    ),
                    appliance.nominal_power + self._start_dependency(appliance),
                )

        return (
            ControlDecision(
                appliance_id=appliance.id,
                action=Action.IDLE,
                target_current=None,
                reason=(
                    f"Insufficient excess ({avg_budget:.0f}W < {power_needed:.0f}W needed)"
                    if avg_budget < power_needed
                    else f"Waiting for instant excess ({instant_budget:.0f}W < "
                    f"{power_consumed + dep_power:.0f}W needed, averaged {avg_budget:.0f}W)"
                ),
                overrides_plan=False,
            ),
            0.0,
        )

    def _allocate_dynamic_current(
        self,
        appliance: ApplianceConfig,
        state: ApplianceState,
        avg_budget: float,
        tariff: TariffInfo,
        plan: Plan | None = None,
        battery_soc: float | None = None,
        instant_budget: float | None = None,
    ) -> tuple[ControlDecision, float]:
        """Allocate a dynamic current appliance (e.g., EV charger).

        This is only called for appliances that are currently OFF. A plain
        start uses the lower of the two views, ``min(instant_budget,
        avg_budget)``, as the gate and for the amperage:
            amps = min(instant_budget, avg_budget) / (grid_voltage * phases)
        clamped to [min_current, max_current]. A sunny spell still in the
        average cannot start a car the sun has stopped feeding, and the car
        never starts above what is there now, which SHED would cancel.
        """
        phases = max(appliance.phases, 1)

        # Determine plan-aware threshold buffer
        plan_on = (
            self._plan_says_on(appliance.id, plan)
            if self._plan_influence != "none" and plan is not None
            else False
        )

        if plan_on and self._plan_influence == "light":
            # Plan says ON: no hysteresis buffer
            dynamic_buffer = 0.0
        elif plan_on and self._plan_influence == "plan_follows":
            # Plan says ON: allow activation at minimum current with no buffer
            dynamic_buffer = 0.0
        else:
            dynamic_buffer = appliance.on_threshold if appliance.on_threshold is not None else DEFAULT_DYNAMIC_ON_THRESHOLD

        min_watts_needed = appliance.min_current * self.grid_voltage * phases + dynamic_buffer

        # Battery Assist: the battery may cover part of the draw, so the sun
        # only has to cover `share` of it. Scale the solar figure by 1/share.
        assist_factor = self._battery_assist_factor(appliance, battery_soc)
        assist_budget = (
            avg_budget * assist_factor
            if assist_factor > 1.0 and avg_budget > 0
            else avg_budget
        )
        gate_budget = avg_budget if instant_budget is None else min(instant_budget, avg_budget)
        assist_gate_budget = (
            gate_budget * assist_factor
            if assist_factor > 1.0 and gate_budget > 0
            else gate_budget
        )

        if assist_gate_budget < min_watts_needed:
            # Not enough excess — try grid supplementation if tariff is cheap
            if (
                self._grid_allowed(appliance, tariff)
                and self._is_cheap_for_appliance(tariff, appliance)
                and self._grid_limit_allows(appliance, gate_budget)
            ):
                override_amps = self._cheap_window_target_amps(appliance, tariff, phases)
                # Grid and sun together cover the minimum (_grid_limit_allows)
                target_amps = max(override_amps or 0.0, appliance.min_current)
                target_power = target_amps * self.grid_voltage * phases
                solar_portion = max(gate_budget, 0.0)
                effective_threshold = appliance.cheap_price_threshold if appliance.cheap_price_threshold is not None else tariff.cheap_price_threshold
                if override_amps is not None:
                    reason = (
                        f"Grid supplement (cheap-window target): {target_amps:.1f}A "
                        f"({target_power:.0f}W, {solar_portion:.0f}W solar, "
                        f"tariff {tariff.current_price:.3f} <= threshold {effective_threshold:.3f})"
                    )
                else:
                    reason = (
                        f"Grid supplement: dynamic current at {target_amps:.0f}A "
                        f"({target_power:.0f}W, {solar_portion:.0f}W solar, "
                        f"tariff {tariff.current_price:.3f} <= threshold {effective_threshold:.3f})"
                    )
                return (
                    ControlDecision(
                        appliance_id=appliance.id,
                        action=Action.SET_CURRENT,
                        target_current=target_amps,
                        reason=reason,
                        overrides_plan=False,
                    ),
                    solar_portion,  # Only deduct solar portion from excess budget
                )

            # Deadline must-run: force ON at minimum current if deadline is approaching
            if (
                appliance.schedule_deadline is not None
                and appliance.min_daily_runtime is not None
                and state.runtime_today < appliance.min_daily_runtime
            ):
                current_time = self._now(self._tz).time() if self._tz else self._now().time()
                deadline = appliance.schedule_deadline
                remaining_runtime = (appliance.min_daily_runtime - state.runtime_today).total_seconds()
                now_seconds = current_time.hour * 3600 + current_time.minute * 60 + current_time.second
                deadline_seconds = deadline.hour * 3600 + deadline.minute * 60
                is_overnight = deadline_seconds <= now_seconds
                if is_overnight:
                    deadline_seconds += 86400
                time_until_deadline = deadline_seconds - now_seconds
                if time_until_deadline <= remaining_runtime * 1.1:
                    min_power = appliance.min_current * self.grid_voltage * phases
                    deadline_label = deadline.strftime("%H:%M") + (
                        " (tomorrow)" if is_overnight else ""
                    )
                    reason = (
                        f"Deadline must-run: {format_duration(remaining_runtime)} "
                        f"remaining, deadline {deadline_label} "
                        f"(in {format_duration(time_until_deadline)})"
                    )
                    return (
                        ControlDecision(
                            appliance_id=appliance.id,
                            action=Action.SET_CURRENT,
                            target_current=appliance.min_current,
                            reason=reason,
                            overrides_plan=False,
                            bypasses_cooldown=True,
                        ),
                        min_power,
                    )

            if assist_budget >= min_watts_needed:
                # The average clears the minimum, the instant reading does not.
                idle_reason = (
                    f"Waiting for instant excess ({assist_gate_budget:.0f}W < "
                    f"{min_watts_needed:.0f}W needed, averaged {avg_budget:.0f}W)"
                )
            elif assist_factor > 1.0:
                idle_reason = format_battery_assist_waiting(
                    max(avg_budget, 0.0), min_watts_needed / assist_factor,
                    100.0 / assist_factor, battery_soc, appliance.battery_assist_min_soc,
                )
            else:
                idle_reason = self._with_assist_note(
                    f"Insufficient excess for min current "
                    f"({avg_budget:.0f}W < {min_watts_needed:.0f}W needed "
                    f"[{appliance.min_current:.1f}A * {self.grid_voltage}V * {phases} + "
                    f"{dynamic_buffer:.0f}W buffer])",
                    appliance, battery_soc,
                )
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.IDLE,
                    target_current=None,
                    reason=idle_reason,
                    overrides_plan=False,
                ),
                0.0,
            )

        raw_amps = assist_gate_budget / (self.grid_voltage * phases)
        clamped_amps = _step_floor(raw_amps, appliance.current_step)

        natural_target_amps = max(appliance.min_current, min(clamped_amps, appliance.max_current))

        override_amps = self._cheap_window_target_amps(appliance, tariff, phases)
        override_active = override_amps is not None and override_amps > natural_target_amps
        target_amps = override_amps if override_active else natural_target_amps

        power_consumed = target_amps * self.grid_voltage * phases

        if override_active:
            # Override drives target above natural solar-supportable amps; the extra
            # portion comes from grid. Tag the reason so SHED's grid-supplement guard
            # skips this decision, and only deduct the solar-supportable amperage from
            # the budget so other appliances are not collateral-shed.
            natural_power = natural_target_amps * self.grid_voltage * phases
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.SET_CURRENT,
                    target_current=target_amps,
                    reason=(
                        f"Grid supplement (cheap-window target): {target_amps:.1f}A "
                        f"({power_consumed:.0f}W, {natural_power:.0f}W solar)"
                    ),
                    overrides_plan=False,
                ),
                natural_power,
            )

        if assist_factor > 1.0:
            return (
                ControlDecision(
                    appliance_id=appliance.id,
                    action=Action.SET_CURRENT,
                    target_current=target_amps,
                    reason=self._battery_assist_reason(
                        appliance, gate_budget, power_consumed, battery_soc,
                    ),
                    overrides_plan=False,
                ),
                # Only the solar-covered part is a claim on the solar budget.
                min(max(gate_budget, 0.0), power_consumed),
            )

        return (
            ControlDecision(
                appliance_id=appliance.id,
                action=Action.SET_CURRENT,
                target_current=target_amps,
                reason=self._with_assist_note(
                    f"Dynamic current set to {target_amps:.1f}A ({power_consumed:.0f}W)",
                    appliance, battery_soc,
                ),
                overrides_plan=False,
            ),
            power_consumed,
        )

    # ------------------------------------------------------------------
    # Battery Assist (solar-led)
    # ------------------------------------------------------------------

    def _battery_assist_factor(
        self, appliance: ApplianceConfig, battery_soc: float | None,
    ) -> float:
        """Return 1.0 (plain solar) or 1/share while Battery Assist is engaged.

        share = 1 - max_share/100, max share capped at 90% so the factor is at
        most 10. Engaged only when the switch is on, max share > 0 and battery
        SoC is known and >= the floor. After SoC drops below the floor the
        appliance is held out (``_assist_blocked``) until SoC >= floor + 2%.
        """
        max_share = min(max(appliance.battery_assist_max_share, 0.0), MAX_BATTERY_ASSIST_SHARE)
        if not appliance.battery_assist_enabled or max_share <= 0:
            self._assist_blocked.discard(appliance.id)
            return 1.0
        if battery_soc is None:
            return 1.0
        floor = appliance.battery_assist_min_soc
        if battery_soc < floor:
            self._assist_blocked.add(appliance.id)
            return 1.0
        if appliance.id in self._assist_blocked:
            if battery_soc < floor + BATTERY_ASSIST_SOC_HYSTERESIS:
                return 1.0
            self._assist_blocked.discard(appliance.id)
        return 1.0 / (1.0 - max_share / 100.0)

    def _with_assist_note(
        self, reason: str, appliance: ApplianceConfig, battery_soc: float | None,
    ) -> str:
        """Prefix `reason` with why Battery Assist is idle, when it is switched on but not engaged."""
        if (
            not appliance.battery_assist_enabled
            or appliance.battery_assist_max_share <= 0
            or self._battery_assist_factor(appliance, battery_soc) > 1.0
        ):
            return reason
        note = format_battery_assist_paused(
            battery_soc,
            appliance.battery_assist_min_soc,
            appliance.battery_assist_min_soc + BATTERY_ASSIST_SOC_HYSTERESIS,
        )
        return f"{note}: {reason}"

    def _battery_assist_reason(
        self,
        appliance: ApplianceConfig,
        solar_w: float,
        total_w: float,
        battery_soc: float | None,
    ) -> str:
        """Status text for a decision made while Battery Assist is engaged."""
        return format_battery_assist_active(
            min(max(solar_w, 0.0), total_w), total_w,
            battery_soc if battery_soc is not None else 0.0,
            appliance.battery_assist_min_soc,
        )

    # ------------------------------------------------------------------
    # EV charging helpers
    # ------------------------------------------------------------------

    def _asleep(self, appliance: ApplianceConfig, state: ApplianceState) -> bool:
        """A car that is switched on and known to draw nothing; a missing reading proves nothing."""
        return (
            bool(appliance.ev_connected_entity or appliance.ev_charging_entity)
            and state.is_on
            and not (state.ev_charging is None and state.power_unavailable)
            and not self._ev_is_charging(appliance, state)
        )

    def _ev_is_charging(
        self, appliance: ApplianceConfig, state: ApplianceState,
    ) -> bool:
        """Return True when the EV appears to be actively drawing power.

        Two-layer detection:

        1. **Primary** — ``ev_charging_entity`` (e.g.
           ``sensor.tesla_charging``). When configured and available,
           its state is authoritative: ``state.ev_charging`` is True
           only when the car reports ``charging``.

        2. **Fallback** — ``actual_power_entity``. When no charging
           sensor is configured but a real power measurement exists,
           treat the car as not charging when ``current_power`` stays
           below ``DEFAULT_NOT_DRAWING_THRESHOLD_W`` (50W) after a
           grace period. The grace period
           (``NOT_DRAWING_GRACE_SECONDS``, 90s) covers the ramp-up
           window after a charge starts.

           The threshold is deliberately NOT ``completion_power_threshold``:
           that value means "charge session complete" (a car tapering into
           the top of the pack at 150W is still charging and must keep its
           current), whereas the 50W floor only means "the car is asleep /
           not connected" — drawing ~0W. Using the completion threshold here
           would wrongly shed the current of a nearly-full car.

        3. **Unknown** — when neither signal is available, returns
           True (preserve the historical behaviour of adjusting every
           cycle).
        """
        if state.ev_charging is not None:
            return state.ev_charging
        if appliance.actual_power_entity is not None:
            if state.last_state_change is not None:
                elapsed = self._now().timestamp() - state.last_state_change.timestamp()
                if elapsed < NOT_DRAWING_GRACE_SECONDS:
                    return True
            return state.current_power >= DEFAULT_NOT_DRAWING_THRESHOLD_W
        return True

    # ------------------------------------------------------------------
    # Tariff helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_cheap_tariff(tariff: TariffInfo) -> bool:
        """Return True if the current tariff qualifies as cheap."""
        return tariff.current_price <= tariff.cheap_price_threshold

    @staticmethod
    def _is_cheap_for_appliance(tariff: TariffInfo, appliance: ApplianceConfig) -> bool:
        """Return True if the current tariff is cheap for this specific appliance."""
        threshold = (
            appliance.cheap_price_threshold
            if appliance.cheap_price_threshold is not None
            else tariff.cheap_price_threshold
        )
        return tariff.current_price <= threshold

    def _grid_allowed(self, appliance: ApplianceConfig, tariff: TariffInfo) -> bool:
        """Whether this appliance may draw from the grid at the current price.

        Not during force charge, which stops appliances in favour of the battery.
        """
        return appliance.allow_grid_supplement and not self._force_charge and (
            self._is_cheap_for_appliance(tariff, appliance)
            or tariff.current_price < tariff.feed_in_tariff
        )

    def _grid_supported_draws(
        self,
        sorted_appliances: list[ApplianceConfig],
        state_by_id: dict[str, ApplianceState],
        tariff: TariffInfo,
        excess: float,
    ) -> dict[str, float]:
        """Watts each running appliance may take from the grid, lowest priority first.

        Dynamic current: up to the cheap-window target, else the minimum current.
        On/off: its draw. None if the part the sun does not cover is above
        max_grid_power, the same limit as for a start (_grid_limit_allows).
        """
        draws: dict[str, float] = {}
        deficit = max(-excess, 0.0)
        for appliance in reversed(sorted_appliances):
            state = state_by_id.get(appliance.id)
            if (
                state is None or not state.is_on or appliance.override_active
                or not self._grid_allowed(appliance, tariff)
            ):
                continue
            if self._asleep(appliance, state):
                draws[appliance.id] = 0.0  # takes no share, but may stay on
                continue
            _, watts, _ = self._draw(appliance, state)
            least = self._least_watts(appliance)
            share = min(watts, deficit, least)
            if appliance.max_grid_power is not None and share > appliance.max_grid_power:
                continue
            if appliance.dynamic_current and appliance.current_entity:
                watts = min(watts, max(self._grid_target_watts(appliance, tariff), least))
            draws[appliance.id] = watts
            deficit = max(deficit - watts, 0.0)
        return draws

    def _least_watts(self, appliance: ApplianceConfig) -> float:
        """The least it can run at: the minimum current, or its nominal power."""
        if appliance.dynamic_current and appliance.current_entity:
            return appliance.min_current * self.grid_voltage * max(appliance.phases, 1)
        return appliance.nominal_power

    def _grid_limit_allows(self, appliance: ApplianceConfig, solar: float) -> bool:
        """Whether max_grid_power covers what the sun does not, at the least it can run at."""
        return (
            appliance.max_grid_power is None
            or self._least_watts(appliance) - max(solar, 0.0) <= appliance.max_grid_power
        )

    def _grid_target_watts(self, appliance: ApplianceConfig, tariff: TariffInfo) -> float:
        phases = max(appliance.phases, 1)
        amps = self._cheap_window_target_amps(appliance, tariff, phases)
        return (appliance.min_current if amps is None else amps) * self.grid_voltage * phases

    def _grid_shares(self, excess: float) -> dict[str, float]:
        """How much of a deficit each appliance in ``_grid_draws`` accounts for."""
        shares: dict[str, float] = {}
        deficit = max(-excess, 0.0)
        for app_id, watts in self._grid_draws.items():
            shares[app_id] = min(watts, deficit)
            deficit -= shares[app_id]
        return shares

    def _cheap_window_target_amps(
        self,
        appliance: ApplianceConfig,
        tariff: TariffInfo,
        phases: int,
    ) -> float | None:
        """Return the cheap-window target amps for a dynamic-current appliance.

        Returns None when:
        - cheap_grid_target_current is unset, or
        - allow_grid_supplement is False, or
        - the current tariff is not cheap for this appliance.

        The result is computed in three steps:
        (1) raise to at least min_current;
        (2) cap by max_grid_power (when set) and max_current — when max_grid_power
            is tighter than min_current * grid_voltage * phases, this cap can drive
            the result below min_current;
        (3) floor to current_step.
        """
        if appliance.cheap_grid_target_current is None:
            return None
        if not appliance.allow_grid_supplement or self._force_charge:
            return None
        if not self._is_cheap_for_appliance(tariff, appliance):
            return None

        cap_amps = appliance.max_current
        if appliance.max_grid_power is not None:
            cap_amps = min(cap_amps, appliance.max_grid_power / (self.grid_voltage * phases))

        target_amps = max(appliance.cheap_grid_target_current, appliance.min_current)
        target_amps = min(target_amps, cap_amps)
        return _step_floor(target_amps, appliance.current_step)

    # ------------------------------------------------------------------
    # Time window helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_within_time_window(
        current: time,
        start: time | None,
        end: time | None,
    ) -> bool:
        """Check if the current time falls within the operating window.

        Handles four cases:
        - Only start_after set: current >= start_after
        - Only end_before set: current < end_before
        - Both set, same-day window (start < end): start <= current < end
        - Both set, overnight window (start >= end): current >= start OR current < end
        """
        if start is not None and end is not None:
            if start < end:
                # Same-day window, e.g. 08:00 - 18:00
                return start <= current < end
            else:
                # Overnight window, e.g. 22:00 - 06:00
                return current >= start or current < end
        elif start is not None:
            return current >= start
        elif end is not None:
            return current < end
        # Both None — should not be called, but treat as always within window
        return True

    # ------------------------------------------------------------------
    # Phase 2.5: PREEMPT
    # ------------------------------------------------------------------

    def _preempt(
        self,
        decisions: list[ControlDecision],
        sorted_appliances: list[ApplianceConfig],
        state_by_id: dict[str, ApplianceState],
        avg_budget: float,
        instant_budget: float,
    ) -> tuple[float, float]:
        """Phase 2.5: PREEMPT - shed lower-priority appliances to start higher-priority ones.

        After ALLOCATE, some higher-priority appliances may be IDLE due to
        insufficient excess. This phase checks if shedding lower-priority ON
        appliances would free enough power to start them.

        Modifies decisions in-place by replacing entries. Tracks both
        budgets in lockstep: every freed/consumed power delta applied to
        avg_budget is mirrored to instant_budget. Feasibility checks and
        target_amps computation use the budget ALLOCATE used for the
        candidate (its own averaging window when it has one, else
        avg_budget): PREEMPT is a conservative turn-on decision.

        A start through PREEMPT holds to the same rules as ALLOCATE: the
        candidate's start gates are re-checked, and something lower-priority
        must actually be given up for it. A lower-priority appliance that is
        running is turned OFF; one ALLOCATE only decided to start this cycle
        is not running, so it is deferred (IDLE) rather than switched.

        Returns:
            (new_avg_budget, new_instant_budget) — both updated with the
            net effect of all preemptions performed.
        """
        # Build lookup structures
        appliance_by_id: dict[str, ApplianceConfig] = {
            a.id: a for a in sorted_appliances
        }
        decision_index: dict[str, int] = {
            d.appliance_id: i for i, d in enumerate(decisions)
        }

        # Find IDLE decisions that lack excess, on average or right now
        idle_candidates: list[tuple[str, ApplianceConfig]] = []
        for decision in decisions:
            if decision.action != Action.IDLE:
                continue
            if not any(
                text in decision.reason.lower() for text in ("insufficient excess", "waiting for instant excess")
            ):
                continue
            appliance = appliance_by_id.get(decision.appliance_id)
            if appliance is None:
                continue
            idle_candidates.append((decision.appliance_id, appliance))

        # Sort by priority (lowest number = highest priority = process first)
        idle_candidates.sort(key=lambda item: (item[1].priority, item[0]))

        for idle_id, idle_app in idle_candidates:
            # Re-check the start gates ALLOCATE applies (SoC start gate, max
            # activations, time window, EV gates, ...). A gate that blocks
            # the start also means nothing is shed for it.
            idle_state = state_by_id.get(idle_id)
            if idle_state is None:
                continue
            if self._apply_safety_rules(
                idle_app, idle_state,
                decisions=decisions,
                state_by_id=state_by_id,
                battery_soc=self._battery_soc,
            ) is not None:
                continue
            # Its own averaging window lacks readings: ALLOCATE would not start
            # it on the global average, so PREEMPT does not either.
            if idle_id in self._window_short:
                continue
            # It may not be switched on yet: shedding for it would leave both off.
            if self._held_by_interval(idle_app, idle_state):
                continue

            # Same budget ALLOCATE used: the per-appliance window average,
            # carried through the same consumption as avg_budget.
            budget_offset = 0.0
            if idle_id in self._appliance_avg_excess and self._avg_excess is not None:
                budget_offset = self._appliance_avg_excess[idle_id] - self._avg_excess

            # Calculate power_needed to start this appliance
            if idle_app.dynamic_current and idle_app.current_entity:
                phases = max(idle_app.phases, 1)
                dyn_buf = idle_app.on_threshold if idle_app.on_threshold is not None else DEFAULT_DYNAMIC_ON_THRESHOLD
                power_needed = (
                    idle_app.min_current * self.grid_voltage * phases
                    + dyn_buf
                )
            else:
                on_buf = idle_app.on_threshold if idle_app.on_threshold is not None else DEFAULT_ON_THRESHOLD
                power_needed = idle_app.nominal_power + on_buf

            # Add dependency power if dependency is OFF
            dep_power = 0.0
            dep_id: str | None = None
            if idle_app.requires_appliance:
                dep_state = state_by_id.get(idle_app.requires_appliance)
                dep_config = appliance_by_id.get(idle_app.requires_appliance)
                if dep_state and not dep_state.is_on and dep_config:
                    # Also check that the dependency decision is not already ON
                    dep_idx = decision_index.get(idle_app.requires_appliance)
                    if dep_idx is not None:
                        dep_decision = decisions[dep_idx]
                        if dep_decision.action not in (Action.ON, Action.SET_CURRENT):
                            dep_power = dep_config.nominal_power
                            dep_id = idle_app.requires_appliance

            power_needed += dep_power

            # Collect preemptable ON/SET_CURRENT decisions for lower-priority appliances
            preemptable: list[tuple[str, ApplianceConfig, float]] = []
            for decision in decisions:
                if decision.action not in (Action.ON, Action.SET_CURRENT):
                    continue
                app = appliance_by_id.get(decision.appliance_id)
                if app is None:
                    continue
                # Must be strictly lower priority (higher number)
                if app.priority <= idle_app.priority:
                    continue
                # Never preempt the idle candidate's own dependency
                if idle_app.requires_appliance and app.id == idle_app.requires_appliance:
                    continue
                # Never preempt on_only
                if app.on_only:
                    continue
                # Never preempt protected appliances
                if app.protect_from_preemption:
                    continue
                # Never preempt overridden
                if app.override_active:
                    continue
                # Never preempt grid-supplemented
                if "grid supplement" in decision.reason.lower():
                    continue
                # Never preempt dependency-protected (has dependents that are ON)
                if app.id in self._reverse_deps:
                    has_running_dep = any(
                        d.action in (Action.ON, Action.SET_CURRENT)
                        for d in decisions
                        if d.appliance_id in self._reverse_deps[app.id]
                    )
                    if has_running_dep:
                        continue
                # Never preempt appliances with unmet min_daily_runtime
                state = state_by_id.get(app.id)
                if (
                    app.min_daily_runtime is not None
                    and state is not None
                    and state.runtime_today < app.min_daily_runtime
                ):
                    continue

                if state is not None and state.is_on:
                    # Its OFF would be skipped, so it frees nothing this cycle.
                    if self._held_by_interval(app, state):
                        continue
                    # Calculate freed power. With a power sensor, 0 W means a
                    # satisfied thermostat or no reading: count on nothing.
                    # Without one, a car draws what its current is set to.
                    if state.current_power <= 0 and app.actual_power_entity:
                        continue
                    if self._asleep(app, state):
                        continue
                    # ALLOCATE already booked the change of its current
                    freed = self._draw(app, state)[1] + self._allocated_power.get(app.id, 0.0)
                    if freed <= 0:
                        continue
                else:
                    # A start decided this cycle: refund what ALLOCATE reserved.
                    # A start that brings its (off) dependency along is not
                    # displaced: that would leave the dependency switched on.
                    if app.requires_appliance:
                        req_state = state_by_id.get(app.requires_appliance)
                        if req_state is None or not req_state.is_on:
                            continue
                    freed = self._allocated_power.get(app.id, app.nominal_power)
                    if freed <= 0:
                        continue
                preemptable.append((app.id, app, freed))

            # Sort preemptable: highest priority number first (least important first)
            preemptable.sort(key=lambda item: (-item[1].priority, item[0]))

            # Accumulate freed power until we have enough.
            # Feasibility check uses the candidate's ALLOCATE budget and the
            # instant view; otherwise SHED would cancel the start after the
            # lower-priority load was already given up.
            def _start_budget() -> float:
                return min(avg_budget + budget_offset, instant_budget)

            total_freed = 0.0
            to_preempt: list[tuple[str, ApplianceConfig, float]] = []
            for p_id, p_app, freed in preemptable:
                to_preempt.append((p_id, p_app, freed))
                total_freed += freed
                if _start_budget() + total_freed >= power_needed:
                    break

            # Nothing to give up means no preemption: the IDLE
            # "Insufficient excess" decision stands.
            if not to_preempt:
                continue

            # Check if enough power can be freed
            if _start_budget() + total_freed < power_needed:
                continue  # Not enough even with all candidates; skip this idle appliance

            # Execute preemption: a running appliance is turned OFF, a start
            # decided this cycle is deferred. Freed power credits BOTH
            # budgets in lockstep.
            shed_running = False
            for p_id, p_app, freed in to_preempt:
                idx = decision_index[p_id]
                p_state = state_by_id.get(p_id)
                if p_state is not None and p_state.is_on:
                    shed_running = True
                    decisions[idx] = ControlDecision(
                        appliance_id=p_id,
                        action=Action.OFF,
                        target_current=None,
                        reason=f"Preempted for higher-priority {idle_app.name}",
                        overrides_plan=False,
                    )
                else:
                    decisions[idx] = ControlDecision(
                        appliance_id=p_id,
                        action=Action.IDLE,
                        target_current=None,
                        reason=f"Deferred for higher-priority {idle_app.name}",
                        overrides_plan=False,
                    )
                avg_budget += freed
                instant_budget += freed
                _LOGGER.debug(
                    "  Preempt %s (p=%d): freed %.0fW for %s (p=%d)",
                    p_app.name, p_app.priority, freed,
                    idle_app.name, idle_app.priority,
                )

            # Replace idle decision with ON or SET_CURRENT. Target_amps comes
            # from the budget that passed the check above, freed power included.
            idle_idx = decision_index[idle_id]
            if idle_app.dynamic_current and idle_app.current_entity:
                phases = max(idle_app.phases, 1)
                raw_amps = (_start_budget() - dep_power) / (self.grid_voltage * phases)
                target_amps = _step_floor(raw_amps, idle_app.current_step)
                target_amps = max(
                    idle_app.min_current,
                    min(target_amps, idle_app.max_current),
                )
                power_consumed = target_amps * self.grid_voltage * phases
                decisions[idle_idx] = ControlDecision(
                    appliance_id=idle_id,
                    action=Action.SET_CURRENT,
                    target_current=target_amps,
                    reason=f"Preemption: dynamic current at {target_amps:.1f}A ({power_consumed:.0f}W)",
                    overrides_plan=False,
                )
            else:
                power_consumed = idle_app.nominal_power
                decisions[idle_idx] = ControlDecision(
                    appliance_id=idle_id,
                    action=Action.ON,
                    target_current=None,
                    reason=(
                        "Preemption: started after shedding lower-priority appliances"
                        if shed_running
                        else "Preemption: started instead of lower-priority appliances"
                    ),
                    overrides_plan=False,
                )
            avg_budget -= power_consumed
            instant_budget -= power_consumed
            self._allocated_power[idle_id] = power_consumed + dep_power

            # If dependency needs starting, replace its decision too
            if dep_id is not None and dep_id in decision_index:
                dep_idx = decision_index[dep_id]
                decisions[dep_idx] = ControlDecision(
                    appliance_id=dep_id,
                    action=Action.ON,
                    target_current=None,
                    reason=f"Started as dependency for {idle_app.name} (preemption)",
                    overrides_plan=False,
                )
                avg_budget -= dep_power
                instant_budget -= dep_power

            _LOGGER.debug(
                "  Preempt result: %s ON, avg=%.0fW inst=%.0fW",
                idle_app.name, avg_budget, instant_budget,
            )

        return avg_budget, instant_budget

    def _held_by_interval(self, appliance: ApplianceConfig, state: ApplianceState) -> bool:
        """Whether the coordinator would skip switching this appliance now.

        Mirrors the switch_interval / restart_interval check in
        ``PvExcessCoordinator._apply_decisions``, dependencies exempt.
        """
        if state.last_state_change is None or appliance.id in self._reverse_deps:
            return False
        interval = appliance.switch_interval
        if not state.is_on and appliance.restart_interval is not None:
            interval = appliance.restart_interval
        # Timestamps, not a difference of naive times: the clock goes back an hour in autumn
        return self._now().timestamp() - state.last_state_change.timestamp() < interval

    # ------------------------------------------------------------------
    # Phase 3: SHED
    # ------------------------------------------------------------------

    def _shed(
        self,
        decisions: list[ControlDecision],
        sorted_appliances: list[ApplianceConfig],
        state_by_id: dict[str, ApplianceState],
        instant_budget: float,
        force_shed: bool = False,
        avg_excess: float | None = None,
    ) -> float:
        """Phase 3: SHED - turn off or reduce lowest-priority appliances first.

        When instant_budget is below the OFF threshold after allocation,
        shed appliances starting from lowest priority (highest priority number)
        until the power balance is restored.

        Shedding rules:
        - Never shed on_only appliances
        - Never shed manually overridden appliances
        - Never shed grid-supplemented appliances
        - Never shed bypasses_cooldown decisions (deadline must-run)
        - Never shed a dependency while any of its dependents are running
        - Reduce dynamic current before turning off
        - A dynamic-current appliance that is not on is never started by
          shed: its start is cancelled (IDLE)
        - Prefer shedding appliances that have met their min_daily_runtime
        - Stop once instant_budget >= OFF_THRESHOLD (-50W)

        Modifies decisions in-place by replacing entries.

        Returns:
            Updated instant_budget after shedding.
        """
        if instant_budget >= self._off_threshold:
            return instant_budget

        # Sustained grid import → shed-OFFs bypass the switch_interval cooldown so a
        # grid-importing charge is stopped promptly. Keyed off an AVERAGED excess (not
        # instant) so a transient cloud dip does not trigger it. Only the OFF bypasses;
        # turning the appliance back ON still respects switch_interval, so no flapping.
        # The global average spans MAX_HISTORY_SIZE cycles, so recent import is checked
        # per appliance too (see _shed_bypasses_cooldown).
        global_import = (
            avg_excess is not None and avg_excess < -SHED_COOLDOWN_BYPASS_IMPORT_W
        )

        # A car that is switched on but draws nothing frees nothing
        def asleep(appliance: ApplianceConfig) -> bool:
            state = state_by_id.get(appliance.id)
            return state is not None and self._asleep(appliance, state)

        # Build lookup structures
        appliance_by_id: dict[str, ApplianceConfig] = {
            a.id: a for a in sorted_appliances
        }
        decision_index: dict[str, int] = {
            d.appliance_id: i for i, d in enumerate(decisions)
        }

        # Collect shed candidates: ON/SET_CURRENT decisions that can be shed
        candidates: list[tuple[str, ApplianceConfig]] = []
        for decision in decisions:
            if decision.action not in (Action.ON, Action.SET_CURRENT):
                continue
            appliance = appliance_by_id.get(decision.appliance_id)
            if appliance is None:
                continue
            # Never shed on_only appliances
            if appliance.on_only:
                continue
            # Never shed manually overridden appliances
            if appliance.override_active:
                continue
            # Never shed deadline-forced or other cooldown-bypassing decisions
            if decision.bypasses_cooldown:
                continue
            # Skip grid-supplemented appliances (they consume from grid, not solar)
            if "grid supplement" in decision.reason.lower() or appliance.id in self._grid_draws:
                continue
            # Never shed a dependency while any dependent is still running
            if appliance.id in self._reverse_deps:
                has_running_dep = any(
                    d.action in (Action.ON, Action.SET_CURRENT)
                    for d in decisions
                    if d.appliance_id in self._reverse_deps[appliance.id]
                )
                if has_running_dep:
                    continue
            candidates.append((decision.appliance_id, appliance))

        # Sort candidates: lowest priority first (highest number), then
        # prefer shedding appliances that have met their min_daily_runtime
        def shed_sort_key(item: tuple[str, ApplianceConfig]) -> tuple[bool, int, int]:
            app_id, appliance = item
            state = state_by_id.get(app_id)
            # Primary: reverse priority (highest number = shed first)
            priority_key = -appliance.priority
            # Secondary: prefer shedding appliances that have met their minimum
            # met_min = 0 means "shed this first", 1 means "try to keep"
            met_min = 1  # default: hasn't met (protect it)
            if appliance.min_daily_runtime is not None and state is not None:
                if state.runtime_today >= appliance.min_daily_runtime:
                    met_min = 0  # met minimum, OK to shed first
            elif appliance.min_daily_runtime is None:
                met_min = 0  # no minimum requirement, OK to shed
            return (asleep(appliance), priority_key, met_min)

        candidates.sort(key=shed_sort_key)

        # Shed candidates until instant_budget >= 0
        for app_id, appliance in candidates:
            if instant_budget >= self._off_threshold:
                break

            # Hard min_runtime constraint: don't shed if minimum not met
            # (bypassed during force_charge to prioritise battery charging)
            state = state_by_id.get(app_id)
            if (not force_shed
                    and appliance.min_daily_runtime is not None
                    and state is not None
                    and state.runtime_today < appliance.min_daily_runtime):
                _LOGGER.debug(
                    "  Skipping shed of %s: min_runtime not met (%s < %s)",
                    appliance.name, state.runtime_today, appliance.min_daily_runtime,
                )
                continue

            idx = decision_index[app_id]
            current_decision = decisions[idx]

            # For dynamic current appliances: try reducing current first
            if appliance.dynamic_current and not asleep(appliance) and current_decision.action in (Action.ON, Action.SET_CURRENT):
                state = state_by_id.get(app_id)
                if state is not None and not state.is_on:
                    # A stopped car has no current draw to reduce: SET_CURRENT
                    # on an OFF device is a start. Cancel it and give back the
                    # power ALLOCATE/PREEMPT debited for it.
                    instant_budget += self._allocated_power.get(app_id, appliance.nominal_power)
                    decisions[idx] = ControlDecision(
                        appliance_id=app_id,
                        action=Action.IDLE,
                        target_current=None,
                        reason=f"Shed: start cancelled, insufficient excess (priority {appliance.priority})",
                        overrides_plan=False,
                    )
                    continue
                new_decision, power_freed = self._shed_dynamic_current(
                    appliance, state, instant_budget,
                )
                if new_decision is not None:
                    decisions[idx] = new_decision
                    instant_budget += power_freed
                    continue

            # Turn off: free the appliance's actual consumption (or nominal as fallback)
            state = state_by_id.get(app_id)
            if state is not None and not state.is_on:
                # A start decided this cycle: give back what was reserved for it
                freed_power = self._allocated_power.get(app_id, appliance.nominal_power)
            elif asleep(appliance):
                freed_power = max(state.current_power, 0.0)
            elif state is not None and appliance.dynamic_current:
                freed_power = self._draw(appliance, state)[1]
            else:
                freed_power = (state.current_power if state and state.current_power > 0
                               else appliance.nominal_power)
            decisions[idx] = ControlDecision(
                appliance_id=app_id,
                action=Action.OFF,
                target_current=None,
                reason=f"Shed: insufficient excess (priority {appliance.priority})",
                overrides_plan=False,
                bypasses_cooldown=global_import or self._shed_bypasses_cooldown(appliance, state),
            )
            instant_budget += freed_power
            _LOGGER.debug(
                "  Shed %s: freed %.0fW, inst=%.0fW",
                appliance.name, freed_power, instant_budget,
            )

        # A dependency started only for a start cancelled above stays off too
        for dep_id, dependents in self._reverse_deps.items():
            idx, dep_state = decision_index.get(dep_id), state_by_id.get(dep_id)
            if (
                idx is not None and dep_state is not None and not dep_state.is_on
                and decisions[idx].action == Action.ON
                and decisions[idx].reason.startswith(("Started as dependency", "Helper-only:"))
                and not any(
                    decisions[decision_index[i]].action in (Action.ON, Action.SET_CURRENT)
                    or (decisions[decision_index[i]].action == Action.IDLE and state_by_id[i].is_on)
                    for i in dependents if i in decision_index and i in state_by_id
                )
            ):
                decisions[idx] = replace(
                    decisions[idx], action=Action.IDLE,
                    reason="Start cancelled: the appliance that needs it is not starting",
                )

        return instant_budget

    @staticmethod
    def _never_shed(appliance: ApplianceConfig, state: ApplianceState) -> bool:
        """Whether SHED would leave a start of this appliance alone (not for force charge)."""
        return appliance.on_only or (
            appliance.min_daily_runtime is not None and state.runtime_today < appliance.min_daily_runtime
        )

    def _shed_bypasses_cooldown(
        self,
        appliance: ApplianceConfig,
        state: ApplianceState | None,
    ) -> bool:
        """Whether a shed-OFF of this appliance may skip its switch_interval hold.

        - Sustained import: most readings of SHED_COOLDOWN_BYPASS_WINDOW_S, and
          the average of the appliance's own averaging window if it has one.
        - It runs while the battery is clearly below its own
          min_battery_soc_start, the level it was allowed to start at. The
          margin keeps a battery hovering at that level from cycling it.
        """
        own_avg = self._appliance_avg_excess.get(appliance.id)
        if self._sustained_import and (
            own_avg is None or own_avg < -SHED_COOLDOWN_BYPASS_IMPORT_W
        ):
            return True
        return (
            appliance.min_battery_soc_start is not None
            and self._battery_soc is not None
            and state is not None
            and state.is_on
            and self._battery_soc < appliance.min_battery_soc_start - SHED_COOLDOWN_BYPASS_SOC_MARGIN
        )

    def _shed_dynamic_current(
        self,
        appliance: ApplianceConfig,
        state: ApplianceState | None,
        instant_budget: float,
    ) -> tuple[ControlDecision | None, float]:
        """Try to reduce dynamic current on an already-ON appliance.

        Calculates the maximum power we can provide (current consumption + remaining excess)
        and derives a new target amperage. If the new amperage is at least min_current,
        reduce instead of turning off.

        Returns:
            (new_decision, power_freed) or (None, 0) if reduction isn't viable.
        """
        phases = max(appliance.phases, 1)

        # Current consumption: prefer measured power, then amperage-derived, then nominal
        if state is not None and state.current_power > 0:
            current_power = state.current_power
        elif state is not None and state.current_amperage is not None and state.current_amperage > 0:
            current_power = state.current_amperage * self.grid_voltage * phases
        else:
            current_power = appliance.nominal_power

        # Available power = current consumption + instant_budget
        # (instant_budget is negative when committed decisions would draw
        # grid power, so this reduces the available power)
        # Battery Assist: instant_budget is a solar-only deficit; the battery
        # covers part of the car's draw, so the car may shrink by deficit/share.
        assist_factor = self._battery_assist_factor(appliance, self._battery_soc)
        available_power = current_power + (
            instant_budget * assist_factor if assist_factor > 1.0 else instant_budget
        )
        if available_power <= 0:
            return None, 0.0

        raw_amps = available_power / (self.grid_voltage * phases)
        new_amps = _step_floor(raw_amps, appliance.current_step)

        if new_amps < appliance.min_current:
            return None, 0.0

        new_amps = min(new_amps, appliance.max_current)
        new_power = new_amps * self.grid_voltage * phases
        # Only the solar-covered part of the reduction frees solar budget.
        power_freed = (current_power - new_power) / assist_factor

        decision = ControlDecision(
            appliance_id=appliance.id,
            action=Action.SET_CURRENT,
            target_current=new_amps,
            reason=f"Shed: reduced current to {new_amps:.1f}A ({new_power:.0f}W)",
            overrides_plan=False,
        )
        return decision, power_freed

    # ------------------------------------------------------------------
    # Phase 4: BATTERY DISCHARGE PROTECTION
    # ------------------------------------------------------------------

    def _battery_discharge_protection(
        self,
        decisions: list[ControlDecision],
        appliances: list[ApplianceConfig],
        battery_soc: float | None = None,
        min_battery_soc: float | None = None,
        *,
        min_battery_soc_hysteresis: float = 0.0,
        battery_protection_active: bool = False,
        force_charge: bool = False,
        auto_grid_charge_engaged: bool = False,
    ) -> BatteryDischargeAction:
        """Phase 4: Limit battery discharge when battery is at risk or grid is preferred.

        Three independent protections, evaluated in priority order:
        1. SoC-based (safety): When battery_soc < min_battery_soc, shed all
           shedable appliances and prevent all discharge (max_discharge_watts=0).
           Hysteresis: once active (``battery_protection_active``), protection
           is held until SoC climbs back to
           ``min_battery_soc + min_battery_soc_hysteresis``, so big consumers
           don't flap on/off at the exact threshold.
        2. Cheap-tariff / grid-import: When the integration is in any flavour
           of grid-import mode (any per-cycle decision tagged "grid supplement",
           OR manual force_charge switch ON, OR auto-grid-charge engaged), block
           all discharge. No appliance shedding — we want loads to run on cheap
           grid, not be turned off.
        3. Big-consumer-based: If any big consumer is actively ON (or SET_CURRENT),
           set the battery max discharge to the lowest battery_max_discharge_override
           among active big consumers.

        SoC-based protection takes priority. Cheap-tariff overrules big-consumer
        because 0 is the most restrictive value.
        """
        appliance_by_id: dict[str, ApplianceConfig] = {
            a.id: a for a in appliances
        }

        # --- SoC-based protection ---
        # Effective shed threshold with re-enable hysteresis: when protection
        # is already active we require SoC to recover to
        # min_battery_soc + hysteresis before releasing; otherwise we shed at
        # the bare minimum. This breaks the oscillation where an EV charger
        # drains the battery just below the minimum, gets shed, the battery
        # recovers to exactly the minimum, the charger is re-allowed, and the
        # cycle repeats — leaving the car commanded on but never settling.
        if (
            battery_soc is not None
            and min_battery_soc is not None
        ):
            shed_threshold = min_battery_soc
            if battery_protection_active and min_battery_soc_hysteresis > 0:
                shed_threshold = min_battery_soc + min_battery_soc_hysteresis
            soc_triggers_protection = battery_soc < shed_threshold
            soc_text = f"{battery_soc:.1f}%"
        else:
            # A sensor dropout does not lift a protection that is already active.
            soc_triggers_protection = (
                battery_protection_active
                and min_battery_soc is not None
                and self._battery_soc_configured
            )
            shed_threshold = min_battery_soc
            soc_text = "unavailable, last known"

        if soc_triggers_protection:
            _LOGGER.info(
                "Battery SoC %s is below %s %.1f%% — shedding appliances "
                "and blocking discharge",
                soc_text,
                "re-enable threshold" if battery_protection_active and min_battery_soc_hysteresis > 0 else "minimum",
                shed_threshold,
            )
            # Shed all non-on_only, non-overridden appliances.
            # Shed big consumers first, then standard appliances.
            # ControlDecision is frozen, so we replace entries in the list.

            # Pass 1: shed big consumers
            for i, decision in enumerate(decisions):
                if decision.action not in (Action.ON, Action.SET_CURRENT):
                    continue
                appliance = appliance_by_id.get(decision.appliance_id)
                if appliance is None:
                    continue
                if appliance.on_only:
                    continue
                if appliance.override_active:
                    continue
                if not appliance.is_big_consumer:
                    continue
                decisions[i] = ControlDecision(
                    appliance_id=decision.appliance_id,
                    action=Action.OFF,
                    target_current=None,
                    reason=(
                        f"Battery SoC protection: {soc_text} < "
                        f"{min_battery_soc:.1f}% (big consumer shed)"
                    ),
                    overrides_plan=False,
                    bypasses_cooldown=True,
                )

            # Pass 2: shed remaining standard appliances
            for i, decision in enumerate(decisions):
                if decision.action not in (Action.ON, Action.SET_CURRENT):
                    continue
                appliance = appliance_by_id.get(decision.appliance_id)
                if appliance is None:
                    continue
                if appliance.on_only:
                    continue
                if appliance.override_active:
                    continue
                decisions[i] = ControlDecision(
                    appliance_id=decision.appliance_id,
                    action=Action.OFF,
                    target_current=None,
                    reason=(
                        f"Battery SoC protection: {soc_text} < "
                        f"{min_battery_soc:.1f}% (appliance shed)"
                    ),
                    overrides_plan=False,
                    bypasses_cooldown=True,
                )

            return BatteryDischargeAction(
                should_limit=True,
                max_discharge_watts=0,
                soc_protection_active=True,
            )

        # --- Cheap-tariff / grid-import discharge block ---
        # Block all discharge when the integration is in any "grid-import mode":
        # (a) any per-cycle decision tagged "grid supplement" (cheap-window
        #     override OR opportunity-cost path produce this tag);
        # (b) the manual force_charge switch is ON;
        # (c) the auto-grid-charge state machine is engaged.
        # Returns immediately with max_discharge_watts=0; this naturally overrules
        # any big-consumer override (since 0 is the smallest possible value).
        # Does NOT shed appliances — loads should run on cheap grid.
        grid_supplement_decisions = [
            d for d in decisions
            if d.action in (Action.ON, Action.SET_CURRENT)
            and "grid supplement" in d.reason.lower()
        ]
        if grid_supplement_decisions or force_charge or auto_grid_charge_engaged:
            if grid_supplement_decisions:
                names = [
                    appliance_by_id[d.appliance_id].name
                    for d in grid_supplement_decisions
                    if d.appliance_id in appliance_by_id
                ]
                _LOGGER.info(
                    "Battery discharge blocked: grid-supplemented appliances active (%s)",
                    ", ".join(names) if names else "?",
                )
            elif force_charge:
                _LOGGER.info(
                    "Battery discharge blocked: manual force_charge switch ON",
                )
            else:
                _LOGGER.info(
                    "Battery discharge blocked: auto-grid-charge engaged",
                )
            return BatteryDischargeAction(
                should_limit=True,
                max_discharge_watts=0,
            )

        # --- Big-consumer-based discharge rate limiting ---
        # Find active big consumers and their discharge overrides
        active_overrides: list[float] = []
        for decision in decisions:
            if decision.action not in (Action.ON, Action.SET_CURRENT):
                continue
            appliance = appliance_by_id.get(decision.appliance_id)
            if appliance is None:
                continue
            if not appliance.is_big_consumer:
                continue
            if appliance.battery_max_discharge_override is not None:
                active_overrides.append(appliance.battery_max_discharge_override)
            else:
                _LOGGER.warning(
                    "Big consumer '%s' is active but has no battery_max_discharge_override "
                    "configured — battery discharge protection has no effect for this appliance",
                    appliance.name,
                )

        if active_overrides:
            limit_watts = min(active_overrides)
            consumer_names = [
                appliance_by_id[d.appliance_id].name
                for d in decisions
                if d.action in (Action.ON, Action.SET_CURRENT)
                and appliance_by_id.get(d.appliance_id) is not None
                and appliance_by_id[d.appliance_id].is_big_consumer
            ]
            _LOGGER.debug(
                "  Battery protection: limiting discharge to %.0fW (active big consumers: %s)",
                limit_watts, ", ".join(consumer_names),
            )
            return BatteryDischargeAction(
                should_limit=True,
                max_discharge_watts=limit_watts,
            )

        return BatteryDischargeAction(should_limit=False)


def _format_staying_on_standard(
    *,
    current_power: float,
    off_threshold: float,
    instant_budget: float,
) -> str:
    """Reason string for a non-dynamic appliance that stays on.

    Note: ``instant_budget`` at this call site has already been decremented
    by allocations to higher-priority appliances earlier in the cycle, so
    it is NOT identical to the system-wide "Excess Power" sensor. This is
    a decision-local instantaneous view — exactly the value Phase 3 SHED
    reads, so "(current: ±NNNW)" is the physically meaningful shed
    proximity indicator.
    """
    threshold_sign = "-" if off_threshold < 0 else "+"
    remaining_sign = "-" if instant_budget < 0 else "+"
    text = (
        f"Staying on ({current_power:.0f}W drawn) - "
        f"shed at {threshold_sign}{abs(off_threshold):.0f}W "
        f"(current: {remaining_sign}{abs(instant_budget):.0f}W)"
    )
    # Match SHED's strict less-than condition exactly (see _shed at the
    # `instant_budget < self._off_threshold` check). Using <= would
    # produce a one-tick boundary inconsistency where the suffix fires
    # but SHED does not. Note: in the public optimize() flow this branch
    # is effectively unreachable because any condition that satisfies
    # it also triggers SHED, which then overwrites the staying-on
    # decision. The suffix is preserved here as a defensive marker for
    # direct unit tests of this helper and any future code path that
    # might consume this reason string before SHED runs.
    if instant_budget < off_threshold:
        text += " (shed imminent)"
    return text


def _format_staying_on_dynamic(
    *,
    current_amperage: float | None,
    current_power: float,
    off_threshold: float,
    instant_budget: float,
) -> str:
    """Reason string for a dynamic current appliance that stays on.

    Falls back to the standard format when amperage is unknown.
    """
    if current_amperage is None:
        return _format_staying_on_standard(
            current_power=current_power,
            off_threshold=off_threshold,
            instant_budget=instant_budget,
        )
    threshold_sign = "-" if off_threshold < 0 else "+"
    remaining_sign = "-" if instant_budget < 0 else "+"
    text = (
        f"Staying on at {current_amperage:.1f}A ({current_power:.0f}W drawn) - "
        f"shed at {threshold_sign}{abs(off_threshold):.0f}W "
        f"(current: {remaining_sign}{abs(instant_budget):.0f}W)"
    )
    # Match SHED's strict less-than condition exactly (see _shed at the
    # `instant_budget < self._off_threshold` check). Using <= would
    # produce a one-tick boundary inconsistency where the suffix fires
    # but SHED does not. Note: in the public optimize() flow this branch
    # is effectively unreachable because any condition that satisfies
    # it also triggers SHED, which then overwrites the staying-on
    # decision. The suffix is preserved here as a defensive marker for
    # direct unit tests of this helper and any future code path that
    # might consume this reason string before SHED runs.
    if instant_budget < off_threshold:
        text += " (shed imminent)"
    return text
