"""PreToolUse hook on Bash: stop commands that destroy work or publish to the wrong place.

Only blocks, never approves. The user can still run a blocked command in a terminal.
"""
import json
import re
import sys

START = r"(?:^|[;&|(\n]|\bsudo )\s*"  # where a command can begin
GIT = START + r"git(?: -[cC] \S+)* "
ARGS = r"[^;&|\n]*"
PROTECTED = r"(?:main|fork-changes)"
TARGET = r"""["']?(?:/|~/?|\$\{?HOME\}?/?|\.{1,2}/?|\*|/\*|~/\*|(?:\S*/)?\.(?:git|claude)/?)["']?"""

RULES = [
    (START + r"rm (?=" + ARGS + r"(?:-\w*[rR]|--recursive))(?:" + ARGS + r"\s)?" + TARGET + r"(?=\s|$|[;&|)])",
     "this deletes the disk, home, project, .git or .claude folder"),
    (START + r"git clean\b" + ARGS + r"\s-\w*[xX]", "git clean -x also deletes .venv and ignored files such as .claude/private-terms.txt, which have no copy in git"),
    (GIT + r"push\b(?=" + ARGS + r"\s(?:--force\S*|-\w*f\w*|--delete|-d|\+\S+|:\S+))" + ARGS + r"[\s:+/]" + PROTECTED + r"(?=\s|$|[;&|)])",
     "force push or delete of a main branch"),
    (GIT + r"push(?=" + ARGS + r"\s(?:--force\S*|-f)(?:\s|$))(?:\s+-\S+)*(?:\s+[\w.-]+)?(?:\s+-\S+)*\s*(?:$|[;&|\n)])",
     "force push without naming the branch"),
    (GIT + r"reset\b(?=" + ARGS + r"\s--hard\b)", "this throws away uncommitted changes, and maybe commits"),
    (GIT + r"(?:commit|push)\b" + ARGS + r"\s--no-verify\b", "--no-verify skips the privacy check"),
    (START + r"gh pr create\b(?!" + ARGS + r"(?:--repo|-R)[ =]diogodias24/)",
     "without `--repo diogodias24/PV-Excess-Control` the PR may go to the upstream project"),
]


def check(command: str) -> str | None:
    """Return why the command is blocked, or None."""
    command = re.sub(r"\\\n", " ", command)
    command = re.sub(r"[ \t]+", " ", command)
    return next((reason for pattern, reason in RULES if re.search(pattern, command)), None)


if __name__ == "__main__":
    reason = check(json.load(sys.stdin).get("tool_input", {}).get("command", ""))
    if reason:
        print(f"Blocked: {reason}. Do not work around this; if it is really needed, ask the user to run it.", file=sys.stderr)
        sys.exit(2)
