"""Sensor combiner helpers for multi-inverter/battery setups."""
from __future__ import annotations

import logging

_LOGGER = logging.getLogger(__name__)

# States that mean the EV is actively drawing power. The Tesla integration
# uses "charging"; other integrations may use "Charging" or "charging_now".
_CHARGING_STATES = frozenset({"charging", "charging_now"})
_UNAVAILABLE_STATES = frozenset({"unavailable", "unknown", "none", ""})


DISCHARGE_FALLBACK_MIN = 0.0
DISCHARGE_FALLBACK_MAX = 10.0


def clamp_to_entity_range(
    value: float,
    min_attr,
    max_attr,
    fallback: tuple[float, float] | None = (
        DISCHARGE_FALLBACK_MIN,
        DISCHARGE_FALLBACK_MAX,
    ),
) -> float:
    """Clamp ``value`` into a number entity's own ``min``/``max`` attributes.

    A bound that is missing or not numeric falls back to ``fallback``
    (default 0-10). ``fallback=None`` leaves that side unclamped.
    """
    lo = hi = None
    try:
        lo = float(min_attr)
    except (TypeError, ValueError):
        pass
    try:
        hi = float(max_attr)
    except (TypeError, ValueError):
        pass
    if lo is not None and hi is not None and lo > hi:
        lo = hi = None
    if lo is None and fallback is not None:
        lo = fallback[0]
    if hi is None and fallback is not None:
        hi = fallback[1]
    if lo is not None and value < lo:
        return lo
    if hi is not None and value > hi:
        return hi
    return value


def parse_ev_charging(hass, entity_id: str | None) -> bool | None:
    """Read an EV charging-state sensor (e.g. sensor.tesla_charging).

    Returns True when the state string indicates active charging, False
    when it indicates any non-charging state (complete, stopped,
    disconnected, idle), and None when the sensor is unavailable or
    the entity is not configured.
    """
    if entity_id is None:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in _UNAVAILABLE_STATES:
        return None
    return state.state.lower() in _CHARGING_STATES


class SensorCombiner:
    """Combines multiple sensor values into one."""

    @staticmethod
    def sum_values(
        values: list[float | None],
        labels: list[str] | None = None,
    ) -> float:
        """Sum multiple sensor values. Skips None values with warning."""
        total = 0.0
        for i, val in enumerate(values):
            if val is None:
                label = labels[i] if labels and i < len(labels) else f"sensor_{i}"
                _LOGGER.warning("Sensor %s unavailable, skipping in sum", label)
                continue
            total += val
        return total

    @staticmethod
    def weighted_average(
        values: list[float | None],
        weights: list[float],
        labels: list[str] | None = None,
    ) -> float:
        """Weighted average. For combining battery SoC with different capacities."""
        if len(values) != len(weights):
            raise ValueError("values and weights must have same length")
        total_weight = 0.0
        weighted_sum = 0.0
        for i, (val, weight) in enumerate(zip(values, weights)):
            if val is None:
                label = labels[i] if labels and i < len(labels) else f"sensor_{i}"
                _LOGGER.warning("Sensor %s unavailable, skipping in average", label)
                continue
            weighted_sum += val * weight
            total_weight += weight
        if total_weight == 0:
            return 0.0
        return weighted_sum / total_weight


def read_multiple_sensors(
    hass,
    entity_ids: list[str],
) -> tuple[list[float | None], list[str]]:
    """Read multiple sensor values from HA. Returns (values, labels)."""
    values: list[float | None] = []
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown", "none", ""):
            values.append(None)
        else:
            try:
                values.append(float(state.state))
            except (ValueError, TypeError):
                values.append(None)
    return values, entity_ids
