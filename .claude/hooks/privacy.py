#!/usr/bin/env python3
"""Stop credentials and personal data from entering this public repository.

Runs as:
  Claude hook   JSON on stdin: prompts (credentials only) and file edits
  git hook      .git/hooks/commit-msg links here: staged lines, message, committer email
  by hand       privacy.py --diff origin/fork-changes

Reports the kind and line, never the value. A line containing "privacy: allow" is skipped.
Own words to block (names, street, plate): one per line in .claude/private-terms.txt, gitignored.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TERMS = ROOT / ".claude" / "private-terms.txt"
ALLOW = "privacy: allow"

CREDENTIALS = {
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY",
    "access token (JWT, e.g. Home Assistant)": r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}",
    "provider token": r"\b(?:gh[pousr]_\w{30,}|github_pat_\w{30,}|sk-[\w-]{20,}|AKIA[A-Z0-9]{16}|AIza[\w-]{30,}|xox[abprs]-[\w-]{10,})",
    "password in a URL": r"://[^\s/:@]+:[^\s/@{<$]+@",
    "password or key value": r"(?i)(?:password|passwd|secret|api_?key|access_?token|auth_?token)[\"']?\s*[:=]\s*[\"'](?![<{$])[^\s\"']{8,}[\"']",
}
CREDENTIAL_FILE = r"(?i)(?:^|/)(?:\.env(?:\.(?!example$|sample$)[^/]+)?|secrets\.yaml|\.netrc|credentials\.json|id_(?:rsa|dsa|ecdsa|ed25519)|[^/]+\.(?:pem|p12|pfx|key))$"
CONFIG_FILE = r"(?i)\.(?:ya?ml|toml|ini|cfg|conf|env)$"
# Only in config files: in code, `password = new_password` is not a secret. `!secret x` and `${X}` are references.
UNQUOTED = {"unquoted password or key value": r"(?i)\b\w*(?:password|passwd|secret|api_?key|token)\s*[:=]\s*(?![!${<\"'\s])[^\s#\"']{8,}\s*(?:#|$)"}
PERSONAL = {
    "email address": r"(?i)\b(?!noreply@|no-reply@|git@)[\w.%+-]+@(?!example\.|users\.noreply\.github\.com)[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}\b",
    # 127.*, 0.0.0.0 and the documentation ranges are fine.
    "IP address": r"(?<![\w.])(?!127\.|0\.0\.0\.0|192\.0\.2\.|198\.51\.100\.|203\.0\.113\.)(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\w.])",
    "MAC address": r"(?i)\b[0-9a-f]{2}([:-])(?:[0-9a-f]{2}\1){4}[0-9a-f]{2}\b",
    "Tesla VIN": r"\b(?:5YJ|7SA|LRW|XP7)[A-HJ-NPR-Z0-9]{14}\b",
    # ponytail: needs 4 decimals not ending in 0, so round test values like 10.2000 pass; so do 1 in 5 real pairs
    "exact coordinates": r"(?<![\d.])-?\d{1,2}\.\d{3,}[1-9]\s*,\s*-?\d{1,3}\.\d{3,}[1-9](?!\d)",
}


def find(text: str, patterns: dict[str, str]) -> list[str]:
    """Return 'kind (line n)' for each match, without the matched value."""
    return [
        f"{kind} (line {number})"
        for number, line in enumerate(text.splitlines(), 1) if ALLOW not in line
        for kind, pattern in patterns.items() if re.search(pattern, line)
    ]


def repo_patterns(name: str = "") -> dict[str, str]:
    """Everything that may not enter file ``name``, including the user's own terms."""
    lines = TERMS.read_text(encoding="utf-8").splitlines() if TERMS.is_file() else []
    terms = [re.escape(t.strip()) for t in lines if t.strip() and not t.startswith("#")]
    own = {"private term": rf"(?i)(?<!\w)(?:{'|'.join(terms)})(?!\w)"} if terms else {}
    return {**CREDENTIALS, **PERSONAL, **own, **(UNQUOTED if re.search(CONFIG_FILE, name) else {})}


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, errors="replace", check=True).stdout


def find_in_diff(*args: str) -> list[str]:
    """Check the added lines of a git diff, per file."""
    found = []
    for part in re.split(r"^diff --git ", git("diff", "--no-color", "--no-ext-diff", *args), flags=re.M)[1:]:
        name = part.split("\n", 1)[0].rsplit(" b/", 1)[-1]
        if re.search(CREDENTIAL_FILE, name) and "\ndeleted file" not in part:
            found.append(f"{name}: credential file")
        number = 0
        for line in part.splitlines():
            if hunk := re.match(r"@@ -\S+ \+(\d+)", line):
                number = int(hunk[1]) - 1
            elif number >= 0 and line.startswith(("+", " ")) and not line.startswith("+++ "):
                number += 1
                if line[0] == "+":
                    found += [f"{name}:{number}: {hit.rsplit(' (', 1)[0]}" for hit in find(line[1:], repo_patterns(name))]
    return found


def claude_hook(event: dict) -> None:
    if event.get("hook_event_name") == "UserPromptSubmit":
        if hits := find(event.get("prompt", ""), CREDENTIALS):
            print(json.dumps({
                "decision": "block",
                "reason": f"Not sent: the prompt contains: {', '.join(hits)}. Remove it and refer to it by name, "
                          f"such as $HA_TOKEN. If it is not a real credential, add '{ALLOW}' to that line.",
                "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "suppressOriginalPrompt": True},
            }))
        return
    tool = event.get("tool_input", {})
    path = Path(tool.get("file_path") or tool.get("notebook_path") or "/").resolve()
    if not path.is_relative_to(ROOT):
        return
    if subprocess.run(["git", "-C", ROOT, "check-ignore", "-q", path], check=False).returncode == 0:
        return
    text = tool.get("content") or tool.get("new_string") or tool.get("new_source") or ""
    hits = find(text, repo_patterns(path.name))
    if re.search(CREDENTIAL_FILE, path.name):
        hits.append("credential file that git does not ignore")
    if hits:
        sys.exit(fail(hits, "Edit blocked, this repository is public. Use a made-up value (user@example.com, "
                            "192.0.2.1, 10.2000,10.3000) or read it from configuration. Do not work around this "
                            "check; ask the user if the value is really meant to be public."))


def fail(hits: list[str], advice: str) -> int:
    print("Credentials or personal data found:", *(f"  - {h}" for h in hits), advice, sep="\n", file=sys.stderr)
    return 2


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--diff":
        hits = find_in_diff(sys.argv[2])
    elif len(sys.argv) == 2:
        message = "\n".join(
            "" if re.match(r"(?i)(co-authored|signed-off)-by:", line) else line
            for line in Path(sys.argv[1]).read_text(encoding="utf-8").split("# ------------------------ >8")[0].splitlines()
        )
        hits = find_in_diff("--cached")
        hits += [f"commit message: {h}" for h in find(message, repo_patterns())]
        hits += [f"committer identity: {h}" for h in find(git("var", "GIT_COMMITTER_IDENT"), PERSONAL)]
    else:
        claude_hook(json.load(sys.stdin))
        return 0
    return fail(hits, f"Remove them. For a value meant to be public, add '{ALLOW}' to its line.") if hits else 0


if __name__ == "__main__":
    sys.exit(main())
