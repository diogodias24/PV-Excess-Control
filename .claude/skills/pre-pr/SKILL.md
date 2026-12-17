---
name: pre-pr
description: Check the branch before a PR - tests on both HA versions, texts, docs, version and privacy
---

Check this branch against `origin/fork-changes`. Report problems; do not commit, push or open a PR.

1. Run `git fetch origin fork-changes`, then read `git diff origin/fork-changes` and `git status --short`.
2. Run the tests on both stacks, current and oldest supported HA (commands in `.claude/rules/project.md`).
3. Check:
   - `strings.json` and `translations/en.json` are identical;
   - `README.md` and `README.de.md` have matching changes, and new behaviour is in "Fork changes" and `docs/`;
   - `version` in `manifest.json` is bumped if the integration's behaviour changed;
   - `homeassistant` minimums in `manifest.json` and `hacs.json` agree;
   - `python3 .claude/hooks/privacy.py --diff origin/fork-changes` finds nothing. It only knows patterns, so also look for names, addresses and routines that identify the household.
4. Run these agents in parallel, each on this branch's diff:
   - `commit-reviewer`: always;
   - `code-reviewer`: if Python code in `custom_components` changed;
   - `control-logic-reviewer`: if `optimizer.py`, `planner.py`, `coordinator.py` or a `trip_*.py` file changed;
   - `qa-perspective`: if behaviour the user can see changed.

Merge duplicate findings. Report the test result per stack, then what must be fixed, then what is optional. $ARGUMENTS
