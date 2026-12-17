---
name: utility-review
description: Review helper and utility functions in this integration for duplicates, reinvented standard library or Home Assistant helpers, dead code, wrong location and unclear contracts. Use when asked for a utility or helper review, or when a change adds a module-level function, parser, converter or formatter.
---

# Utility review

Scope: helpers in the files or diff you were given, otherwise `git diff origin/fork-changes`. Report; do not refactor unless asked. Security is covered by `python-security-review`.

## 1. List what exists
- All helpers: `grep -nE '^(async )?def ' custom_components/pv_excess_control/*.py`
- Unused code: `uvx -q vulture custom_components/pv_excess_control --min-confidence 80`. Ignore `kwargs` in HA method signatures. Lower confidence mostly reports HA callbacks.

## 2. Check each helper
1. **Duplicate:** does another one do the same job? Compare the edge cases, not just the names. Known overlap: `_normalise_power` is in both `controller.py` and `coordinator.py`, and there are several string-to-float parsers (`forecast.py`, `energy.py`, `trip_inputs.py`, `coordinator.py`).
2. **Already provided:** by the standard library or Home Assistant (`homeassistant.util.dt`, `homeassistant.util.unit_conversion`)? Pure modules may only use the standard library. Check that an HA helper exists in 2025.8.
3. **Needed:** one caller and one line means inline it. No caller means delete it.
4. **Contract:** what it returns for `None`, `unavailable`, `nan` and wrong units is clear from its name, types or docstring. Returning 0 for "unknown" is a bug here, not a style choice.
5. **Safe to call twice:** no mutable default arguments, no hidden module state, no `except` that swallows the real error.
6. **Location:** used by one module, keep it there. Shared and free of HA imports, put it in `helpers.py`.
7. **Tested:** parsing, rounding and conversion have a direct test with edge cases.

## 3. Weigh it
This is a fork: each refactor of upstream code makes the next merge harder. Use `git log --format='%h %an' -S'def name(' -- <file>` to see where a helper came from. Recommend changing upstream helpers only for a bug, or when the two copies behave differently.

## 4. Report
For each finding: `file:line`, what to delete, merge or fix, what replaces it, the callers affected, and whether behaviour changes. Bugs first, then duplicates, then tidying.
