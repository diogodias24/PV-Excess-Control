# ADR 0003: Persist the daily runtime, energy and activation counters

- Status: accepted and in use.
- Scope: `custom_components/pv_excess_control/` only: new `daily_counters.py` (pure), `coordinator.py`, `__init__.py`. Tests in `tests/test_daily_counters.py`.

## Context
`runtime_today`, `energy_today` and `activations_today` lived only in memory (`appliance_states`, `_activations_today`). Any HA restart or integration reload set them to zero. For example, a pool pump had run 3.4 h, a restart in the afternoon zeroed it, and an hour later the optimizer's min-daily-runtime "deadline must-run" fired on battery power because it believed the pump had not run at all.

The same zeroing also hurts the other limits: `max_daily_runtime` counts from 0 again (a capped appliance may run again), and `max_daily_activations` counts from 0 again.

## Decision
Store the three counters per appliance, with the local date they belong to, in a Home Assistant `Store` (`.storage/pv_excess_control.<entry_id>.daily_counters`, version 1):

```json
{"date": "2026-01-05", "appliances": {"<subentry_id>": {"runtime_seconds": 12240.0, "energy_kwh": 3.4, "activations": 2}}}
```

- **Restore** (`_async_setup`, before the first refresh): used only if the stored date equals today's date in the HA time zone. A different date, a missing store, an unreadable store or a malformed payload gives zeros. Ids that are no longer appliance subentries are dropped, and a malformed entry only drops itself. Runtime is capped at 24 h.
- **Save**: debounced `async_delay_save` (60 s), armed from the controller cycle only when the values changed and no write is pending, so a hard crash loses at most about 90 s. Written at once on unload (this covers reloads) and on `EVENT_HOMEASSISTANT_STOP`.
- **Midnight**: `reset_daily()` sets the counters' date to the new day and schedules a save, so the store is overwritten with zeros. If HA is down at midnight, the date check on restore does the reset.
- **Reload rule**: the data is not in `config_entry.data`, so saving never calls `async_update_entry` and never triggers the reload logic in `_async_update_listener`. `_RUNTIME_STATE_KEYS` is unchanged on purpose. A test asserts no entry update.
- **Pure core**: serialising and validating lives in `daily_counters.py` (no HA imports). This decision needed no change in `optimizer.py` or `planner.py`; the optimizer already behaves correctly when handed the right `runtime_today`.

## Audit of the other in-memory state
Question for each: does it change min/max runtime, activations or a deadline decision?

| State | Read by | Restored? | Why |
|---|---|---|---|
| `appliance_states[].runtime_today` / `energy_today` | min/max runtime, deadline must-run, shed order, preemption guard | **Yes** | The bug. |
| `_activations_today` | `max_daily_activations` | **Yes** | Would let a capped appliance start again. |
| `_previous_is_on` | off-to-on detection for activations | No, by design | Stale after a restart. Empty on the first cycle means "no transition seen", so an appliance that is already ON is not counted a second time. Cost: a switch-on that happened while HA was down is not counted. |
| `_last_state_change` (and `ApplianceState.last_state_change`) | switch / restart interval before an on or off is applied | No, accepted | Does not change counters. ON appliances are seeded with "now" on the first cycle (a full interval before shedding, the safe side). An OFF appliance has no cooldown after a restart; HA downtime is normally longer than the 5 to 15 min intervals. |
| `_last_applied_current`, `_last_current_change_ts` | dynamic-current dedup and change throttle | No, accepted | Not read by runtime or deadline logic. At worst one redundant current write right after a restart. |
| `appliance_enabled`, `appliance_overrides`, battery-assist set, `control_enabled`, `force_charge`, `battery_strategy`, `_grid_charge_engaged` | gating | Already persisted | Kept in `config_entry.data` (the `_RUNTIME_STATE_KEYS` mechanism). |
| `appliance_priorities`, min/max runtime overrides | allocation, limits | Already persisted | Written back to the subentry by the number entities. |
| `_battery_soc_protection_active` | SoC hysteresis band | No, accepted | Resets to inactive and trips again on the first low reading. Does not touch counters. |
| `AnalyticsTracker` daily totals (savings, self-consumption, per-appliance stats) | sensors and the daily summary only | No, accepted | Display only, no control decision reads them. They still restart at 0 mid-day after a restart. A follow-up could store them the same way. |
| `current_plan` (planner) | plan influence | No, accepted | Rebuilt by the first planner run (15 min); the plan is a guide, and the planner keeps no counters. |
| `power_history` | averaging | No, accepted | Refilled during the 120 s startup grace period. |
| `_last_discharge_limit` | redundant-call guard | Seeded from the entity | Already handled. |

## Consequences
- A restart or reload mid-day no longer changes what the optimizer thinks an appliance has done today.
- Runtime accrued while HA is down is not counted (nothing is observed). That is the conservative side for `max_daily_runtime` and the optimistic side for `min_daily_runtime`; the same as a sensor outage today.
- Rollback: remove the three call sites; the `.storage` file is harmless and can be deleted.
