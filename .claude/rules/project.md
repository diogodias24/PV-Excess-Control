# PV Excess Control (fork)

Home Assistant custom integration (Python, async, config flow + subentries). Fork of InventoCasa/PV-Excess-Control; the fork's main branch is `fork-changes`, `main` mirrors upstream.

## Run
- Set up: `uv venv --python 3.14 .venv && uv pip install --python .venv/bin/python -r requirements_test.txt`
- Once per clone: `ln -s ../../.claude/hooks/privacy.py .git/hooks/commit-msg`, and your own words to block (names, street), one per line, in `.claude/private-terms.txt`. Git ignores that file: never commit it.
- Test: `.venv/bin/python -m pytest tests -q --tb=short` (about 15 s; the system `python3` has no Home Assistant)
- Oldest supported HA (2025.8, Python 3.13), also run by CI:
  `uv run --isolated --no-project --python 3.13 --with-requirements requirements-ci/ha-minimum.txt python -m pytest tests -q --tb=short`
- No linter runs in CI. Do not reformat or lint-fix code you are not changing: it makes upstream merges harder.

## Searching
- Use Grep, Glob, `git grep` or `git ls-files`. Plain `grep -r` or `find` from the root also walks `.venv` (over 600 MB).
- Open `.venv` only by exact path, to check a Home Assistant API in `.venv/lib/python3.14/site-packages/homeassistant/`.

## Flow
`coordinator.py` runs each cycle: `_collect_power_state` reads sensors into `PowerState` -> `optimizer.py` returns decisions, run again without starts that do not fit under the grid import limit (`_optimize_until_starts_fit`) -> `_apply_safety_brake` -> `_apply_decisions`. `controller.py` is upstream code that only tests use: a change there has no effect. `planner.py` builds the 24 h plan every 15 min. Trip planner: `trip_coordinator.py` is the HA side; `trip_planner.py`, `trip_inputs.py` and `trip_places.py` are pure.

## Conventions
- `README.md` and `README.de.md` change together. A new fork behaviour gets a bullet in "Fork changes" in both.
- A decision with rejected alternatives gets an ADR in `docs/adr/`.
- The repo is public: no tokens, IP addresses, home coordinates, names or calendar contents in code, tests, docs or commit messages. `.claude/hooks/privacy.py` blocks known patterns in edits and commits. Never bypass it (`privacy: allow`, writing through the shell) without the user's OK, and never repeat a credential you come across.
- PRs go to this fork, never upstream by accident: `gh pr create --repo diogodias24/PV-Excess-Control --base fork-changes`.
- `.claude/hooks/guard_bash.py` blocks `git reset --hard`, `git clean -x`, force pushes to main branches, `rm -r` of key folders, `--no-verify` and PRs without `--repo`. If it blocks something that is needed, ask the user to run it.
- After changing a hook or the simulator: `.venv/bin/python -m pytest .claude`
