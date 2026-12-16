"""Pure serialisation of the per-appliance daily counters (no HA imports).

The coordinator keeps runtime, energy and activation counts in memory. This
module turns them into a small JSON-safe payload and back, so a Home Assistant
restart or integration reload does not zero them mid-day.
"""
from __future__ import annotations

import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from .const import DOMAIN

STORAGE_VERSION = 1
SECONDS_PER_DAY = 86400.0


def storage_key(entry_id: str) -> str:
    """Name of the .storage file of a config entry."""
    return f"{DOMAIN}.{entry_id}.daily_counters"


@dataclass(frozen=True)
class DailyCounters:
    """Daily counters of one appliance."""

    runtime_seconds: float = 0.0
    energy_kwh: float = 0.0
    activations: int = 0


def build_payload(day: date, counters: Mapping[str, DailyCounters]) -> dict[str, Any]:
    """Build the storable payload for ``day``."""
    return {
        "date": day.isoformat(),
        "appliances": {
            appliance_id: {
                "runtime_seconds": c.runtime_seconds,
                "energy_kwh": c.energy_kwh,
                "activations": c.activations,
            }
            for appliance_id, c in counters.items()
        },
    }


def _parse_entry(raw: Any) -> DailyCounters | None:
    if not isinstance(raw, Mapping):
        return None
    runtime = raw.get("runtime_seconds")
    energy = raw.get("energy_kwh")
    activations = raw.get("activations")
    for value in (runtime, energy):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value) or value < 0:
            return None
    if isinstance(activations, bool) or not isinstance(activations, int) or activations < 0:
        return None
    return DailyCounters(
        runtime_seconds=min(float(runtime), SECONDS_PER_DAY),
        energy_kwh=float(energy),
        activations=activations,
    )


def parse_payload(
    raw: Any, today: date, valid_ids: Collection[str]
) -> dict[str, DailyCounters]:
    """Return the counters to restore, or an empty dict.

    Anything that is not a well-formed payload for ``today`` yields an empty
    dict (counters start at zero). Unknown appliance ids and malformed
    entries are dropped one by one.
    """
    if not isinstance(raw, Mapping):
        return {}
    if raw.get("date") != today.isoformat():
        return {}
    appliances = raw.get("appliances")
    if not isinstance(appliances, Mapping):
        return {}
    restored: dict[str, DailyCounters] = {}
    for appliance_id, entry in appliances.items():
        if appliance_id not in valid_ids:
            continue
        parsed = _parse_entry(entry)
        if parsed is not None:
            restored[appliance_id] = parsed
    return restored
