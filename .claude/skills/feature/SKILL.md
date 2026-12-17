---
name: feature
description: Build a feature or fix a bug test-first - agree acceptance criteria, failing test, implement, verify each criterion, review
argument-hint: "<what to build or fix>"
disable-model-invocation: true
---

# Feature: $ARGUMENTS

Nothing given: ask what to build. Do not commit, push or deploy at any point.

## 1. Understand
- Read the code involved, its callers, and any ADR in `docs/adr/` on the topic.
- Check whether a setting already does this. If so, say so and stop.
- A bug: reproduce it first. The cause may be outside the place that was reported.

## 2. Agree the goal
Show, briefly:
- 2 to 6 acceptance criteria as Given / When / Then with real numbers. Include one for a missing or unavailable sensor, and one for "option unset: behaves as today" if an option is added;
- the files to change, and anything left out on purpose.

Wait for the user's OK when behaviour of real appliances changes or there is a real choice. A clear bug fix needs no wait.

## 3. Build, one criterion at a time
1. Write the test. Run it and see it fail for the expected reason, not an import or syntax error.
2. Write the least code that makes it pass.
3. Run the related test file.

A new appliance setting: follow the `add-appliance-setting` skill. Never change an existing assertion without telling the user.

## 4. Finish
1. Update texts, docs and both READMEs if the user can see the change.
2. Run the full suite. If decision logic changed, use the `simulate-decisions` skill against the version before the change.
3. Run `qa-perspective` with the acceptance criteria. If decision logic changed, also run `control-logic-reviewer`. Fix what is real, with a test.
4. Report each criterion with the test that proves it, what was left out, and what to watch at home. Suggest `/pre-pr` next.
