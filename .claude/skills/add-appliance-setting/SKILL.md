---
name: add-appliance-setting
description: Checklist for adding, renaming or removing a per-appliance setting in pv_excess_control, from constant and config form through coordinator, optimizer, entity, texts, tests and docs. Use when a change adds a new appliance option, threshold, interval, toggle, or number/switch entity, or when a setting saves but has no effect or cannot be cleared.
---

# Add a per-appliance setting

Worked example to copy: `grep -rniE 'min.battery.soc.(to.)?start' custom_components tests docs README.md`. It touches every place below.

1. **`const.py`**: `CONF_X`, plus `DEFAULT_X` if it has one.
2. **`models.py`**: field on `ApplianceConfig` with a default that keeps today's behaviour. Fields with defaults go after those without.
3. **`config_flow.py`**: add it to the right `_appliance_*_schema`. For an optional field:
   - use `description={"suggested_value": ...}`, not `default=`, or the user cannot empty it;
   - add the key to the "Clean optional ... keys" list in **both** the add and the reconfigure step, or an emptied field keeps its old value.
4. **`coordinator.py`**: `ApplianceConfig(` is built in **two** places, `_get_appliance_configs` and the single-appliance builder further down. Set the field in both.
5. **`optimizer.py` / `planner.py`**: use the field. Check each path it should affect: start gate, running, shed, preemption, safety-only, manual override, cheap tariff.
6. **`strings.json`**: label under `data` and help under `data_description`, in **both** the add and the reconfigure step.
7. **Tests**: unset behaves as before; at, just below and just above the limit; value unavailable; the form saves it and clears it.
8. **Docs**: `docs/configuration/adding-appliances.md`, the feature page, and "Fork changes" in both READMEs.

## Only if it must change without a reload (number or switch entity)
- Entity in `number.py` or `switch.py`, written to the subentry. Copy `ApplianceMinBatterySocStartNumber`, and create it in `async_setup_entry`.
- Runtime dict created in `PvExcessCoordinator.__init__` and filled in `seed_runtime_settings`, which also runs after every form edit. Seed only when the key exists and drop it when it is gone. A missing key means "use the subentry"; `None` means "off".
- A value that is not on the form must survive a form save: see the Battery Assist keys in `async_step_reconfigure_constraints`.
- Read it through one helper used by both `ApplianceConfig` builders.
- Add the dict to the stale-id cleanup at the end of `_get_appliance_configs`.
- Add the attribute to both test factories (see `tests/test_factory_drift.py`).

Finish with the full test suite. For logic changes, also run the `control-logic-reviewer` agent.
