"""PostToolUse hook: keep en.json equal to strings.json and pure modules free of Home Assistant."""
import json
import re
import shutil
import sys
from pathlib import Path

PURE = {
    "optimizer", "planner", "models", "const", "energy", "forecast", "analytics", "helpers",
    "status_formatter", "daily_counters", "trip_planner", "trip_inputs", "trip_places",
}


def check(path: Path) -> str | None:
    """Return a message for Claude if the edited file breaks a rule."""
    if "pv_excess_control" not in path.parts or not path.is_file():
        return None
    if path.name == "strings.json":
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except ValueError as err:
            return f"strings.json is not valid JSON: {err}"
        shutil.copyfile(path, path.parent / "translations" / "en.json")
    elif path.name == "en.json":
        if path.read_bytes() != (path.parent.parent / "strings.json").read_bytes():
            return "en.json differs from strings.json. Make the change in strings.json; it is copied to en.json."
    elif path.suffix == ".py" and path.stem in PURE:
        if re.search(r"^\s*(from|import)\s+homeassistant\b", path.read_text(encoding="utf-8"), re.M):
            return f"{path.name} must not import homeassistant. Read HA state in the coordinator and pass it in."
    return None


if __name__ == "__main__":
    file_path = json.load(sys.stdin).get("tool_input", {}).get("file_path")
    message = check(Path(file_path)) if file_path else None
    if message:
        print(message, file=sys.stderr)
        sys.exit(2)
