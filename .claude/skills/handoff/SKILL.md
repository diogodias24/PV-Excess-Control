---
name: handoff
description: Save where the work stopped for the next session, or pick it up again with "resume"
argument-hint: "[resume | note]"
disable-model-invocation: true
---

# Handoff: $ARGUMENTS

The note is `.claude/handoff.md`: one file, overwritten each time, never committed.

**If the argument is `resume`:** read the note, then compare it with `git status` and `git log --oneline -5`. Say what still holds and what changed since, then propose the next step. Change nothing yet. No note: say so.

**Otherwise** write the note, in at most 40 lines:

```markdown
# Handoff (date, time, branch, last commit)
## Goal
## Done            what, and how it was checked
## Not finished    file or test, and where it stopped
## Next step       one concrete action
## Decisions       what the user decided, and why
## Open questions  what only the user can answer
## Watch out       traps and things already tried that did not work
```

Take facts from `git status`, `git diff --stat` and the last test run, not from memory. Say which tests ran and their result. Include the user's note if one was given. Leave out credentials and personal data.
