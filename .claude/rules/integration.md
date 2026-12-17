---
paths:
  - "custom_components/pv_excess_control/**"
---

# Integration code

- **Pure modules** must not import `homeassistant`: `optimizer`, `planner`, `models`, `const`, `energy`, `forecast`, `analytics`, `helpers`, `status_formatter`, `daily_counters`, `trip_planner`, `trip_inputs`, `trip_places`. Pass values in; keep HA access in the coordinator and entities.
- **Must work on HA 2025.8 and current.** Look up HA APIs before using one that is new to this repo.
- **Unavailable is not zero.** `_parse_sensor_float` in `coordinator.py` returns `None` for a missing reading: never turn that into 0 (`or 0.0`) where it affects a decision. Nothing may start while battery SoC or excess is unknown.
- **Units:** power is W inside the integration. Pass `power=True` when reading power sensors, which may report kW.
- **Time:** averaging windows are seconds; convert with the configured controller interval, never an assumed 30 s. `power_history` may hold more than the global average uses: slice `[-MAX_HISTORY_SIZE:]`. Daily resets use the HA time zone.
- **Reloads:** writing `config_entry.data` reloads the integration unless the key is in `_RUNTIME_STATE_KEYS` (`__init__.py`). A reload pauses control for about 2 minutes, so a new runtime key goes in that set. Subentry data writes do not reload: the update listener calls `seed_runtime_settings` so form edits still take effect.
- **Text:** edit `strings.json` only. A hook copies it to `translations/en.json`; the two are identical.
- Every on, off or current change needs a reason string a user can understand: it is shown in the status sensor.
- Adding or changing a per-appliance setting: use the `add-appliance-setting` skill.
