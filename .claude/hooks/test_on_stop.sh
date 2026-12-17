#!/bin/bash
# Stop hook: run the tests when uncommitted changes in the integration or tests differ from the last run.
# Each state is tested once, so a failure is reported once and cannot loop.
# Set SKIP_STOP_TESTS=1 where memory is short, and run the tests by hand.
[ -n "$SKIP_STOP_TESTS" ] && exit 0
cd "$CLAUDE_PROJECT_DIR" || exit 0
paths=(custom_components tests)

[ -z "$(git status --porcelain -- "${paths[@]}")" ] && exit 0

state=$({ git diff HEAD -- "${paths[@]}"
          git ls-files -z -o --exclude-standard -- "${paths[@]}" | xargs -0 shasum; } | shasum)
stamp=.pytest_cache/claude-last-state
[ "$state" = "$(cat "$stamp" 2>/dev/null)" ] && exit 0

if [ ! -x .venv/bin/python ]; then
  echo "Tests not run: no .venv (setup is in .claude/rules/project.md)" >&2
  exit 1
fi

out=$(.venv/bin/python -m pytest tests -q --tb=short 2>&1)
status=$?
mkdir -p .pytest_cache && echo "$state" > "$stamp"
[ $status -eq 0 ] && exit 0
echo "Tests fail with the current changes. Fix them, or tell the user why they fail:" >&2
tail -40 <<< "$out" >&2
exit 2
