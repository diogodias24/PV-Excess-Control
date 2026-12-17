---
name: python-security-review
description: Security review of the Python code in this Home Assistant integration - untrusted input, service calls, secrets and personal data in logs or entities, storage, dependencies. Use when asked for a security review or check of Python code, or when a change adds a service, config field, external data source, stored file, log line, entity attribute or dependency.
---

# Python security review

Scope: the files or diff you were given, otherwise `git diff origin/fork-changes`. Use the whole integration only when asked. Report; do not fix unless asked.

## 1. Scan
- `uvx -q bandit -q -r custom_components/pv_excess_control`. Baseline: 3 Low (two `try/except/pass`, one `assert`). Look at anything beyond that.
- Dependencies: `requirements` in `manifest.json` is absent today, so nothing is shipped. If one is added, ask whether it is needed, require an exact pin, and run `uvx -q pip-audit` on it. Auditing `.venv` only reports Home Assistant's own packages, which the user's HA version decides.
- If a tool cannot run, say so in the report.

## 2. Read for what scanners miss
**Where untrusted data enters:** calendar events, forecast and tariff attributes, service responses, states of other integrations, restored storage, config forms.

- **Parsing:** wrong type, `nan`, `inf`, negative, huge or empty values are rejected before they reach a decision. `float("nan")` succeeds and every comparison with it is false. Lists and strings from outside have a size limit; regexes cannot backtrack badly.
- **Service calls:** domain, service and entity come from configuration, never from event text or another entity's state. Numbers sent to a charger or inverter are clamped (`clamp_to_entity_range`).
- **Fail safe:** an exception or missing value must not leave a load on or the battery discharge limit wrong. Check every broad `except` for what state it leaves behind.
- **Personal data:** calendar titles, addresses, coordinates and presence stay out of logs, exception text, notifications and entity attributes, which the recorder stores. `trip_coordinator.py` logs a fixed message without the exception on purpose.
- **New services:** validate input with a `vol` schema, and consider whether a non-admin user should be able to call it.
- **Never:** `eval`, `exec`, `pickle`, `yaml.load`, shell commands, disabled TLS checks, or templates rendered from outside data.
- **Repository:** no tokens, IP addresses or real locations in code, tests or docs. It is public.

## 3. Report
For each finding: severity, `file:line`, who controls the input, what they can cause, and the smallest fix. Never print a credential. Trace the input to the effect; without a path from one to the other it is hardening, so list it separately. If nothing is wrong, say so and list what was checked.
