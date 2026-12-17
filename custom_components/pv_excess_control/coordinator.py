"""DataUpdateCoordinator for PV Excess Control.

Central data hub that:
1. Collects sensor states from Home Assistant
2. Maintains a rolling power history buffer
3. Runs the optimizer on each update cycle
4. Runs the planner on a slower cadence
5. Applies control decisions to HA entities
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import time as _time
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    DERIVED_IMPORT_CONFIRM_S,
    CONF_BATTERY_ASSIST_APPLIANCES,
    CONF_BATTERY_ASSIST_MAX_SHARE,
    CONF_BATTERY_ASSIST_MIN_SOC,
    DEFAULT_BATTERY_ASSIST_MAX_SHARE,
    DEFAULT_BATTERY_ASSIST_MIN_SOC,
    MAX_AVERAGING_WINDOW_S,
    MAX_BATTERY_ASSIST_SHARE,
    MAX_DROPOUT_S,
    MAX_HISTORY_SIZE,
    CONF_ALLOW_GRID_CHARGING,
    CONF_APPLIANCE_ENTITY,
    CONF_AVERAGING_WINDOW,
    CONF_APPLIANCE_NAME,
    CONF_APPLIANCE_PRIORITY,
    CONF_ACTUAL_POWER_ENTITY,
    CONF_BATTERY_CAPACITY,
    CONF_INVERTER_TYPE,
    CONF_BATTERY_MAX_DISCHARGE_DEFAULT,
    CONF_BATTERY_MAX_DISCHARGE_ENTITY,
    CONF_MIN_BATTERY_SOC,
    CONF_MIN_BATTERY_SOC_HYSTERESIS,
    DEFAULT_MIN_BATTERY_SOC_HYSTERESIS,
    CONF_BATTERY_CHARGE_PRICE_THRESHOLD,
    CONF_BATTERY_DISCHARGE_OVERRIDE,
    CONF_BATTERY_CHARGE_POWER,
    CONF_BATTERY_DISCHARGE_POWER,
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_BATTERY_STRATEGY,
    CONF_BATTERY_TARGET_SOC,
    CONF_BATTERY_TARGET_TIME,
    CONF_CHEAP_PRICE_THRESHOLD,
    CONF_CONTROLLER_INTERVAL,
    CONF_CURRENT_ENTITY,
    CONF_CURRENT_STEP,
    CONF_DYNAMIC_CURRENT,
    CONF_DYNAMIC_CURRENT_INTERVAL,
    CONF_DYNAMIC_CURRENT_MIN_DELTA,
    CONF_DYNAMIC_CURRENT_DECREASE_BYPASS,
    CONF_ENABLE_PREEMPTION,
    CONF_EV_CONNECTED_ENTITY,
    CONF_EV_CHARGING_ENTITY,
    CONF_EV_FOLLOW_TARGET_SOC,
    CONF_EV_HOME_ENTITY,
    CONF_EV_SOC_ENTITY,
    CONF_EV_TARGET_SOC,
    CONF_EV_TARGET_SOC_ENTITY,
    CONF_EXPORT_LIMIT,
    CONF_FEED_IN_TARIFF,
    CONF_FEED_IN_TARIFF_SENSOR,
    CONF_FORECAST_PROVIDER,
    CONF_FORECAST_SENSOR,
    CONF_FORECAST_TOMORROW_SENSOR,
    CONF_GRID_EXPORT,
    CONF_GRID_IMPORT_CAP_W,
    CONF_GRID_VOLTAGE,
    CONF_IMPORT_EXPORT,
    CONF_IS_BIG_CONSUMER,
    CONF_LOAD_POWER,
    CONF_MAX_CURRENT,
    CONF_MAX_DAILY_ACTIVATIONS,
    CONF_MAX_DAILY_RUNTIME,
    CONF_MAX_GRID_POWER,
    CONF_CHEAP_GRID_TARGET_CURRENT,
    CONF_COMPLETION_POWER_THRESHOLD,
    CONF_OFF_THRESHOLD,
    CONF_ON_THRESHOLD,
    CONF_MIN_CURRENT,
    CONF_MIN_DAILY_RUNTIME,
    CONF_NOMINAL_POWER,
    CONF_NOTIFICATION_SERVICE,
    CONF_NOTIFY_APPLIANCE_OFF,
    CONF_NOTIFY_APPLIANCE_ON,
    CONF_NOTIFY_DAILY_SUMMARY,
    DEFAULT_NOTIFICATION_SETTINGS,
    NotificationEvent,
    CONF_ON_ONLY,
    CONF_PHASES,
    CONF_PLAN_INFLUENCE,
    CONF_PLANNER_INTERVAL,
    CONF_PROTECT_FROM_PREEMPTION,
    CONF_PRICE_SENSOR,
    CONF_PV_DROP_THRESHOLD_W,
    CONF_PV_POWER,
    CONF_REQUIRES_APPLIANCE,
    CONF_HELPER_ONLY,
    CONF_SCHEDULE_DEADLINE,
    CONF_START_AFTER,
    CONF_END_BEFORE,
    CONF_MIN_BATTERY_SOC_START,
    CONF_SWITCH_INTERVAL,
    CONF_RESTART_INTERVAL,
    CONF_TARIFF_PROVIDER,
    CONF_ALLOW_GRID_SUPPLEMENT,
    DEFAULT_CONTROLLER_INTERVAL,
    DEFAULT_GRID_IMPORT_CAP_W,
    DEFAULT_GRID_VOLTAGE,
    DEFAULT_OFF_THRESHOLD,
    DEFAULT_PLANNER_INTERVAL,
    DEFAULT_PV_DROP_THRESHOLD_W,
    DEFAULT_STARTUP_GRACE_PERIOD,
    DEFAULT_SWITCH_INTERVAL,
    GRID_CAP_RAISE_MARGIN,
    GRID_CAP_SETTLE_S,
    READBACK_GRACE_S,
    SAFETY_BRAKE_PV_DROP_MIN_SAMPLES,
    DEFAULT_DYNAMIC_CURRENT_INTERVAL,
    DEFAULT_DYNAMIC_CURRENT_MIN_DELTA,
    DEFAULT_DYNAMIC_CURRENT_DECREASE_BYPASS,
    DOMAIN,
    BatteryStrategy,
    PlanInfluence,
    TariffProvider as TariffProviderEnum,
    ForecastProvider as ForecastProviderEnum,
    CONF_AUTO_BATTERY_GRID_CHARGE,
    CONF_BATTERY_GRID_CHARGE_POWER_W,
    CONF_GRID_CHARGE_ENGAGE_MIN_DURATION_MINUTES,
    CONF_INVERTER_FORCE_CHARGE_ENABLE_ENTITY,
    CONF_INVERTER_FORCE_CHARGE_ENABLE_ENGAGE_VALUE,
    CONF_INVERTER_FORCE_CHARGE_ENABLE_DISENGAGE_VALUE,
    CONF_INVERTER_FORCE_CHARGE_MODE_ENTITY,
    CONF_INVERTER_FORCE_CHARGE_MODE_ENGAGE_VALUE,
    CONF_INVERTER_FORCE_CHARGE_MODE_DISENGAGE_VALUE,
    CONF_INVERTER_FORCE_CHARGE_POWER_ENTITY,
    DEFAULT_GRID_CHARGE_ENGAGE_MIN_DURATION_MINUTES,
)
from .energy import create_tariff_provider
from .forecast import create_forecast_provider
from .helpers import clamp_to_entity_range, parse_ev_charging
from .models import (
    Action,
    ApplianceConfig,
    ApplianceState,
    BatteryConfig,
    BatteryDischargeAction,
    ControlDecision,
    ForecastData,
    InverterGridChargeConfig,
    OptimizerResult,
    Plan,
    PowerState,
    TariffInfo,
)
from .analytics import AnalyticsTracker
from .daily_counters import STORAGE_VERSION, DailyCounters, build_payload, parse_payload, storage_key
from .inverter_control import InverterGridChargeController
from .notifications import NotificationManager
from .optimizer import Optimizer
from .planner import Planner

_LOGGER = logging.getLogger(__name__)

# Seconds a daily-counter write is debounced; bounds the loss on a hard crash.
DAILY_SAVE_DELAY = 60

_OFF_STATES = {"off", "false", "False", "0"}
_UNAVAILABLE_STATES = {STATE_UNAVAILABLE, STATE_UNKNOWN, "none", ""}
# EV home-presence gate: any of these (case-insensitive) means "not at home".
# Unavailable/unknown states are NOT in this set — they yield "unknown"
# (None) so the optimizer never treats a transient tracker outage as an
# explicit "away" (which would yank the car off mid-session).
_AWAY_STATES = {"not_home", "away", "off", "false", "no", "0", ""}

# Multipliers to normalise power values to watts.
_POWER_UNIT_MULTIPLIERS: dict[str, float] = {
    "w": 1.0,
    "kw": 1000.0,
    "mw": 1_000_000.0,
}


def _normalise_power(value: float, unit: str | None) -> float:
    """Convert a power reading to watts based on its unit_of_measurement."""
    if unit is None:
        return value
    return value * _POWER_UNIT_MULTIPLIERS.get(unit.lower().strip(), 1.0)


def _parse_sensor_float(
    hass: HomeAssistant,
    entity_id: str | None,
    *,
    power: bool = False,
) -> float | None:
    """Read a numeric sensor value, returning None if unavailable.

    When *power* is True the value is normalised to watts using the
    sensor's ``unit_of_measurement`` attribute (kW → W, MW → W).
    """
    if entity_id is None:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in _UNAVAILABLE_STATES:
        return None
    try:
        val = float(state.state)
        if math.isnan(val) or math.isinf(val):
            return None
    except (ValueError, TypeError):
        return None
    if power:
        val = _normalise_power(val, state.attributes.get("unit_of_measurement"))
    return val


def _seconds_since(then: datetime) -> float:
    """Elapsed seconds since a ``datetime.now()``, also across a clock change."""
    return datetime.now().timestamp() - then.timestamp()


def _parse_sensor_bool(hass: HomeAssistant, entity_id: str | None) -> bool | None:
    """Read a boolean sensor / binary_sensor value."""
    if entity_id is None:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in _UNAVAILABLE_STATES:
        return None
    return state.state in ("on", "true", "True", "1")


def _resolve_ev_target_soc(hass: HomeAssistant, sub_data: dict) -> float | None:
    """Resolve EV target SoC, optionally following a live entity.

    When CONF_EV_FOLLOW_TARGET_SOC is enabled and the referenced entity has a
    readable value, that live value is used (e.g. the car's own charge-limit
    number). Otherwise the static configured CONF_EV_TARGET_SOC is the fallback,
    including when the followed entity is unavailable.
    """
    if sub_data.get(CONF_EV_FOLLOW_TARGET_SOC) and sub_data.get(
        CONF_EV_TARGET_SOC_ENTITY
    ):
        followed = _parse_sensor_float(hass, sub_data[CONF_EV_TARGET_SOC_ENTITY])
        if followed is not None:
            return followed
    return sub_data.get(CONF_EV_TARGET_SOC)


def _entity_state_dict(hass: HomeAssistant, entity_id: str) -> dict | None:
    """Build an HA-agnostic state dict for tariff/forecast providers."""
    state = hass.states.get(entity_id)
    if state is None:
        return None
    return {
        "state": state.state,
        "attributes": dict(state.attributes),
    }


def _parse_time_string(value: str | None) -> time | None:
    """Parse a time string like '16:00' into a time object."""
    if value is None:
        return None
    try:
        parts = value.split(":")
        return time(int(parts[0]), int(parts[1]))
    except (ValueError, IndexError, TypeError):
        return None


class PvExcessCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for PV Excess Control.

    Periodically reads sensor data, runs the optimizer and planner,
    and applies control decisions.
    """

    config_entry: ConfigEntry

    # Daily-counter persistence. Class-level defaults keep instances built
    # without __init__ (unit-test factories) working with persistence off.
    _daily_store: Store | None = None
    _counters_date: date | None = None
    _daily_save_pending: bool = False
    _last_saved_payload: dict[str, Any] | None = None

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        controller_interval = config_entry.data.get(
            CONF_CONTROLLER_INTERVAL, DEFAULT_CONTROLLER_INTERVAL
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=timedelta(seconds=controller_interval),
        )

        grid_voltage = config_entry.data.get(CONF_GRID_VOLTAGE, DEFAULT_GRID_VOLTAGE)
        tz_name = str(hass.config.time_zone) if hasattr(hass.config, 'time_zone') else "UTC"
        enable_preemption = config_entry.data.get(CONF_ENABLE_PREEMPTION, True)
        off_threshold = config_entry.data.get(CONF_OFF_THRESHOLD, DEFAULT_OFF_THRESHOLD)
        self.optimizer = Optimizer(
            grid_voltage=grid_voltage,
            timezone_str=tz_name,
            enable_preemption=enable_preemption,
            off_threshold=off_threshold,
        )
        self.planner = Planner(grid_voltage=grid_voltage, timezone_str=tz_name)

        # State
        # Note: power_history resets on reload. The startup grace period
        # (DEFAULT_STARTUP_GRACE_PERIOD = 120s) protects against acting on
        # insufficient data -- ~4 cycles at 30s is enough to rebuild history.
        self.power_history: list[PowerState] = []
        # Tracks per-required-sensor availability between cycles so that
        # transition events (available -> unavailable and vice versa) can
        # be logged exactly once per transition. Keys are entity_ids;
        # values are True (available) or False (unavailable). A missing
        # key means "no prior observation" which is treated as a transition
        # from unknown to current state on the first observed cycle.
        self._last_sensor_available: dict[str, bool] = {}
        self._last_appliance_configs: list[ApplianceConfig] = []
        self.current_plan: Plan | None = None
        self.appliance_states: dict[str, ApplianceState] = {}
        self.control_decisions: list[ControlDecision] = []
        self.battery_discharge_action: BatteryDischargeAction | None = None
        # Carries SoC-protection state across cycles for the re-enable
        # hysteresis band (CONF_MIN_BATTERY_SOC_HYSTERESIS).
        self._battery_soc_protection_active: bool = False

        # Plan influence mode
        self._plan_influence = config_entry.data.get(
            CONF_PLAN_INFLUENCE, PlanInfluence.LIGHT
        )

        # Planner cadence
        self._planner_interval = config_entry.data.get(
            CONF_PLANNER_INTERVAL, DEFAULT_PLANNER_INTERVAL
        )
        self._planner_counter = 0

        # Master switch & startup
        self._startup_time = datetime.now()
        _LOGGER.info(
            "Startup grace period active for %ds (optimization paused while history buffer fills)",
            DEFAULT_STARTUP_GRACE_PERIOD,
        )
        self._enabled = config_entry.data.get("control_enabled", True)
        # Track master-switch transitions (M11). Starting up disabled is none:
        # what the user switched on by hand stays on.
        self._was_enabled = self._enabled
        self._last_tariff_info: TariffInfo | None = None

        # Runtime-writable control state (entity-driven)
        self.force_charge: bool = config_entry.data.get("force_charge", False)

        # Inverter forced grid-charge state machine
        self._inverter_ctl: InverterGridChargeController | None = self._build_inverter_controller()
        self._grid_charge_engaged: bool = config_entry.data.get("_grid_charge_engaged", False)
        self._grid_charge_engage_ts: float | None = None
        self._force_charge_prev: bool = self.force_charge
        self._latest_tariff = None
        self._latest_power_state = None

        # Restore persisted enabled/override state from config_entry.data
        disabled_ids = set(config_entry.data.get("disabled_appliances", []))
        overridden_ids = set(config_entry.data.get("overridden_appliances", []))
        self.appliance_enabled: dict[str, bool] = {
            aid: False for aid in disabled_ids
        }
        self.appliance_overrides: dict[str, bool] = {
            aid: True for aid in overridden_ids
        }
        self.appliance_battery_assist: dict[str, bool] = {
            aid: True for aid in config_entry.data.get(CONF_BATTERY_ASSIST_APPLIANCES, [])
        }
        self.appliance_battery_assist_max_share: dict[str, float] = {}
        self.appliance_battery_assist_min_soc: dict[str, float] = {}
        self.appliance_priorities: dict[str, int] = {}
        self.appliance_min_daily_runtime: dict[str, int | None] = {}
        self.appliance_max_daily_runtime: dict[str, int | None] = {}
        # Runtime override of the start gate (number entity). Missing key =
        # use subentry.data; None = gate off.
        self.appliance_min_battery_soc_start: dict[str, float | None] = {}
        self.appliance_switch_intervals: dict[str, int] = {}
        self.appliance_restart_intervals: dict[str, int | None] = {}

        self.seed_runtime_settings()

        # Track last-set battery discharge limit to avoid redundant calls.
        # Seed from actual entity value on startup to avoid unnecessary service calls.
        self._last_discharge_limit: float | None = None
        discharge_entity = config_entry.data.get(CONF_BATTERY_MAX_DISCHARGE_ENTITY)
        if discharge_entity:
            current_val = _parse_sensor_float(hass, discharge_entity, power=True)
            if current_val is not None:
                self._last_discharge_limit = current_val
        self._last_discharge_write: datetime | None = None

        # Track last state change time per appliance for switch interval enforcement
        self._last_state_change: dict[str, datetime] = {}

        # Track last applied current per appliance for deduplication (H3)
        self._last_applied_current: dict[str, float] = {}

        # Track when the dynamic current was last written per appliance, used
        # to enforce the per-appliance dynamic-current change interval (issue #41).
        self._last_current_change_ts: dict[str, datetime] = {}

        # Writes repeated because the device showed another value afterwards,
        # as (written, shown) per appliance id or entity: see _device_value
        self._repeated_writes: dict[str, float] = {}
        self._over_grid_cap = False  # this cycle's import is above the cap
        self._import_of: tuple[PowerState, float | None, float] | None = None  # this cycle's _note_import
        self._imports: list[float] = []  # the last import values the readings proved, newest first
        # Last complete reading: import, managed draw, battery charging from the grid, time
        self._last_import: tuple[float, float, float, datetime] | None = None
        self._cap_stopped: set[str] = set()  # stopped by the cap, and not on since
        self._cap_stop: tuple[float, datetime] | None = None  # import and time of the last such stop

        # Appliances held below their target by the grid import cap
        self._cap_limited: set[str] = set()

        # Track daily activation count per appliance (OFF→ON transitions)
        self._activations_today: dict[str, int] = {}

        # Track which appliances are referenced in another appliance's
        # requires_appliance (derived from configs each cycle). Appliances
        # in this set bypass the switch-interval cooldown — they may need to
        # respond promptly to their dependents' state transitions.
        self._needed_by_others: set[str] = set()

        # Track previous cycle's is_on state per appliance for physical
        # transition detection. Used to increment activations_today on
        # off→on transitions instead of on service-call intent — protects
        # against devices that accept the command but fail to physically
        # engage. See 2026-04-09-helper-only-hardening-design.md Bug A.
        self._previous_is_on: dict[str, bool] = {}

        # Analytics tracker
        self.analytics = AnalyticsTracker(
            feed_in_tariff=config_entry.data.get(CONF_FEED_IN_TARIFF, 0.0),
            normal_import_price=0.25,
        )

        # Notification manager — build settings from config
        notification_service = config_entry.data.get(CONF_NOTIFICATION_SERVICE)
        notification_settings = dict(DEFAULT_NOTIFICATION_SETTINGS)
        notification_settings[NotificationEvent.APPLIANCE_ON] = config_entry.data.get(
            CONF_NOTIFY_APPLIANCE_ON, True
        )
        notification_settings[NotificationEvent.APPLIANCE_OFF] = config_entry.data.get(
            CONF_NOTIFY_APPLIANCE_OFF, True
        )
        notification_settings[NotificationEvent.DAILY_SUMMARY] = config_entry.data.get(
            CONF_NOTIFY_DAILY_SUMMARY, True
        )
        self.notifications = NotificationManager(
            hass, notification_settings=notification_settings,
            notification_service=notification_service,
        )

        # Battery strategy (runtime override; defaults to config value)
        strategy_str = config_entry.data.get(
            CONF_BATTERY_STRATEGY, BatteryStrategy.BALANCED
        )
        try:
            self.battery_strategy: str = BatteryStrategy(strategy_str)
        except ValueError:
            self.battery_strategy = BatteryStrategy.BALANCED

        # Tariff provider
        tariff_type = config_entry.data.get(
            CONF_TARIFF_PROVIDER, TariffProviderEnum.NONE
        )
        price_entity = config_entry.data.get(CONF_PRICE_SENSOR, "")
        if tariff_type != TariffProviderEnum.NONE and not price_entity:
            _LOGGER.warning(
                "Tariff provider '%s' configured but no price_sensor entity set",
                tariff_type,
            )
        self._tariff_provider = create_tariff_provider(tariff_type, price_entity, timezone_str=tz_name)

        # Forecast provider
        forecast_type = config_entry.data.get(
            CONF_FORECAST_PROVIDER, ForecastProviderEnum.NONE
        )
        forecast_entity = config_entry.data.get(CONF_FORECAST_SENSOR, "")
        if forecast_type != ForecastProviderEnum.NONE and forecast_entity:
            self._forecast_provider = create_forecast_provider(
                forecast_type, forecast_entity
            )
        elif forecast_type != ForecastProviderEnum.NONE and not forecast_entity:
            _LOGGER.warning("Forecast provider '%s' configured but no forecast_sensor entity set", forecast_type)
            self._forecast_provider = None
        else:
            self._forecast_provider = None

        self._counters_date = dt_util.now().date()

        _LOGGER.info(
            "PV Excess Control initialized: inverter=%s, voltage=%sV, "
            "tariff=%s, forecast=%s, controller_interval=%ss, planner_interval=%ss",
            config_entry.data.get(CONF_INVERTER_TYPE, "?"),
            config_entry.data.get(CONF_GRID_VOLTAGE, "?"),
            config_entry.data.get(CONF_TARIFF_PROVIDER, "none"),
            config_entry.data.get(CONF_FORECAST_PROVIDER, "none"),
            controller_interval,
            self._planner_interval,
        )

    # ------------------------------------------------------------------
    # Daily-counter persistence
    # ------------------------------------------------------------------

    async def _async_setup(self) -> None:
        """Restore today's counters before the first refresh."""
        await self.async_restore_daily_counters()
        if self._daily_store is not None:
            self.config_entry.async_on_unload(
                self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STOP, self._async_save_on_stop
                )
            )

    async def _async_save_on_stop(self, _event: Event) -> None:
        await self.async_save_daily_counters()

    async def async_restore_daily_counters(self) -> None:
        """Seed runtime, energy and activations from the store.

        A missing, corrupt or stale-dated store leaves everything at zero.
        """
        today = dt_util.now().date()
        self._counters_date = today
        try:
            if self._daily_store is None:
                self._daily_store = Store(
                    self.hass,
                    STORAGE_VERSION,
                    storage_key(self.config_entry.entry_id),
                )
            raw = await self._daily_store.async_load()
        except Exception:  # noqa: BLE001 - a bad store must never block setup
            _LOGGER.warning(
                "Could not read stored daily counters; starting from zero", exc_info=True
            )
            return
        subentries = getattr(self.config_entry, "subentries", {})
        restored = parse_payload(raw, today, set(subentries))
        for appliance_id, c in restored.items():
            self.appliance_states[appliance_id] = ApplianceState(
                appliance_id=appliance_id,
                is_on=False,
                current_power=0.0,
                current_amperage=None,
                runtime_today=timedelta(seconds=c.runtime_seconds),
                energy_today=c.energy_kwh,
                last_state_change=None,
                ev_connected=None,
                activations_today=c.activations,
            )
            self._activations_today[appliance_id] = c.activations
        self._last_saved_payload = self._daily_payload()
        if restored:
            _LOGGER.info(
                "Restored daily counters for %d appliance(s) from %s", len(restored), today
            )

    def _daily_payload(self) -> dict[str, Any]:
        """Snapshot of the daily counters, as stored."""
        counters: dict[str, DailyCounters] = {}
        for appliance_id, state in self.appliance_states.items():
            counters[appliance_id] = DailyCounters(
                runtime_seconds=state.runtime_today.total_seconds(),
                energy_kwh=state.energy_today,
                activations=self._activations_today.get(
                    appliance_id, state.activations_today
                ),
            )
        day = self._counters_date or dt_util.now().date()
        return build_payload(day, counters)

    def _daily_payload_for_save(self) -> dict[str, Any]:
        self._daily_save_pending = False
        payload = self._daily_payload()
        self._last_saved_payload = payload
        return payload

    def _schedule_daily_save(self, *, force: bool = False) -> None:
        """Arm a debounced write unless one is pending or nothing changed."""
        store = self._daily_store
        if store is None or self._daily_save_pending:
            return
        if not force and self._daily_payload() == self._last_saved_payload:
            return
        self._daily_save_pending = True
        store.async_delay_save(self._daily_payload_for_save, DAILY_SAVE_DELAY)

    async def async_save_daily_counters(self) -> None:
        """Write the counters now (unload, shutdown)."""
        store = self._daily_store
        if store is None:
            return
        self._daily_save_pending = False
        payload = self._daily_payload()
        self._last_saved_payload = payload
        await store.async_save(payload)

    # ------------------------------------------------------------------
    # Inverter grid-charge helpers (Task 10 plumbing)
    # ------------------------------------------------------------------

    def _build_inverter_controller(self) -> InverterGridChargeController | None:
        """Construct the inverter controller from config_entry.data, or return None."""
        d = self.config_entry.data
        enable_entity = d.get(CONF_INVERTER_FORCE_CHARGE_ENABLE_ENTITY)
        if not enable_entity:
            return None
        cfg = InverterGridChargeConfig(
            enable_entity_id=enable_entity,
            enable_engage_value=d.get(CONF_INVERTER_FORCE_CHARGE_ENABLE_ENGAGE_VALUE, ""),
            enable_disengage_value=d.get(CONF_INVERTER_FORCE_CHARGE_ENABLE_DISENGAGE_VALUE, ""),
            mode_entity_id=d.get(CONF_INVERTER_FORCE_CHARGE_MODE_ENTITY),
            mode_engage_value=d.get(CONF_INVERTER_FORCE_CHARGE_MODE_ENGAGE_VALUE),
            mode_disengage_value=d.get(CONF_INVERTER_FORCE_CHARGE_MODE_DISENGAGE_VALUE),
            power_entity_id=d.get(CONF_INVERTER_FORCE_CHARGE_POWER_ENTITY),
        )
        try:
            return InverterGridChargeController(self.hass, cfg)
        except ValueError as err:
            _LOGGER.error("Inverter grid-charge controller misconfigured: %s", err)
            return None

    def _persist_grid_charge_state(self, engaged: bool) -> None:
        """Persist the engagement flag to config_entry.data via async_update_entry.

        Uses the runtime-state-key bypass so this does not trigger a reload.
        """
        new_data = dict(self.config_entry.data)
        new_data["_grid_charge_engaged"] = engaged
        self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)

    def auto_should_engage_now(self) -> bool:
        """Evaluate the auto-engage gate against the latest snapshots."""
        d = self.config_entry.data
        if not d.get(CONF_AUTO_BATTERY_GRID_CHARGE, False):
            return False
        if self._latest_tariff is None or self._latest_power_state is None:
            return False
        target_soc = d.get(CONF_BATTERY_TARGET_SOC, 80)
        cheap_now = self._latest_tariff.current_price <= self._latest_tariff.battery_charge_price_threshold
        soc = self._latest_power_state.battery_soc
        soc_below_target = soc is None or soc < target_soc
        return cheap_now and soc_below_target

    async def _run_grid_charge_state_machine(
        self, tariff_info, power_state,
    ) -> None:
        """Engage / disengage forced grid charge based on price + SoC + force_charge.

        Idempotent. Safe to call without _inverter_ctl.
        """
        d = self.config_entry.data
        power_w = d.get(CONF_BATTERY_GRID_CHARGE_POWER_W)
        if self._inverter_ctl is None or power_w is None:
            return  # nothing to drive

        auto_flag = d.get(CONF_AUTO_BATTERY_GRID_CHARGE, False)
        target_soc = d.get(CONF_BATTERY_TARGET_SOC, 80)
        min_dur_s = d.get(
            CONF_GRID_CHARGE_ENGAGE_MIN_DURATION_MINUTES,
            DEFAULT_GRID_CHARGE_ENGAGE_MIN_DURATION_MINUTES,
        ) * 60

        cheap_now = (
            tariff_info is not None
            and tariff_info.current_price <= tariff_info.battery_charge_price_threshold
        )
        soc = getattr(power_state, "battery_soc", None) if power_state is not None else None
        soc_below_target = soc is None or soc < target_soc

        auto_should_engage = auto_flag and cheap_now and soc_below_target
        should_engage = self.force_charge or auto_should_engage

        force_off_edge = self._force_charge_prev and not self.force_charge
        self._force_charge_prev = self.force_charge

        if should_engage and not self._grid_charge_engaged:
            await self._inverter_ctl.engage(power_w)
            self._grid_charge_engaged = True
            self._grid_charge_engage_ts = _time.monotonic()
            self._persist_grid_charge_state(True)
            method = getattr(self.notifications, "notify_battery_grid_charge_engaged", None)
            if method is not None:
                try:
                    await method(power_w)
                except Exception:
                    _LOGGER.exception("Failed to send grid_charge_engaged notification")

        elif (not should_engage) and self._grid_charge_engaged:
            elapsed = _time.monotonic() - (self._grid_charge_engage_ts or 0.0)
            if elapsed >= min_dur_s or force_off_edge:
                await self._inverter_ctl.disengage()
                self._grid_charge_engaged = False
                self._grid_charge_engage_ts = None
                self._persist_grid_charge_state(False)
                reason = (
                    "manual force_charge switch off" if force_off_edge
                    else "price above threshold or SoC reached target"
                )
                method = getattr(self.notifications, "notify_battery_grid_charge_disengaged", None)
                if method is not None:
                    try:
                        await method(reason)
                    except Exception:
                        _LOGGER.exception("Failed to send grid_charge_disengaged notification")

    @property
    def enabled(self) -> bool:
        """Return whether the controller is enabled."""
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        """Set whether the controller is enabled."""
        self._enabled = value

    def reset_daily(self) -> None:
        """Reset daily counters at midnight.

        Creates new ApplianceState objects and a new dict instead of modifying
        in-place to avoid RuntimeError if _async_update_data is iterating the
        dict concurrently.
        """
        new_states: dict[str, ApplianceState] = {}
        for key, state in self.appliance_states.items():
            new_states[key] = ApplianceState(
                appliance_id=state.appliance_id,
                is_on=state.is_on,
                current_power=state.current_power,
                current_amperage=state.current_amperage,
                runtime_today=timedelta(),
                energy_today=0.0,
                last_state_change=state.last_state_change,
                ev_connected=state.ev_connected,
                ev_soc=state.ev_soc,
                ev_charging=state.ev_charging,
                activations_today=0,
            )
        self.appliance_states = new_states  # Atomic replacement
        # Only clear switch interval for OFF appliances; ON appliances keep protection
        new_last_change = {}
        for key, state in new_states.items():
            if state.is_on and key in self._last_state_change:
                new_last_change[key] = self._last_state_change[key]
        self._last_state_change = new_last_change
        self._activations_today.clear()
        self._counters_date = dt_util.now().date()
        self._schedule_daily_save(force=True)
        self.analytics.reset_daily()
        _LOGGER.info("Midnight reset: cleared daily runtime, energy, activations, and analytics counters (ON appliances keep switch interval protection)")

    # ------------------------------------------------------------------
    # Main update loop
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        """Main control loop, called every controller_interval seconds.

        Steps: collect power state -> append to history -> run planner (on cadence) ->
        check enabled/grace period -> get appliance configs/states -> get tariff ->
        handle force charge -> run optimizer -> record analytics -> apply decisions ->
        send notifications.
        """
        # 1. Collect power state from sensors
        power_state = self._collect_power_state()
        def _fmt(val: float | None, suffix: str = "W") -> str:
            return f"{val:.0f}{suffix}" if val is not None else "unavailable"

        _LOGGER.debug(
            "Cycle: PV=%s grid_export=%s grid_import=%s "
            "load=%s battery_soc=%s battery_power=%s excess=%s",
            _fmt(power_state.pv_production),
            _fmt(power_state.grid_export),
            _fmt(power_state.grid_import),
            _fmt(power_state.load_power),
            _fmt(power_state.battery_soc, "%"),
            _fmt(power_state.battery_power),
            _fmt(power_state.excess_power),
        )

        # 2. Append to history, long enough for the longest averaging window
        self.power_history.append(power_state)
        history_size = max(
            MAX_HISTORY_SIZE,
            math.ceil(MAX_AVERAGING_WINDOW_S / self.update_interval.total_seconds()),
        )
        del self.power_history[:-history_size]
        self._note_import(power_state)  # also while nothing is controlled yet

        # 3. Run planner on its interval
        self._planner_counter += 1
        planner_ratio = max(
            1,
            int(self._planner_interval // self.update_interval.total_seconds()),
        )
        if self._planner_counter >= planner_ratio:
            self._planner_counter = 0
            await self._run_planner()

        # 4. Skip optimizer if disabled or in startup grace period
        if not self._enabled:
            _LOGGER.debug("Controller disabled, skipping optimization")
            # M11: Turn off all managed appliances on the transition to disabled
            if self._was_enabled:
                await self._turn_off_all_managed()
            self._was_enabled = False
            return self._build_coordinator_data()

        self._was_enabled = True  # Mark as enabled for M11 transition detection

        # 5. Get appliance configs and states early so runtime/energy tracking
        # works even during the startup grace period (M20)
        appliance_configs = self._get_appliance_configs()
        self._last_appliance_configs = appliance_configs
        appliance_states = self._get_appliance_states(appliance_configs)

        elapsed = _seconds_since(self._startup_time)
        if elapsed < DEFAULT_STARTUP_GRACE_PERIOD:
            _LOGGER.debug(
                "Startup grace period (%ds remaining), skipping optimization",
                int(DEFAULT_STARTUP_GRACE_PERIOD - elapsed),
            )
            return self._build_coordinator_data()

        # 6. Get tariff info
        try:
            tariff_info = self._get_tariff_info()
        except Exception as err:
            _LOGGER.warning("Tariff provider error, using defaults: %s", err)
            tariff_info = TariffInfo(
                current_price=float("inf"),
                feed_in_tariff=0.0,
                cheap_price_threshold=0.0,
                battery_charge_price_threshold=0.0,
            )
        self._last_tariff_info = tariff_info
        _LOGGER.debug(
            "Tariff: price=%.4f feed_in=%.4f cheap_threshold=%.4f is_cheap=%s windows=%d",
            tariff_info.current_price,
            tariff_info.feed_in_tariff,
            tariff_info.cheap_price_threshold,
            tariff_info.current_price <= tariff_info.cheap_price_threshold,
            len(tariff_info.windows),
        )

        # Cache the latest snapshots so the snappy switch handler can re-evaluate
        self._latest_tariff = tariff_info
        self._latest_power_state = power_state

        # Run the inverter forced grid-charge state machine
        await self._run_grid_charge_state_machine(tariff_info, power_state)

        # 7. Build empty plan if none exists
        plan = self.current_plan or self._create_empty_plan()

        # 7b. Force charge: zero out excess for optimizer only (don't corrupt real history).
        # Note on on_only interaction: force_charge fakes a large deficit so the ALLOCATE phase
        # won't start new appliances (correct -- force_charge prioritises the battery).
        # Already-ON on_only appliances are protected because the optimizer's on_only
        # check (returns ON before the excess check) fires first, and the SHED phase
        # never sheds on_only appliances. So on_only semantics ("don't turn off once
        # started") are preserved during force_charge.
        if self.force_charge:
            _LOGGER.info("Force charge active: setting large negative excess to trigger shedding")
            power_state_for_optimizer = PowerState(
                pv_production=power_state.pv_production,
                grid_export=power_state.grid_export,
                grid_import=power_state.grid_import,
                load_power=power_state.load_power,
                excess_power=-10000.0,
                battery_soc=power_state.battery_soc,
                battery_power=power_state.battery_power,
                ev_soc=power_state.ev_soc,
                timestamp=power_state.timestamp,
            )
            history_for_optimizer = [
                PowerState(
                    pv_production=ps.pv_production,
                    grid_export=ps.grid_export,
                    grid_import=ps.grid_import,
                    load_power=ps.load_power,
                    excess_power=-10000.0,
                    battery_soc=ps.battery_soc,
                    battery_power=ps.battery_power,
                    ev_soc=ps.ev_soc,
                    timestamp=ps.timestamp,
                )
                for ps in self.power_history
            ]
        else:
            power_state_for_optimizer = power_state
            history_for_optimizer = self.power_history

        # Refresh plan_influence and grid_voltage from config each cycle (H12)
        self._plan_influence = self.config_entry.data.get(CONF_PLAN_INFLUENCE, PlanInfluence.LIGHT)
        grid_voltage = self.config_entry.data.get(CONF_GRID_VOLTAGE, DEFAULT_GRID_VOLTAGE)
        self.optimizer.grid_voltage = grid_voltage
        min_battery_soc = self.config_entry.data.get(CONF_MIN_BATTERY_SOC)
        min_battery_soc_hysteresis = self.config_entry.data.get(
            CONF_MIN_BATTERY_SOC_HYSTERESIS, DEFAULT_MIN_BATTERY_SOC_HYSTERESIS
        )

        # 8. Run optimizer
        def optimize(blocked_starts: dict[str, str]) -> OptimizerResult:
            return self.optimizer.optimize(
                power_state=power_state_for_optimizer,
                appliances=appliance_configs,
                appliance_states=list(appliance_states.values()),
                plan=plan,
                power_history=history_for_optimizer,
                tariff=tariff_info,
                plan_influence=self._plan_influence,
                min_battery_soc=min_battery_soc,
                min_battery_soc_hysteresis=min_battery_soc_hysteresis,
                battery_protection_active=self._battery_soc_protection_active,
                force_charge=self.force_charge,
                auto_grid_charge_engaged=self._grid_charge_engaged,
                battery_soc_configured=bool(self.config_entry.data.get(CONF_BATTERY_SOC)),
                controller_interval=self.update_interval.total_seconds(),
                blocked_starts=blocked_starts,
            )

        try:
            result = self._optimize_until_starts_fit(optimize, power_state)
        except Exception as err:
            _LOGGER.error("Optimizer error: %s", err)
            raise UpdateFailed(f"Optimizer error: {err}") from err

        self.control_decisions = result.decisions
        self.battery_discharge_action = result.battery_discharge_action
        # Persist SoC-protection state for next cycle's hysteresis decision.
        self._battery_soc_protection_active = (
            result.battery_discharge_action.soc_protection_active
        )

        # 8.5. Safety brake: Check for grid cap and PV drop conditions.
        # Override optimizer decisions if emergency conditions detected.
        # Applied BEFORE the decision debug log below so the logged reasons
        # reflect the actual (post-brake) decisions that will be applied.
        self._apply_safety_brake(result, power_state)

        on_count = sum(1 for d in result.decisions if d.action == Action.ON)
        off_count = sum(1 for d in result.decisions if d.action == Action.OFF)
        set_count = sum(1 for d in result.decisions if d.action == Action.SET_CURRENT)
        idle_count = sum(1 for d in result.decisions if d.action == Action.IDLE)
        _LOGGER.debug(
            "Optimizer: %d decisions (ON=%d OFF=%d SET_CURRENT=%d IDLE=%d) "
            "discharge_limit=%s",
            len(result.decisions), on_count, off_count, set_count, idle_count,
            result.battery_discharge_action.max_discharge_watts
            if result.battery_discharge_action.should_limit else "none",
        )
        for d in result.decisions:
            _LOGGER.debug("  %s -> %s: %s", d.appliance_id[:12], d.action, d.reason)

        # 9. Record analytics based on DECISIONS and current power state
        # (before applying decisions, so we capture the optimizer's view of the world)
        # Update analytics tariff values each cycle to keep them current
        self.analytics.feed_in_tariff = tariff_info.feed_in_tariff
        if tariff_info.current_price > tariff_info.cheap_price_threshold and not math.isinf(tariff_info.current_price):
            self.analytics.normal_import_price = tariff_info.current_price
        cycle_seconds = self.update_interval.total_seconds()
        for decision in result.decisions:
            if decision.action in (Action.ON, Action.SET_CURRENT):
                # H14: Skip disabled appliances to avoid phantom energy recording
                if not self.appliance_enabled.get(decision.appliance_id, True):
                    continue
                config = self._get_appliance_config_by_id(decision.appliance_id)
                if config is None:
                    continue
                # Use actual power if available, otherwise nominal
                app_state = appliance_states.get(decision.appliance_id)
                power = (app_state.current_power if app_state and app_state.current_power > 0
                         else config.nominal_power if config else 0)
                # M9: Use decision reason to correctly attribute grid-supplemented consumption
                if "grid supplement" in decision.reason.lower():
                    source = "cheap_tariff"
                elif power_state.excess_power is not None and power_state.excess_power > 0:
                    source = "solar"
                elif tariff_info.current_price <= tariff_info.cheap_price_threshold:
                    source = "cheap_tariff"
                else:
                    source = "grid"
                self.analytics.record_cycle(
                    decision.appliance_id, power, cycle_seconds,
                    source, tariff_info.current_price,
                )
        if power_state.pv_production is not None:
            self.analytics.record_solar_production(
                power_state.pv_production, cycle_seconds,
            )
        if power_state.grid_export is not None and power_state.grid_export > 0:
            self.analytics.record_grid_export(
                power_state.grid_export, cycle_seconds,
            )

        # 10. Apply decisions (call HA services)
        applied_ids = await self._apply_decisions(result)

        # 11. Send notifications on state changes (only for successfully applied decisions)
        for decision in result.decisions:
            if decision.appliance_id not in applied_ids:
                continue  # Service call failed or was skipped
            config = self._get_appliance_config_by_id(decision.appliance_id)
            if config is None:
                continue
            prev_state = appliance_states.get(decision.appliance_id)
            if prev_state is None:
                continue
            if decision.action in (Action.ON, Action.SET_CURRENT) and not prev_state.is_on:
                await self.notifications.notify_appliance_on(
                    config.name, decision.reason, config.nominal_power,
                )
            elif decision.action == Action.OFF and prev_state.is_on:
                await self.notifications.notify_appliance_off(
                    config.name, decision.reason,
                )

        return self._build_coordinator_data()

    # ------------------------------------------------------------------
    # Power state collection
    # ------------------------------------------------------------------

    def _track_sensor_availability(
        self,
        entity_id: str | None,
        value: float | None,
    ) -> None:
        """Log WARNING on available→unavailable transition, INFO on recovery.

        Called from _collect_power_state for each required sensor. The
        _last_sensor_available dict on the coordinator tracks per-sensor
        state between cycles. A missing key means no prior observation:
        on that first observation, if the sensor is unavailable we log
        a warning (treating 'unknown prior state' as a transition from
        available).
        """
        if entity_id is None:
            return
        is_available = value is not None
        previous = self._last_sensor_available.get(entity_id)
        if previous is None:
            # First observation of this sensor. If it is unavailable on
            # the very first cycle (e.g., HA restarted while a sensor
            # was already down), treat that as a transition so the
            # operator sees it in the log.
            if not is_available:
                _LOGGER.warning(
                    "Required sensor %s is unavailable — excess calculation paused",
                    entity_id,
                )
            self._last_sensor_available[entity_id] = is_available
            return
        if previous and not is_available:
            _LOGGER.warning(
                "Required sensor %s became unavailable — excess calculation paused",
                entity_id,
            )
        elif not previous and is_available:
            _LOGGER.info(
                "Sensor %s is available again",
                entity_id,
            )
        self._last_sensor_available[entity_id] = is_available

    def _collect_power_state(self) -> PowerState:
        """Read power sensor entities and build a PowerState snapshot.

        Sensor-backed fields are ``float | None``: ``None`` signals
        that the underlying HA sensor was ``unavailable`` at sample
        time. Downstream code (optimizer, binary sensors, analytics
        call sites) must not treat ``None`` as ``0.0``.
        """
        data = self.config_entry.data

        # Required/optional sensor reads: do NOT collapse None to 0.0.
        # Power sensors are read with power=True so that kW/MW values are
        # automatically normalised to watts.
        pv_production: float | None = _parse_sensor_float(
            self.hass, data.get(CONF_PV_POWER), power=True,
        )
        self._track_sensor_availability(data.get(CONF_PV_POWER), pv_production)

        # Grid export/import: either separate entity or combined.
        grid_export: float | None = None
        grid_import: float | None = None
        import_export_entity = data.get(CONF_IMPORT_EXPORT)
        grid_export_entity = data.get(CONF_GRID_EXPORT)

        if import_export_entity:
            # Combined sensor: positive = export, negative = import.
            combined = _parse_sensor_float(
                self.hass, import_export_entity, power=True,
            )
            self._track_sensor_availability(import_export_entity, combined)
            if combined is None:
                grid_export = None
                grid_import = None
            else:
                grid_export = max(combined, 0.0)
                grid_import = abs(min(combined, 0.0))
        elif grid_export_entity:
            grid_export = _parse_sensor_float(
                self.hass, grid_export_entity, power=True,
            )
            self._track_sensor_availability(grid_export_entity, grid_export)
            grid_import = 0.0 if grid_export is not None else None

        load_power: float | None = _parse_sensor_float(
            self.hass, data.get(CONF_LOAD_POWER), power=True,
        )
        self._track_sensor_availability(data.get(CONF_LOAD_POWER), load_power)

        battery_soc = _parse_sensor_float(self.hass, data.get(CONF_BATTERY_SOC))

        # Battery power: either combined sensor or separate charge/discharge
        battery_power: float | None = None
        battery_discharge: float | None = None
        battery_power_entity = data.get(CONF_BATTERY_POWER)
        battery_charge_entity = data.get(CONF_BATTERY_CHARGE_POWER)
        battery_discharge_entity = data.get(CONF_BATTERY_DISCHARGE_POWER)

        if battery_power_entity:
            battery_power = _parse_sensor_float(
                self.hass, battery_power_entity, power=True,
            )
        elif battery_charge_entity or battery_discharge_entity:
            charge = _parse_sensor_float(self.hass, battery_charge_entity, power=True)
            discharge = _parse_sensor_float(self.hass, battery_discharge_entity, power=True)
            # A missing reading is not 0 W, unless the battery does the opposite
            # (clearly: an idle battery may read a few watts)
            if (charge is not None or (discharge or 0.0) > 50 or not battery_charge_entity) and (
                discharge is not None or (charge or 0.0) > 50 or not battery_discharge_entity
            ):
                battery_power = (charge or 0.0) - (discharge or 0.0)
            elif battery_discharge_entity:
                battery_discharge = discharge

        # Calculate excess. Branch selection is topology-based and identical
        # to the hybrid fix; None-handling is added within each branch body.
        # See the branch behaviour table in the design spec.
        has_battery = (
            data.get(CONF_BATTERY_POWER) is not None
            or data.get(CONF_BATTERY_CHARGE_POWER) is not None
            or data.get(CONF_BATTERY_DISCHARGE_POWER) is not None
        )

        excess_power: float | None
        if import_export_entity:
            if grid_export is None or grid_import is None:
                excess_power = None
            else:
                excess_power = grid_export - grid_import
        elif has_battery and load_power is not None and load_power > 0:
            # Hybrid branch: requires pv_production; load_power is guaranteed
            # non-None by the predicate.
            excess_power = (
                pv_production - load_power if pv_production is not None else None
            )
        elif grid_export_entity:
            if grid_export is None:
                # Nuance 1a: grid_export is the user's configured truth source.
                # Do not fall through — return None to surface the outage.
                excess_power = None
            elif grid_export > 0:
                excess_power = grid_export
            else:
                # grid_export == 0: fallback to pv - load. Requires both.
                if (
                    pv_production is not None
                    and load_power is not None
                    and load_power > 0
                ):
                    excess_power = pv_production - load_power
                elif pv_production is not None and not data.get(CONF_LOAD_POWER):
                    # No sensor shows import. What is known: the managed loads
                    # alone draw more than the sun gives, or nothing is missing.
                    excess_power = min(pv_production - self._managed_draw(), 0.0)
                else:
                    excess_power = None
        elif load_power is not None and load_power > 0:
            # Load-only branch: requires pv_production.
            excess_power = (
                pv_production - load_power if pv_production is not None else None
            )
        else:
            # Load sensor configured but unavailable: an outage, so unknown.
            # Otherwise neither grid nor load is configured (misconfiguration)
            # or the load reads 0.
            excess_power = (
                None if data.get(CONF_LOAD_POWER) and load_power is None else 0.0
            )

        return PowerState(
            pv_production=pv_production,
            grid_export=grid_export,
            grid_import=grid_import,
            load_power=load_power,
            excess_power=excess_power,
            battery_soc=battery_soc,
            battery_power=battery_power,
            ev_soc=None,
            timestamp=datetime.now(),
            battery_discharge=battery_discharge,
        )

    def _appliance_draw(self, config: ApplianceConfig, state: ApplianceState | None) -> float:
        """Watts an appliance draws now: measured, else from its current, else nominal."""
        if state is None or not state.is_on or self.optimizer._asleep(config, state):
            return 0.0
        if state.current_power > 0 or _parse_sensor_float(
            self.hass, config.actual_power_entity, power=True
        ) is not None:
            return state.current_power
        if config.dynamic_current and state.current_amperage is not None:
            return state.current_amperage * self.optimizer.grid_voltage * max(config.phases, 1)
        return config.nominal_power

    def _managed_draw(self) -> float:
        """Watts drawn by the managed appliances that are switched on at this moment."""
        total = 0.0
        for config in self._last_appliance_configs:
            state = self.appliance_states.get(config.id)
            switch = self.hass.states.get(config.entity_id)
            # The stored state is from the last cycle, before its switching
            is_on = switch is not None and (
                self._previous_is_on.get(config.id, False) if switch.state in _UNAVAILABLE_STATES
                else switch.state not in _OFF_STATES
            )
            if state is not None and is_on:
                # ...and the optimizer adds back what it reads now
                measured = _parse_sensor_float(self.hass, config.actual_power_entity, power=True)
                total += self._appliance_draw(config, dataclasses.replace(
                    state, is_on=True, current_power=measured or 0.0,
                    power_unavailable=bool(config.actual_power_entity) and measured is None,
                    ev_charging=parse_ev_charging(self.hass, config.ev_charging_entity)
                    if config.ev_charging_entity else None,
                    current_amperage=_parse_sensor_float(self.hass, config.current_entity),
                ))
        return total

    # ------------------------------------------------------------------
    # Appliance configuration
    # ------------------------------------------------------------------

    def seed_runtime_settings(self) -> None:
        """Load the settings the number entities can change from the subentries.

        Runs at setup and again after each subentry update, so a change made
        in the appliance form takes effect without a reload. The number
        entities save to the subentry too: it always holds the latest edit.
        """
        subentries = getattr(self.config_entry, "subentries", {})
        for subentry_id, subentry in subentries.items():
            d = subentry.data
            saved_priority = d.get(CONF_APPLIANCE_PRIORITY, 500)
            self.appliance_priorities[subentry_id] = saved_priority
            # Seed only when the key exists; absence means "no override" —
            # the read path falls through to subentry.data.
            for key, runtime in (
                (CONF_MIN_DAILY_RUNTIME, self.appliance_min_daily_runtime),
                (CONF_MAX_DAILY_RUNTIME, self.appliance_max_daily_runtime),
                (CONF_MIN_BATTERY_SOC_START, self.appliance_min_battery_soc_start),
            ):
                if key in d:
                    runtime[subentry_id] = d[key]
                else:
                    runtime.pop(subentry_id, None)
            saved_interval = d.get(CONF_SWITCH_INTERVAL, DEFAULT_SWITCH_INTERVAL)
            # Clamp to minimum of 5s to protect against legacy configs that may have stored 0
            self.appliance_switch_intervals[subentry_id] = int(max(5, saved_interval))
            self.appliance_restart_intervals[subentry_id] = d.get(CONF_RESTART_INTERVAL)
            self.appliance_battery_assist_max_share[subentry_id] = float(
                d.get(CONF_BATTERY_ASSIST_MAX_SHARE, DEFAULT_BATTERY_ASSIST_MAX_SHARE)
            )
            self.appliance_battery_assist_min_soc[subentry_id] = float(
                d.get(CONF_BATTERY_ASSIST_MIN_SOC, DEFAULT_BATTERY_ASSIST_MIN_SOC)
            )

    def _min_battery_soc_start(self, subentry_id: str, sub_data: Any) -> float | None:
        """Start-gate threshold: runtime dict first, then subentry.data; None and 0 mean gate off."""
        value = self.appliance_min_battery_soc_start.get(
            subentry_id, sub_data.get(CONF_MIN_BATTERY_SOC_START)
        )
        if value is None or value <= 0:
            return None
        return value

    def _get_appliance_configs(self) -> list[ApplianceConfig]:
        """Convert config entry subentries to ApplianceConfig list."""
        configs: list[ApplianceConfig] = []

        # Subentries are stored in config_entry.subentries (HA 2024.12+)
        subentries = getattr(self.config_entry, "subentries", {})
        for subentry_id, subentry in subentries.items():
            sub_data = subentry.data
            min_runtime_min = self.appliance_min_daily_runtime.get(
                subentry_id, sub_data.get(CONF_MIN_DAILY_RUNTIME)
            )
            max_runtime_min = self.appliance_max_daily_runtime.get(
                subentry_id, sub_data.get(CONF_MAX_DAILY_RUNTIME)
            )
            deadline_str = sub_data.get(CONF_SCHEDULE_DEADLINE)
            max_activations = sub_data.get(CONF_MAX_DAILY_ACTIVATIONS)
            if max_activations is not None:
                max_activations = int(max_activations)

            # Use runtime overrides from entity controls if available,
            # otherwise fall back to config entry data
            priority = self.appliance_priorities.get(
                subentry_id, sub_data.get(CONF_APPLIANCE_PRIORITY, 500)
            )
            override_active = self.appliance_overrides.get(subentry_id, False)
            is_enabled = self.appliance_enabled.get(subentry_id, True)

            # Skip disabled appliances unless they have an active override
            if not is_enabled and not override_active:
                continue

            # Skip appliances with no entity configured
            entity_id = sub_data.get(CONF_APPLIANCE_ENTITY, "")
            if not entity_id:
                _LOGGER.warning(
                    "Appliance %s has no entity configured, skipping",
                    sub_data.get(CONF_APPLIANCE_NAME, subentry_id),
                )
                continue

            # Clamp switch_interval to minimum of 5s to protect against
            # legacy configs that may have stored 0
            switch_interval = int(max(
                5, sub_data.get(CONF_SWITCH_INTERVAL, DEFAULT_SWITCH_INTERVAL)
            ))
            # Update runtime stored value
            self.appliance_switch_intervals[subentry_id] = switch_interval
            self.appliance_restart_intervals[subentry_id] = sub_data.get(
                CONF_RESTART_INTERVAL
            )

            config = ApplianceConfig(
                id=subentry_id,
                name=sub_data.get(CONF_APPLIANCE_NAME, f"Appliance {subentry_id}"),
                entity_id=entity_id,
                priority=priority,
                phases=int(sub_data.get(CONF_PHASES, 1)),
                nominal_power=sub_data.get(CONF_NOMINAL_POWER, 0.0),
                actual_power_entity=sub_data.get(CONF_ACTUAL_POWER_ENTITY),
                dynamic_current=sub_data.get(CONF_DYNAMIC_CURRENT, False),
                current_entity=sub_data.get(CONF_CURRENT_ENTITY),
                min_current=sub_data.get(CONF_MIN_CURRENT, 6.0),
                max_current=sub_data.get(CONF_MAX_CURRENT, 16.0),
                ev_soc_entity=sub_data.get(CONF_EV_SOC_ENTITY),
                ev_connected_entity=sub_data.get(CONF_EV_CONNECTED_ENTITY),
                ev_charging_entity=sub_data.get(CONF_EV_CHARGING_ENTITY),
                ev_home_entity=sub_data.get(CONF_EV_HOME_ENTITY),
                ev_target_soc=_resolve_ev_target_soc(self.hass, sub_data),
                is_big_consumer=sub_data.get(CONF_IS_BIG_CONSUMER, False),
                battery_max_discharge_override=sub_data.get(
                    CONF_BATTERY_DISCHARGE_OVERRIDE
                ),
                on_only=sub_data.get(CONF_ON_ONLY, False),
                min_daily_runtime=(
                    timedelta(minutes=min_runtime_min) if min_runtime_min is not None else None
                ),
                max_daily_runtime=(
                    timedelta(minutes=max_runtime_min) if max_runtime_min is not None else None
                ),
                schedule_deadline=_parse_time_string(deadline_str),
                start_after=_parse_time_string(sub_data.get(CONF_START_AFTER)),
                end_before=_parse_time_string(sub_data.get(CONF_END_BEFORE)),
                min_battery_soc_start=self._min_battery_soc_start(subentry_id, sub_data),
                switch_interval=switch_interval,
                restart_interval=sub_data.get(CONF_RESTART_INTERVAL),
                allow_grid_supplement=sub_data.get(CONF_ALLOW_GRID_SUPPLEMENT, False),
                **self._battery_assist_fields(subentry_id),
                max_grid_power=sub_data.get(CONF_MAX_GRID_POWER),
                cheap_grid_target_current=sub_data.get(CONF_CHEAP_GRID_TARGET_CURRENT),
                cheap_price_threshold=sub_data.get(CONF_CHEAP_PRICE_THRESHOLD),
                averaging_window=sub_data.get(CONF_AVERAGING_WINDOW),
                requires_appliance=sub_data.get(CONF_REQUIRES_APPLIANCE),
                helper_only=sub_data.get(CONF_HELPER_ONLY, False),
                protect_from_preemption=sub_data.get(CONF_PROTECT_FROM_PREEMPTION, False),
                current_step=sub_data.get(CONF_CURRENT_STEP, 0.1),
                override_active=override_active,
                max_daily_activations=max_activations,
                on_threshold=sub_data.get(CONF_ON_THRESHOLD),
                completion_power_threshold=sub_data.get(CONF_COMPLETION_POWER_THRESHOLD),
                dynamic_current_interval=int(max(
                    0, sub_data.get(
                        CONF_DYNAMIC_CURRENT_INTERVAL, DEFAULT_DYNAMIC_CURRENT_INTERVAL
                    )
                )),
                dynamic_current_min_delta=max(
                    0.0, sub_data.get(
                        CONF_DYNAMIC_CURRENT_MIN_DELTA, DEFAULT_DYNAMIC_CURRENT_MIN_DELTA
                    )
                ),
                dynamic_current_decrease_bypass=sub_data.get(
                    CONF_DYNAMIC_CURRENT_DECREASE_BYPASS,
                    DEFAULT_DYNAMIC_CURRENT_DECREASE_BYPASS,
                ),
            )
            configs.append(config)

        # Derive "needed by others" set: any appliance referenced by another
        # appliance's requires_appliance must bypass switch-interval cooldown
        # in _apply_decisions so it can respond promptly to dependent state
        # transitions. See 2026-04-09-helper-only-hardening-design.md.
        self._needed_by_others = {
            c.requires_appliance
            for c in configs
            if c.requires_appliance
        }

        # Clean up stale entries from all tracking dicts for removed appliances.
        # Use ALL subentry IDs (not just configs) so disabled appliances keep
        # their appliance_enabled[id] = False entry instead of being re-enabled.
        active_ids = set(subentries.keys())
        for d in (
            self._last_state_change,
            self._last_applied_current,
            self._last_current_change_ts,
            self._activations_today,
            self._previous_is_on,
            self.appliance_enabled,
            self.appliance_overrides,
            self.appliance_battery_assist,
            self.appliance_battery_assist_max_share,
            self.appliance_battery_assist_min_soc,
            self.appliance_priorities,
            self.appliance_min_daily_runtime,
            self.appliance_max_daily_runtime,
            self.appliance_min_battery_soc_start,
        ):
            stale = [k for k in d if k not in active_ids]
            for k in stale:
                del d[k]

        return configs

    def _get_appliance_states(
        self, configs: list[ApplianceConfig]
    ) -> dict[str, ApplianceState]:
        """Read current state of each controlled appliance entity."""
        states: dict[str, ApplianceState] = {}

        for config in configs:
            entity_state = self.hass.states.get(config.entity_id)
            is_on = False
            if entity_state is not None:
                is_on = entity_state.state not in _OFF_STATES and entity_state.state not in _UNAVAILABLE_STATES

            # Detect off→on physical transition (Bug A from 2026-04-09
            # incident spec). activations_today is incremented based on
            # observed physical state, not on service-call intent. Protects
            # against devices that accept the command but fail to engage
            # (e.g., Sonoff relay with delayed state callbacks).
            # An unavailable switch says nothing: keep the last known state, so
            # that a running device coming back is not counted as started.
            prev_is_on = self._previous_is_on.get(config.id)
            if prev_is_on is False and is_on is True:
                self._activations_today[config.id] = (
                    self._activations_today.get(config.id, 0) + 1
                )
            if entity_state is not None and entity_state.state not in _UNAVAILABLE_STATES:
                self._previous_is_on[config.id] = is_on

            measured = _parse_sensor_float(self.hass, config.actual_power_entity, power=True)
            current_power = measured or 0.0
            power_unavailable = bool(config.actual_power_entity) and measured is None

            current_amperage: float | None = None
            if config.current_entity:
                current_amperage = _parse_sensor_float(
                    self.hass, config.current_entity
                )

            ev_connected: bool | None = None
            if config.ev_connected_entity:
                ev_connected = _parse_sensor_bool(
                    self.hass, config.ev_connected_entity
                )

            ev_charging: bool | None = None
            if config.ev_charging_entity:
                ev_charging = parse_ev_charging(
                    self.hass, config.ev_charging_entity
                )

            ev_soc: float | None = None
            if config.ev_soc_entity:
                ev_soc = _parse_sensor_float(self.hass, config.ev_soc_entity)

            ev_at_home: bool | None = None
            if config.ev_home_entity:
                home_state = self.hass.states.get(config.ev_home_entity)
                if home_state is not None and home_state.state.lower() not in _UNAVAILABLE_STATES:
                    ev_at_home = home_state.state.lower() not in _AWAY_STATES

            # Retrieve and update runtime from stored state
            previous = self.appliance_states.get(config.id)
            runtime_today = previous.runtime_today if previous else timedelta()
            energy_today = previous.energy_today if previous else 0.0

            # Increment runtime and energy if the appliance is currently ON
            if is_on and previous is not None:
                cycle_seconds = self.update_interval.total_seconds()
                # Gate runtime on actual power when completion threshold is configured
                counts_as_running = (
                    config.completion_power_threshold is None
                    or current_power >= config.completion_power_threshold
                )
                if counts_as_running:
                    runtime_today += timedelta(seconds=cycle_seconds)
                # Energy in kWh: power(W) * time(h)
                power_for_energy = (
                    current_power if current_power > 0
                    else (0.0 if config.actual_power_entity else config.nominal_power)
                )
                energy_today += (power_for_energy * cycle_seconds) / 3600 / 1000

            # Seed last_state_change for appliances that are ON but have no
            # recorded change time (e.g. after a reload) to prevent immediate
            # switching that would violate the switch interval constraint.
            if is_on and config.id not in self._last_state_change:
                self._last_state_change[config.id] = datetime.now()

            # Mirror the apply-phase cooldown timer. The state field must
            # track self._last_state_change (authoritative, updated whenever
            # a decision is applied) or the status sensor's "switch deferred"
            # suffix and the EV grace-period logic would always see None.
            last_state_change = self._last_state_change.get(
                config.id, previous.last_state_change if previous else None
            )

            state = ApplianceState(
                appliance_id=config.id,
                is_on=is_on,
                current_power=current_power,
                power_unavailable=power_unavailable,
                current_amperage=current_amperage,
                runtime_today=runtime_today,
                energy_today=energy_today,
                last_state_change=last_state_change,
                ev_connected=ev_connected,
                ev_soc=ev_soc,
                ev_charging=ev_charging,
                activations_today=self._activations_today.get(config.id, 0),
                ev_at_home=ev_at_home,
            )
            states[config.id] = state

        # Preserve state for disabled appliances so runtime/energy sensors
        # don't go unavailable and don't reset to zero when re-enabled.
        # Refresh is_on and current_power from actual HA entities so the
        # Active and Power sensors stay accurate even when disabled.
        subentries = getattr(self.config_entry, "subentries", {})
        for sub_id in subentries:
            if sub_id not in states and sub_id in self.appliance_states:
                old = self.appliance_states[sub_id]
                sub_data = subentries[sub_id].data

                # Refresh is_on from the actual switch entity
                entity_id = sub_data.get(CONF_APPLIANCE_ENTITY, "")
                entity_state = self.hass.states.get(entity_id) if entity_id else None
                is_on = (
                    entity_state is not None
                    and entity_state.state not in _OFF_STATES
                    and entity_state.state not in _UNAVAILABLE_STATES
                )

                # Refresh current_power from the actual power sensor
                power_entity = sub_data.get(CONF_ACTUAL_POWER_ENTITY)
                current_power = (
                    _parse_sensor_float(self.hass, power_entity, power=True)
                    or 0.0
                ) if power_entity else 0.0

                states[sub_id] = ApplianceState(
                    appliance_id=old.appliance_id,
                    is_on=is_on,
                    current_power=current_power,
                    current_amperage=old.current_amperage,
                    runtime_today=old.runtime_today,
                    energy_today=old.energy_today,
                    last_state_change=old.last_state_change,
                    ev_connected=old.ev_connected,
                    ev_soc=old.ev_soc,
                    ev_charging=old.ev_charging,
                    activations_today=old.activations_today,
                    ev_at_home=old.ev_at_home,
                )

        self.appliance_states = states
        self._schedule_daily_save()
        return states

    # ------------------------------------------------------------------
    # Tariff
    # ------------------------------------------------------------------

    def _get_tariff_info(self) -> TariffInfo:
        """Use the configured tariff provider to get current tariff info."""
        data = self.config_entry.data

        # Build state dict for entities the tariff provider needs
        ha_states: dict[str, dict] = {}
        price_entity = data.get(CONF_PRICE_SENSOR)
        if price_entity:
            state_dict = _entity_state_dict(self.hass, price_entity)
            if state_dict:
                ha_states[price_entity] = state_dict

        cheap_threshold = data.get(CONF_CHEAP_PRICE_THRESHOLD, 0.0)
        battery_charge_threshold = data.get(CONF_BATTERY_CHARGE_PRICE_THRESHOLD, 0.0)

        # Feed-in tariff: from sensor or static value
        feed_in = data.get(CONF_FEED_IN_TARIFF, 0.0)
        fit_sensor = data.get(CONF_FEED_IN_TARIFF_SENSOR)
        if fit_sensor:
            fit_val = _parse_sensor_float(self.hass, fit_sensor)
            if fit_val is not None:
                feed_in = fit_val

        return self._tariff_provider.get_tariff_info(
            states=ha_states,
            cheap_price_threshold=cheap_threshold,
            battery_charge_price_threshold=battery_charge_threshold,
            feed_in_tariff=feed_in,
        )

    # ------------------------------------------------------------------
    # Planner
    # ------------------------------------------------------------------

    async def _run_planner(self) -> None:
        """Run the planner to generate a new plan."""
        if self._forecast_provider is None:
            _LOGGER.debug("No forecast provider configured, skipping planner")
            return

        data = self.config_entry.data

        # Gather forecast data
        forecast_entity = data.get(CONF_FORECAST_SENSOR, "")
        ha_states: dict[str, dict] = {}
        if forecast_entity:
            state_dict = _entity_state_dict(self.hass, forecast_entity)
            if state_dict:
                ha_states[forecast_entity] = state_dict

        try:
            forecast_data = self._forecast_provider.get_forecast(ha_states)
        except Exception as err:
            _LOGGER.warning("Forecast provider error: %s", err)
            return

        # If a separate tomorrow sensor is configured, use its state as tomorrow_total_kwh
        tomorrow_entity = data.get(CONF_FORECAST_TOMORROW_SENSOR)
        if tomorrow_entity and forecast_data.tomorrow_total_kwh is None:
            tomorrow_val = _parse_sensor_float(self.hass, tomorrow_entity)
            if tomorrow_val is not None:
                forecast_data = ForecastData(
                    remaining_today_kwh=forecast_data.remaining_today_kwh,
                    hourly_breakdown=forecast_data.hourly_breakdown,
                    tomorrow_total_kwh=tomorrow_val,
                )

        try:
            tariff_info = self._get_tariff_info()
        except Exception as err:
            _LOGGER.warning("Planner: tariff provider error, using defaults: %s", err)
            tariff_info = TariffInfo(current_price=float("inf"), feed_in_tariff=0.0, cheap_price_threshold=0.0, battery_charge_price_threshold=0.0)
        appliance_configs = self._get_appliance_configs()

        # Battery config
        battery_config = self._get_battery_config()
        battery_soc = _parse_sensor_float(self.hass, data.get(CONF_BATTERY_SOC))
        export_limit = data.get(CONF_EXPORT_LIMIT)

        try:
            self.current_plan = self.planner.create_plan(
                forecast=forecast_data,
                tariff=tariff_info,
                appliances=appliance_configs,
                battery_config=battery_config,
                current_soc=battery_soc,
                export_limit=export_limit,
            )
            _LOGGER.debug(
                "Planner generated plan with %d entries, confidence %.2f",
                len(self.current_plan.entries),
                self.current_plan.confidence,
            )
        except Exception as err:
            _LOGGER.error("Planner error: %s", err)

    def _get_battery_config(self) -> BatteryConfig | None:
        """Build BatteryConfig from config entry data if battery is configured."""
        data = self.config_entry.data
        capacity = data.get(CONF_BATTERY_CAPACITY)
        if not capacity:
            return None

        target_soc = data.get(CONF_BATTERY_TARGET_SOC, 100.0)
        target_time_str = data.get(CONF_BATTERY_TARGET_TIME, "16:00")
        target_time = _parse_time_string(target_time_str) or time(16, 0)

        # Use runtime battery_strategy (from select entity) instead of config data
        try:
            strategy = BatteryStrategy(self.battery_strategy)
        except ValueError:
            strategy = BatteryStrategy.BALANCED

        return BatteryConfig(
            capacity_kwh=capacity,
            max_discharge_entity=data.get(CONF_BATTERY_MAX_DISCHARGE_ENTITY),
            max_discharge_default=data.get(CONF_BATTERY_MAX_DISCHARGE_DEFAULT),
            target_soc=target_soc,
            target_time=target_time,
            strategy=strategy,
            allow_grid_charging=data.get(CONF_ALLOW_GRID_CHARGING, False),
        )

    # ------------------------------------------------------------------
    # Safety brake: Grid cap and PV drop detection
    # ------------------------------------------------------------------

    def _apply_safety_brake(self, result: OptimizerResult, power_state: PowerState) -> None:
        """Check for emergency conditions and override optimizer decisions.

        Two triggers:
        1. The grid import cap: dynamic currents are limited to what fits under
           it and held there (see _limit_to_grid_cap). Physical grid-limit
           protection: applied even to manually overridden appliances (an
           override accepts grid draw, not grid overload).
        2. PV production drops suddenly -> reduce EV currents to minimum.
           Requires the drop to PERSIST across SAFETY_BRAKE_PV_DROP_MIN_SAMPLES
           consecutive samples so a transient cloud dip doesn't trip it, and
           skips manually overridden appliances (an override is an explicit
           "charge anyway" command).

        Trigger 2 additionally requires the grid-cap trigger to be enabled
        (grid_import_cap_w > 0): it only ever fires when the drop already
        causes real grid import, which only matters when a cap is being
        enforced. Disabling the cap therefore disables PV-drop detection too
        (they are not independently toggleable) — set grid_import_cap_w > 0
        to enable the brake as a whole.
        """
        grid_import_cap_w = self.config_entry.data.get(
            CONF_GRID_IMPORT_CAP_W, DEFAULT_GRID_IMPORT_CAP_W
        )
        if grid_import_cap_w <= 0:
            return
        self._brake_on_pv_drop(result, power_state, grid_import_cap_w)
        self._limit_to_grid_cap(result, power_state, grid_import_cap_w)

    def _brake_on_pv_drop(
        self, result: OptimizerResult, power_state: PowerState, grid_import_cap_w: float,
    ) -> None:
        """Reduce EV currents to minimum when PV output collapsed and the grid fills in."""
        threshold = self.config_entry.data.get(
            CONF_PV_DROP_THRESHOLD_W, DEFAULT_PV_DROP_THRESHOLD_W
        )
        lookback_idx = SAFETY_BRAKE_PV_DROP_MIN_SAMPLES
        if threshold <= 0 or len(self.power_history) <= lookback_idx:
            return
        # Compare current PV to what it was N samples ago. Without import there
        # is no risk of grid overload: the optimizer adjusts the current itself.
        # An unavailable PV sensor is not a drop to 0 W.
        past_pv = self.power_history[-lookback_idx - 1].pv_production
        pv_production = power_state.pv_production
        grid_import = power_state.grid_import or 0.0
        if (
            past_pv is None or pv_production is None or grid_import <= 0
            or past_pv - pv_production <= threshold
        ):
            return
        _LOGGER.warning(
            "Safety brake activated: PV drop detected, %.0fW (%d samples ago) -> %.0fW "
            "(threshold: %.0fW). Grid import: %.0fW (cap: %.0fW). Reducing EV currents to minimum.",
            past_pv, lookback_idx, pv_production, threshold, grid_import, grid_import_cap_w,
        )
        for i, decision in enumerate(result.decisions):
            if decision.action not in (Action.SET_CURRENT, Action.ON):
                continue
            config = self._get_appliance_config_by_id(decision.appliance_id)
            if not config or not config.dynamic_current or config.override_active:
                continue
            min_current = config.min_current or 6.0
            state = self.appliance_states.get(config.id)
            if (
                decision.action == Action.ON
                or decision.target_current is None
                or decision.target_current > min_current
            ):
                # Must reach the device this cycle: the dynamic-current throttle
                # may not hold the reduction back. A start keeps to its own rules.
                result.decisions[i] = dataclasses.replace(
                    decision,
                    action=Action.SET_CURRENT,
                    target_current=min_current,
                    reason="Safety brake: PV drop detected - reduced to minimum current",
                    bypasses_cooldown=decision.bypasses_cooldown or state is None or state.is_on,
                )

    def _battery_discharge(self, power_state: PowerState) -> float | None:
        """Watts the home battery delivers; 0 without a battery, None if that is not measured."""
        data = self.config_entry.data
        if data.get(CONF_BATTERY_POWER) or data.get(CONF_BATTERY_DISCHARGE_POWER):
            if power_state.battery_power is None:
                return power_state.battery_discharge
            return max(-power_state.battery_power, 0.0)
        has_battery = any(data.get(key) for key in (
            CONF_BATTERY_CHARGE_POWER, CONF_BATTERY_SOC, CONF_BATTERY_MAX_DISCHARGE_ENTITY,
        ))
        return None if has_battery else 0.0

    def _derived_import(self, power_state: PowerState) -> float | None:
        """Import in W that the other sensors show, at least; None if they do not tell."""
        excess = power_state.excess_power
        discharge = self._battery_discharge(power_state)
        if excess is None or discharge is None:
            return None  # the battery may well cover it
        charge = 0.0
        if power_state.load_power and not power_state.grid_export:
            # What the sun does not put into the battery comes from the grid. Sensors
            # never match exactly: a small rest is no import.
            charge = max(power_state.battery_power or 0.0, 0.0)
            from_grid = charge - max(excess, 0.0)
            charge = from_grid if from_grid > max(0.1 * charge, 200.0) else 0.0
        return max(power_state.grid_import or 0.0, -excess - discharge, 0.0) + charge

    def _known_import(self, power_state: PowerState, cap_w: float) -> float | None:
        """Grid import in W, measured or else worked out from the other sensors.

        One of those may be late when a load starts or a cloud passes, and show
        import that is not there. A value above the cap has to last; until then
        it counts as the cap itself: nothing starts, and nothing stops either.
        The same goes for import that is possible but that no reading proves.
        """
        if self.config_entry.data.get(CONF_IMPORT_EXPORT):
            return power_state.grid_import
        proven, possible = self._note_import(power_state)
        if proven is None:
            return None
        confirm = max(1, math.ceil(DERIVED_IMPORT_CONFIRM_S / self.update_interval.total_seconds()))
        if proven > cap_w and any(x <= cap_w for x in self._imports[1:1 + confirm]):
            return cap_w
        return max(proven, min(possible, cap_w))

    def _note_import(self, power_state: PowerState) -> tuple[float | None, float]:
        """(proven, possible) import in W from the readings there are. Remembers the last complete ones."""
        if self._import_of is None or self._import_of[0] is not power_state:
            self._import_of = (power_state, *self._work_out_import(power_state))
        return self._import_of[1:]

    def _work_out_import(self, power_state: PowerState) -> tuple[float | None, float]:
        data = self.config_entry.data
        measured = power_state.grid_import
        discharge = self._battery_discharge(power_state)
        if discharge is None and not (data.get(CONF_BATTERY_POWER) or data.get(CONF_BATTERY_DISCHARGE_POWER)):
            return measured, measured or 0.0  # never known: nothing to wait for
        excess = power_state.excess_power
        managed = self._managed_draw()
        last = self._last_import
        proven = self._derived_import(power_state)
        if proven is not None:
            self._imports = [proven, *self._imports[:5]]
        if excess is None:
            # The house is not known: the last import, and what the managed loads draw more since
            return measured or 0.0, math.inf if last is None else last[0] + managed - last[1]
        shortfall = max(-excess - (discharge or 0.0), 0.0)
        if proven is not None and (power_state.battery_power is not None or not (
            data.get(CONF_BATTERY_POWER) or data.get(CONF_BATTERY_CHARGE_POWER)
        )):
            self._last_import = (proven, managed, proven - shortfall, power_state.timestamp)
            return proven, proven
        # A battery reading is missing: it may not cover the shortfall, and may still charge from the grid
        charging = last[2] if last and excess <= 0 and _seconds_since(last[3]) < MAX_DROPOUT_S else 0.0
        return proven or 0.0, shortfall + charging

    def _is_applied(self, decision: ControlDecision, config: ApplianceConfig) -> bool:
        """Whether a switch decided this cycle really happens: no interval in the way, switch available."""
        state = self.appliance_states.get(config.id)
        switch = self.hass.states.get(config.entity_id)
        if state is None or switch is None or switch.state == STATE_UNAVAILABLE:
            return False
        return decision.bypasses_cooldown or not self.optimizer._held_by_interval(config, state)

    def _lost_discharge(self, power_state: PowerState, limit: float) -> float:
        """Watts the battery delivers now and would not with this discharge limit."""
        entity = self.hass.states.get(self.config_entry.data.get(CONF_BATTERY_MAX_DISCHARGE_ENTITY) or "")
        if entity is None or entity.state == STATE_UNAVAILABLE:
            return 0.0  # the limit cannot be set
        return max((self._battery_discharge(power_state) or 0.0) - limit, 0.0)

    def _import_without_switching(self, result: OptimizerResult, power_state: PowerState, grid_import: float) -> float:
        """Net import before the decisions, plus what the battery stops delivering because of them."""
        net = grid_import - (power_state.grid_export or 0.0)
        if grid_import <= 0 and (power_state.excess_power or 0.0) > 0:
            # A surplus without an export reading, or one the battery takes and leaves to a load
            net = min(net, -power_state.excess_power)
        action = result.battery_discharge_action
        if action.should_limit and action.max_discharge_watts is not None:
            net += self._lost_discharge(power_state, action.max_discharge_watts)
        return net

    def _optimize_until_starts_fit(
        self, optimize: Callable[[dict[str, str]], OptimizerResult], power_state: PowerState,
    ) -> OptimizerResult:
        """Run the optimizer; again without each start that cannot happen or exceeds the grid import cap.

        Again, not just a corrected decision: what an appliance needs (its
        dependency, the battery held back) and what had to stop for it follow
        from its start.
        """
        self._cap_stopped = {i for i in self._cap_stopped if (s := self.appliance_states.get(i)) and not s.is_on}

        def run(blocked_starts: dict[str, str]) -> OptimizerResult:
            result = optimize(blocked_starts)
            for i, decision in enumerate(result.decisions):
                # A deadline skips the restart interval, but not after a stop by the
                # cap: with a house load around it, it would start and stop in turns.
                if decision.appliance_id in self._cap_stopped and not decision.overrides_plan:
                    result.decisions[i] = dataclasses.replace(decision, bypasses_cooldown=False)
            return result

        result = run({})
        first_action = result.battery_discharge_action
        cap_w = self.config_entry.data.get(CONF_GRID_IMPORT_CAP_W, DEFAULT_GRID_IMPORT_CAP_W)
        grid_import = self._known_import(power_state, cap_w) if cap_w > 0 else None
        blocked: dict[str, str] = {}
        while True:
            start, reason = self._start_without_effect(result), "Waiting: cannot be switched on yet"
            if start in (None, *blocked) and grid_import is not None:
                start = self._start_over_cap(result, power_state, grid_import, cap_w)
                reason = f"Waiting: would exceed the grid import cap ({cap_w:.0f}W)"
            if start in (None, *blocked):
                break
            blocked[start] = reason
            result = run(blocked)
        if blocked and self._battery_discharge(power_state) is None and first_action.should_limit:
            # What the battery gives is not known. Released, it would hide the house
            # load, the start would seem to fit, and block the battery again.
            result.battery_discharge_action = first_action
        return result

    def _start_without_effect(self, result: OptimizerResult) -> str | None:
        """A start that is held back but would switch on the appliance it needs, or that cannot get it."""
        for decision in result.decisions:
            config = self._get_appliance_config_by_id(decision.appliance_id)
            if config is None or decision.action not in (Action.SET_CURRENT, Action.ON):
                continue
            state = self.appliance_states.get(config.id)
            needs = self.appliance_states.get(config.requires_appliance or "")
            needs_config = self._get_appliance_config_by_id(config.requires_appliance or "")
            if (
                state is None or state.is_on or config.override_active
                or needs is None or needs.is_on or needs_config is None
            ):
                continue
            needs_switch = self.hass.states.get(needs_config.entity_id)
            if (
                not self._is_applied(decision, config)
                or needs_switch is None or needs_switch.state == STATE_UNAVAILABLE
            ):
                return config.id
        return None

    def _start_over_cap(
        self, result: OptimizerResult, power_state: PowerState, grid_import: float, cap_w: float,
    ) -> str | None:
        """The highest-priority start that does not fit under the cap, None if all do.

        A start counts with the dependency it brings along, and may push
        lower-priority cars down to their minimum current. A manual override is
        a command: it starts anyway, and only its current is limited.
        """
        exceeded = grid_import > cap_w
        cap_w *= 1 - GRID_CAP_RAISE_MARGIN
        volts = self.optimizer.grid_voltage
        expected = self._import_without_switching(result, power_state, grid_import)
        room: list[tuple[int, float]] = []  # (priority, watts a car can be lowered by)
        starts: list[tuple[int, int, ApplianceConfig, ControlDecision]] = []
        for i, decision in enumerate(result.decisions):
            config = self._get_appliance_config_by_id(decision.appliance_id)
            state = self.appliance_states.get(decision.appliance_id)
            if config is None or state is None:
                continue
            draw = self._appliance_draw(config, state)
            if decision.action == Action.OFF:
                # Over the cap, a stop does not wait for the switch interval
                if exceeded or self._is_applied(decision, config):
                    expected -= draw
            elif state.is_on:
                if config.dynamic_current and draw > 0:
                    per_amp = volts * max(config.phases, 1)
                    planned = draw
                    if decision.target_current is not None and draw / per_amp > decision.target_current:
                        planned = decision.target_current * per_amp  # lowered anyway
                    expected += planned - draw
                    room.append((config.priority, max(planned - (config.min_current or 6.0) * per_amp, 0.0)))
            elif decision.action != Action.IDLE and self._is_applied(decision, config):
                starts.append((config.priority, i, config, decision))
        start_by_id = {config.id: (config, decision) for _, _, config, decision in starts}
        needed = {config.requires_appliance for config, _ in start_by_id.values()}
        counted: set[str] = set()

        def watts(config: ApplianceConfig, decision: ControlDecision) -> tuple[float, float]:
            """(least, planned) watts of a start."""
            if not config.dynamic_current:
                return config.nominal_power, config.nominal_power
            per_amp = volts * max(config.phases, 1)
            least = (config.min_current or 6.0) * per_amp
            return least, max((decision.target_current or config.max_current) * per_amp, least)

        for priority, _, config, decision in sorted(starts, key=lambda s: s[:2]):
            if config.id in needed:
                continue  # counted with the appliance that needs it
            least, planned = watts(config, decision)
            needs = config.requires_appliance
            while needs in start_by_id and needs not in counted:
                counted.add(needs)
                dep_config, dep_decision = start_by_id[needs]
                dep_least, dep_planned = watts(dep_config, dep_decision)
                least, planned = least + dep_least, planned + dep_planned
                needs = dep_config.requires_appliance
            lowered = sum(w for other, w in room if other > priority)
            if (
                not result.battery_discharge_action.should_limit and self._latest_tariff is not None
                and self.optimizer._grid_allowed(config, self._latest_tariff)
            ):
                # Once it runs, it counts as a load on cheap grid power and holds the battery back
                least += self._lost_discharge(power_state, 0.0)
            if not config.override_active and expected - lowered + least > cap_w:
                return config.id
            expected += planned
            if config.dynamic_current:
                room.append((priority, planned - least))
        return None

    def _limit_to_grid_cap(
        self, result: OptimizerResult, power_state: PowerState, cap_w: float,
    ) -> None:
        """Keep the grid import the decisions lead to under the cap.

        Looks at the import to expect after the decisions, not only at the
        present one: else a load cut back makes room, gets its full current
        again and exceeds the cap again, every other cycle. The lowest priority
        gives way first. A raise leaves GRID_CAP_RAISE_MARGIN free, so that
        small changes of the house load do not move the current.

        When cars at their minimum are not enough, the lowest priority stops,
        also with an unmet minimum runtime: the cap protects the connection.
        Starts that do not fit never get here (_optimize_until_starts_fit).
        """
        grid_import = self._known_import(power_state, cap_w)
        self._over_grid_cap = grid_import is not None and grid_import > cap_w
        if grid_import is None:
            return
        exceeded = self._over_grid_cap
        expected = self._import_without_switching(result, power_state, grid_import)
        cars = []
        for i, decision in enumerate(result.decisions):
            config = self._get_appliance_config_by_id(decision.appliance_id)
            if not config:
                continue
            state = self.appliance_states.get(config.id)
            running = state is not None and state.is_on
            draw = self._appliance_draw(config, state)
            if decision.action == Action.OFF:
                if exceeded:
                    # Over the cap now: a stop does not wait for the switch interval
                    decision = result.decisions[i] = dataclasses.replace(decision, bypasses_cooldown=True)
                if self._is_applied(decision, config):
                    expected -= draw
                continue
            if decision.action not in (Action.SET_CURRENT, Action.ON):
                continue
            if not running and not self._is_applied(decision, config):
                continue  # reserves nothing
            if not config.dynamic_current:
                if not running:
                    expected += config.nominal_power
                continue
            per_amp = self.optimizer.grid_voltage * max(config.phases, 1)
            present = 0.0
            if running:
                present = (
                    state.current_amperage if state.current_amperage is not None
                    else draw / per_amp
                )
            target = decision.target_current
            if decision.action == Action.ON or target is None:
                target = present if running else config.max_current
            if target > present:
                planned = target * per_amp
            elif target < present:
                planned = min(draw, target * per_amp)
            else:
                planned = draw  # it may well draw less than its setting
            if running and draw <= 0:
                planned = 0.0  # a sleeping car must not cost another one its power
            expected += planned - draw
            cars.append((i, config, running, per_amp, draw, present, target, planned))

        raise_cap = cap_w * (1 - GRID_CAP_RAISE_MARGIN)
        for i, config, running, per_amp, draw, present, target, planned in sorted(
            cars, key=lambda car: -car[1].priority
        ):
            decision = result.decisions[i]
            raising = target > present
            asleep = running and draw <= 0
            if exceeded and running and target < present:
                # Over the cap now: the throttle must not hold the reduction back
                decision = result.decisions[i] = dataclasses.replace(decision, bypasses_cooldown=True)
            # A sleeping car may wake at the current it is given
            wanted = expected + (target * per_amp if asleep and raising else 0.0)
            if wanted <= (raise_cap if raising else cap_w):
                if not raising:
                    self._cap_limited.discard(config.id)
                elif running and config.id in self._cap_limited:
                    # Room again after a limit: no emergency, so the
                    # dynamic-current throttle applies, for an override too.
                    result.decisions[i] = dataclasses.replace(decision, bypasses_cooldown=False)
                continue
            min_current = config.min_current or 6.0
            if not raising and draw <= min_current * per_amp:
                continue  # draws no more than at its minimum: nothing to gain
            others = expected - planned
            step = config.current_step or 1.0

            def fits(limit: float) -> float:
                return math.floor((limit - others) / per_amp / step) * step

            if raising and others + draw <= cap_w:
                amps = max(present, fits(raise_cap))
            else:
                amps = fits(cap_w)
            amps = max(min(amps, target), min_current)
            self._cap_limited.add(config.id)
            if decision.action == Action.SET_CURRENT and amps >= target:
                continue  # already at its minimum
            if not asleep:
                expected = others + (amps * per_amp if amps > present else min(draw, amps * per_amp))
            if exceeded:
                _LOGGER.warning(
                    "Safety brake activated: grid cap exceeded (grid_import=%.0fW, cap=%.0fW). "
                    "%s limited to %.1fA.",
                    grid_import, cap_w, config.name, amps,
                )
                reason = f"Safety brake: grid cap exceeded - limited to {amps:.1f}A"
            else:
                reason = f"Limited to {amps:.1f}A by the grid import cap ({cap_w:.0f}W)"
            result.decisions[i] = dataclasses.replace(
                decision,
                action=Action.SET_CURRENT,
                target_current=amps,
                reason=reason,
                # A reduction must reach the device this cycle. A raise may wait,
                # and a start keeps to its own rules.
                bypasses_cooldown=amps < present if running else decision.bypasses_cooldown,
            )

        if exceeded:
            self._stop_over_cap(result, grid_import, expected, cap_w)

    def _stop_over_cap(self, result: OptimizerResult, grid_import: float, expected: float, cap_w: float) -> None:
        """Stop running appliances until the import fits under the cap.

        Lowest priority first, but nothing that an appliance still running needs.
        """
        if self._cap_stop and self._cap_stop[0] == grid_import and _seconds_since(self._cap_stop[1]) < GRID_CAP_SETTLE_S:
            return  # the meter does not show the last stop yet
        running: dict[str, tuple[ApplianceConfig, int, float]] = {}
        for i, decision in enumerate(result.decisions):
            config = self._get_appliance_config_by_id(decision.appliance_id)
            if config is None or decision.action not in (Action.SET_CURRENT, Action.ON):
                continue
            state = self.appliance_states.get(config.id)
            if not (state is not None and state.is_on) and not self._is_applied(decision, config):
                continue  # does not start: it needs nothing
            draw = self._appliance_draw(config, state)
            if decision.target_current is not None:
                draw = min(draw, decision.target_current * self.optimizer.grid_voltage * max(config.phases, 1))
            running[config.id] = (config, i, draw)
        decided = {decision.appliance_id for decision in result.decisions}
        undecided = {
            config.requires_appliance for config in self._last_appliance_configs
            if config.id not in decided and (state := self.appliance_states.get(config.id)) and state.is_on
        }
        while expected > cap_w:
            needed = undecided | {config.requires_appliance for config, _, _ in running.values()}
            stoppable = [
                r for r in running.values()
                if r[2] > 0 and r[0].id not in needed and not r[0].on_only and not r[0].override_active
            ]
            if not stoppable:
                return
            config, i, draw = max(stoppable, key=lambda r: r[0].priority)
            del running[config.id]
            expected -= draw
            self._cap_stopped.add(config.id)
            self._cap_stop = (grid_import, datetime.now())
            result.decisions[i] = dataclasses.replace(
                result.decisions[i], action=Action.OFF, target_current=None, bypasses_cooldown=True,
                reason=f"Stopped: grid import above the cap ({cap_w:.0f}W)",
            )

    # ------------------------------------------------------------------
    # Apply decisions
    # ------------------------------------------------------------------

    async def _apply_decisions(self, result: OptimizerResult) -> list[str]:
        """Apply control decisions by calling HA services.

        Returns list of appliance_ids that were successfully changed.
        """
        if not self._enabled:
            _LOGGER.debug("Controller disabled, skipping all service calls")
            return []

        applied_ids: list[str] = []

        # Order decisions for dependency safety:
        # ON/SET_CURRENT: dependencies first (no requires_appliance), then dependents
        # OFF: dependents first (has requires_appliance), then dependencies
        def _dep_sort_key(d):
            cfg = self._get_appliance_config_by_id(d.appliance_id)
            has_dep = cfg.requires_appliance if cfg else None
            if d.action == Action.OFF:
                return (0 if has_dep else 1,)
            else:
                return (1 if has_dep else 0,)

        sorted_decisions = sorted(result.decisions, key=_dep_sort_key)

        for decision in sorted_decisions:
            if decision.action == Action.IDLE:
                continue

            # Skip disabled appliances (unless override is active)
            if not self.appliance_enabled.get(decision.appliance_id, True) and not self.appliance_overrides.get(decision.appliance_id, False):
                continue

            appliance_config = self._get_appliance_config_by_id(decision.appliance_id)
            if appliance_config is None:
                continue

            entity_id = appliance_config.entity_id
            domain = entity_id.split(".")[0] if "." in entity_id else "switch"

            # Check if entity exists before calling service
            current_state = self.hass.states.get(entity_id)
            if current_state is None:
                _LOGGER.warning("Entity %s not found in HA, skipping", entity_id)
                continue

            # Check if state actually needs to change
            is_on = current_state.state not in _OFF_STATES and current_state.state not in _UNAVAILABLE_STATES
            if decision.action == Action.ON and is_on:
                _LOGGER.debug(
                    "Skipping %s for %s (%s): already on",
                    decision.action, appliance_config.name, entity_id,
                )
                continue  # Already on, skip
            if decision.action == Action.OFF and not is_on:
                _LOGGER.debug(
                    "Skipping %s for %s (%s): already off",
                    decision.action, appliance_config.name, entity_id,
                )
                continue  # Already off, skip

            # Check switch interval (only for ON/OFF transitions, not current adjustments)
            # Skip switch interval for safety/constraint decisions that should
            # act immediately. The optimizer marks these via the
            # `bypasses_cooldown` flag on ControlDecision (set on the seven
            # safety-OFF sites: max daily runtime, max daily activations,
            # EV not connected, EV SoC target reached, outside operating
            # window, battery SoC protection — both big-consumer and
            # appliance shed paths). Previously this used substring matching
            # on `decision.reason`, which broke silently any time a reason
            # string was reworded; the structured flag is the source of truth.
            # Bypass cooldown for:
            # (1) decisions with bypasses_cooldown=True (safety-OFF sites), OR
            # (2) appliances referenced by another appliance's requires_appliance
            #     (they may need to respond promptly to dependent transitions —
            #     see 2026-04-09-helper-only-hardening-design.md Bug C).
            is_needed_by_others = decision.appliance_id in self._needed_by_others
            if not decision.bypasses_cooldown and not is_needed_by_others:
                if decision.action != Action.SET_CURRENT or not is_on:
                    last_change = self._last_state_change.get(decision.appliance_id)
                    if last_change is not None:
                        elapsed = _seconds_since(last_change)
                        # Direction-aware cooldown: a shed-OFF on a running
                        # appliance is gated by switch_interval (hold-after-start);
                        # a re-enable of an OFF appliance is gated by
                        # restart_interval, which falls back to switch_interval
                        # when unset so existing configs behave identically.
                        interval = appliance_config.switch_interval
                        if not is_on and appliance_config.restart_interval is not None:
                            interval = appliance_config.restart_interval
                        if elapsed < interval:
                            _LOGGER.debug(
                                "Skipping %s for %s (%s): switch interval not elapsed "
                                "(%.0fs of %ds)",
                                decision.action, appliance_config.name, entity_id,
                                elapsed, interval,
                            )
                            continue  # Too soon to change

            try:
                if decision.action == Action.ON:
                    try:
                        async with asyncio.timeout(10):
                            await self.hass.services.async_call(
                                domain, "turn_on", {"entity_id": entity_id},
                                blocking=True,
                            )
                    except (TimeoutError, Exception) as err:
                        _LOGGER.error("Failed to turn on %s: %s", appliance_config.name, err)
                        continue
                elif decision.action == Action.OFF:
                    try:
                        async with asyncio.timeout(10):
                            await self.hass.services.async_call(
                                domain, "turn_off", {"entity_id": entity_id},
                                blocking=True,
                            )
                    except (TimeoutError, Exception) as err:
                        _LOGGER.error("Failed to turn off %s: %s", appliance_config.name, err)
                        continue
                    self._last_applied_current.pop(decision.appliance_id, None)
                    self._last_current_change_ts.pop(decision.appliance_id, None)
                elif decision.action == Action.SET_CURRENT:
                    # For dynamic current, set the current entity if available
                    if (
                        appliance_config.current_entity
                        and decision.target_current is not None
                    ):
                        last_applied = self._device_value(
                            decision.appliance_id,
                            appliance_config.current_entity,
                            self._last_applied_current.get(decision.appliance_id),
                            self._last_current_change_ts.get(decision.appliance_id),
                            tolerance=1.0,
                            give_up=not self._over_grid_cap,
                        )
                        # H3: Skip entirely if same current already applied and appliance is on
                        if is_on and decision.target_current == last_applied:
                            _LOGGER.debug(
                                "Skipping SET_CURRENT for %s: current %.1fA already applied",
                                appliance_config.name, decision.target_current,
                            )
                            continue

                        # Dynamic-current change throttle (issue #41): rate-limit
                        # current rewrites on an already-running appliance to avoid
                        # exhausting EV-charger API command quotas. Reductions can be
                        # configured to bypass the throttle so battery-less setups
                        # don't import from the grid while clouds pass.
                        # `bypasses_cooldown` decisions (manual override, deadline
                        # must-run) are explicit "act now" commands and skip the
                        # throttle entirely so they take effect immediately.
                        if is_on and last_applied is not None and not decision.bypasses_cooldown:
                            delta = abs(decision.target_current - last_applied)
                            is_decrease = decision.target_current < last_applied
                            bypass = is_decrease and appliance_config.dynamic_current_decrease_bypass
                            if not bypass:
                                min_delta = appliance_config.dynamic_current_min_delta
                                if min_delta > 0 and delta < min_delta:
                                    _LOGGER.debug(
                                        "Skipping SET_CURRENT for %s: change %.2fA < min delta %.2fA",
                                        appliance_config.name, delta, min_delta,
                                    )
                                    continue
                                interval = appliance_config.dynamic_current_interval
                                if interval > 0:
                                    last_ts = self._last_current_change_ts.get(decision.appliance_id)
                                    if last_ts is not None:
                                        elapsed = _seconds_since(last_ts)
                                        if elapsed < interval:
                                            _LOGGER.debug(
                                                "Skipping SET_CURRENT for %s: interval not elapsed "
                                                "(%.0fs of %ds)",
                                                appliance_config.name, elapsed, interval,
                                            )
                                            continue

                        current_domain = (
                            appliance_config.current_entity.split(".")[0]
                            if "." in appliance_config.current_entity
                            else "number"
                        )
                        # First: set the current value
                        try:
                            async with asyncio.timeout(10):
                                await self.hass.services.async_call(
                                    current_domain,
                                    "set_value",
                                    {
                                        "entity_id": appliance_config.current_entity,
                                        "value": decision.target_current,
                                    },
                                    blocking=True,
                                )
                        except (TimeoutError, Exception) as err:
                            _LOGGER.error("Failed to set current for %s: %s", appliance_config.name, err)
                            continue

                        self._note_write(
                            decision.appliance_id, decision.target_current,
                            self._last_applied_current.get(decision.appliance_id), last_applied,
                        )
                        # Track last applied current for deduplication and the
                        # write time for the dynamic-current change throttle.
                        self._last_applied_current[decision.appliance_id] = decision.target_current
                        self._last_current_change_ts[decision.appliance_id] = datetime.now()

                        # H2: Only call turn_on if the appliance is not already on
                        if not is_on:
                            try:
                                async with asyncio.timeout(10):
                                    await self.hass.services.async_call(
                                        domain, "turn_on", {"entity_id": entity_id},
                                        blocking=True,
                                    )
                            except (TimeoutError, Exception) as err:
                                _LOGGER.warning("Current set but turn_on failed for %s: %s", appliance_config.name, err)
                                continue  # Don't record as applied
                    else:
                        _LOGGER.warning(
                            "SET_CURRENT for %s but no current_entity configured, skipping",
                            appliance_config.name,
                        )
                        continue  # Don't turn on at full power

                # Only update switch interval timer for actual ON/OFF state
                # transitions, not for SET_CURRENT adjustments on already-running
                # appliances (which would permanently block OFF decisions).
                if decision.action in (Action.ON, Action.OFF):
                    self._last_state_change[decision.appliance_id] = datetime.now()
                elif decision.action == Action.SET_CURRENT and not is_on:
                    # Initial turn-on via SET_CURRENT also needs switch interval protection
                    self._last_state_change[decision.appliance_id] = datetime.now()
                applied_ids.append(decision.appliance_id)
                _LOGGER.info(
                    "Applied %s to %s (%s): %s",
                    decision.action, appliance_config.name, entity_id,
                    decision.reason,
                )
            except Exception as err:
                _LOGGER.error(
                    "Failed to apply decision for %s: %s",
                    decision.appliance_id,
                    err,
                )

        # Apply battery discharge action (both set limit and restore default)
        await self._apply_battery_discharge_limit(result.battery_discharge_action)

        return applied_ids

    async def _apply_battery_discharge_limit(
        self, action: BatteryDischargeAction
    ) -> None:
        """Set or restore battery discharge limit via the configured entity."""
        data = self.config_entry.data
        discharge_entity = data.get(CONF_BATTERY_MAX_DISCHARGE_ENTITY)
        if not discharge_entity:
            return

        state = self.hass.states.get(discharge_entity)
        if state is not None and state.state in _UNAVAILABLE_STATES:
            # Home Assistant skips an unavailable entity without an error: do not
            # record a write, and check the value as soon as the entity is back.
            self._last_discharge_write = None
            self._repeated_writes.pop(discharge_entity, None)
            return

        domain = discharge_entity.split(".")[0] if "." in discharge_entity else "number"

        if action.should_limit and action.max_discharge_watts is not None:
            # Protection active: limit discharge. The optimizer always expresses
            # the limit in watts, but inverters expose the entity either as power
            # (W/kW) or as a battery current (A). Convert to the entity's native
            # unit so we don't write a watts value into an amps field — which the
            # inverter would silently clamp to its max (e.g. 10000 -> 50A,
            # effectively "no limit", defeating the protection).
            target_value = self._discharge_watts_to_entity_unit(
                discharge_entity, action.max_discharge_watts,
            )
        else:
            # No protection active: restore the discharge limit. Prefer the
            # configured default; if the user never set one, fall back to the
            # entity's own `max` attribute. Without this fallback a battery can
            # get permanently stuck at a low limit (e.g. 0) after a protection
            # event clears, because the restore would silently bail and leave
            # the battery unable to discharge.
            default_value = data.get(CONF_BATTERY_MAX_DISCHARGE_DEFAULT)
            if default_value is None:
                default_value = self._discharge_entity_max(discharge_entity)
            else:
                # The configured default is expressed in watts, like the
                # optimizer's limit. Convert to the entity's native unit so
                # an amps field isn't handed a watts number (the inverter
                # would clamp e.g. 10000 -> its amp max, silently disabling
                # the restore — the same bug the limit path already guards).
                default_value = self._discharge_watts_to_entity_unit(
                    discharge_entity, default_value,
                )
            if default_value is None:
                _LOGGER.warning(
                    "Battery discharge limit active but no default configured "
                    "and entity %s exposes no 'max' attribute to restore from. "
                    "Cannot restore — set battery_max_discharge_default in settings.",
                    discharge_entity,
                )
                return
            target_value = default_value

        # A per-appliance override (e.g. 12000 W = 12.0 kW) can exceed the
        # entity's own range, which number.set_value rejects on every cycle.
        target_value = self._clamp_discharge_target(discharge_entity, target_value)

        # Skip the service call if the target value hasn't changed. While
        # protecting, also see that the inverter really has it; without
        # protection the user may set the entity as they like.
        last_limit = self._last_discharge_limit
        if action.should_limit:
            attributes = state.attributes if state is not None else {}
            step, highest = (
                v if isinstance(v, (int, float)) else 0.0
                for v in (attributes.get("step"), attributes.get("max"))
            )
            tolerance = max(step, 0.02 * (highest or last_limit or 0.0))
            last_limit = self._device_value(
                discharge_entity, discharge_entity, last_limit,
                self._last_discharge_write, tolerance, give_up=False,
            )
        if target_value == last_limit:
            return

        try:
            async with asyncio.timeout(10):
                await self.hass.services.async_call(
                    domain,
                    "set_value",
                    {
                        "entity_id": discharge_entity,
                        "value": target_value,
                    },
                    blocking=True,
                )
            self._note_write(
                discharge_entity, target_value, self._last_discharge_limit, last_limit,
            )
            self._last_discharge_limit = target_value
            self._last_discharge_write = datetime.now()
        except TimeoutError:
            _LOGGER.warning(
                "Service call timed out setting battery discharge limit on %s",
                discharge_entity,
            )
        except Exception as err:
            _LOGGER.error("Failed to set battery discharge limit: %s", err)

    def _device_value(
        self, key: str, entity_id: str, written: float | None,
        written_at: datetime | None, tolerance: float, give_up: bool = True,
    ) -> float | None:
        """What a device is set to: the last value written, unless it clearly shows another.

        Devices round, and report late: a difference up to ``tolerance`` or in
        the first READBACK_GRACE_S after a write is none. A device that still
        shows another value after the write was repeated does not accept it
        (its own limit) or shows something else (the measured current): it is
        not asked a third time, until it has shown the value once. Where safety
        depends on it (``give_up`` False) it is asked again every READBACK_GRACE_S.
        """
        shown = _parse_sensor_float(self.hass, entity_id)
        if written is None or shown is None:
            return written
        if abs(shown - written) <= tolerance:
            self._repeated_writes.pop(key, None)
            return written
        if written_at is not None and _seconds_since(written_at) < READBACK_GRACE_S:
            return written
        if give_up and self._repeated_writes.get(key) == written:
            return written
        return shown

    def _note_write(
        self, key: str, value: float, last_written: float | None, shown: float | None,
    ) -> None:
        """Remember a write that only repeats the last one because the device showed another value."""
        if value == last_written and shown is not None and shown != last_written:
            self._repeated_writes[key] = value
        else:
            self._repeated_writes.pop(key, None)

    def _discharge_watts_to_entity_unit(
        self, discharge_entity: str, watts: float
    ) -> float:
        """Translate a watts discharge limit into the target entity's native unit.

        Battery discharge-limit entities vary by inverter: some take power
        (``W``/``kW``), others a battery current (``A``, ``device_class:
        current``). The optimizer works purely in watts; convert here so the
        written value matches the field. Current limits are derived with the
        configured grid voltage. Unknown units are assumed to be watts
        (backward-compatible). ``0`` is unit-agnostic and passes through.
        """
        if watts == 0:
            return 0.0
        state = self.hass.states.get(discharge_entity)
        if state is None:
            return watts
        unit = str(state.attributes.get("unit_of_measurement") or "").strip().lower()
        device_class = str(state.attributes.get("device_class") or "").strip().lower()
        if unit in ("a", "amp", "amps", "ampere", "amperes") or device_class == "current":
            voltage = self.config_entry.data.get(CONF_GRID_VOLTAGE, DEFAULT_GRID_VOLTAGE)
            if voltage and voltage > 0:
                return round(watts / voltage, 1)
            return watts
        if unit in ("kw", "kilowatt", "kilowatts"):
            return watts / 1000.0
        return watts

    def _clamp_discharge_target(self, discharge_entity: str, value: float) -> float:
        """Clamp the write into the entity's own min/max (fallback 0-10 kW)."""
        state = self.hass.states.get(discharge_entity)
        if state is None:
            return value
        unit = str(state.attributes.get("unit_of_measurement") or "").strip().lower()
        fallback = (0.0, 10.0) if unit in ("kw", "kilowatt", "kilowatts") else None
        clamped = clamp_to_entity_range(
            value, state.attributes.get("min"), state.attributes.get("max"), fallback,
        )
        if clamped != value:
            _LOGGER.debug(
                "Battery discharge target %s clamped to %s (range of %s)",
                value, clamped, discharge_entity,
            )
        return clamped

    def _discharge_entity_max(self, discharge_entity: str) -> float | None:
        """Read the discharge-limit entity's ``max`` attribute as a restore fallback.

        A ``number`` entity advertises its configured maximum via the ``max``
        state attribute. When no ``battery_max_discharge_default`` is set, this
        is the safest value to restore to so the battery is never left stuck at
        a protective low limit. Returns None when the entity or attribute is
        missing/non-numeric.
        """
        state = self.hass.states.get(discharge_entity)
        if state is None:
            return None
        max_attr = state.attributes.get("max")
        try:
            return float(max_attr) if max_attr is not None else None
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _battery_assist_fields(self, appliance_id: str) -> dict:
        """Runtime Battery Assist settings as ApplianceConfig kwargs (share clamped 0-90)."""
        max_share = self.appliance_battery_assist_max_share.get(
            appliance_id, DEFAULT_BATTERY_ASSIST_MAX_SHARE
        )
        return {
            "battery_assist_enabled": self.appliance_battery_assist.get(appliance_id, False),
            "battery_assist_max_share": max(0.0, min(float(max_share), MAX_BATTERY_ASSIST_SHARE)),
            "battery_assist_min_soc": float(self.appliance_battery_assist_min_soc.get(
                appliance_id, DEFAULT_BATTERY_ASSIST_MIN_SOC
            )),
        }

    def _get_appliance_config_by_id(
        self, appliance_id: str
    ) -> ApplianceConfig | None:
        """Look up an appliance config by its subentry ID."""
        subentries = getattr(self.config_entry, "subentries", {})
        subentry = subentries.get(appliance_id)
        if subentry is None:
            return None

        sub_data = subentry.data
        min_runtime_min = self.appliance_min_daily_runtime.get(
            appliance_id, sub_data.get(CONF_MIN_DAILY_RUNTIME)
        )
        max_runtime_min = self.appliance_max_daily_runtime.get(
            appliance_id, sub_data.get(CONF_MAX_DAILY_RUNTIME)
        )
        deadline_str = sub_data.get(CONF_SCHEDULE_DEADLINE)

        # Priority may be overridden by runtime dict (same as _get_appliance_configs).
        priority = self.appliance_priorities.get(
            appliance_id, sub_data.get(CONF_APPLIANCE_PRIORITY, 500)
        )
        override_active = self.appliance_overrides.get(appliance_id, False)

        return ApplianceConfig(
            id=appliance_id,
            name=sub_data.get(CONF_APPLIANCE_NAME, f"Appliance {appliance_id}"),
            entity_id=sub_data.get(CONF_APPLIANCE_ENTITY, ""),
            priority=priority,
            phases=int(sub_data.get(CONF_PHASES, 1)),
            nominal_power=sub_data.get(CONF_NOMINAL_POWER, 0.0),
            actual_power_entity=sub_data.get(CONF_ACTUAL_POWER_ENTITY),
            dynamic_current=sub_data.get(CONF_DYNAMIC_CURRENT, False),
            current_entity=sub_data.get(CONF_CURRENT_ENTITY),
            min_current=sub_data.get(CONF_MIN_CURRENT, 6.0),
            max_current=sub_data.get(CONF_MAX_CURRENT, 16.0),
            ev_soc_entity=sub_data.get(CONF_EV_SOC_ENTITY),
            ev_connected_entity=sub_data.get(CONF_EV_CONNECTED_ENTITY),
            ev_charging_entity=sub_data.get(CONF_EV_CHARGING_ENTITY),
            ev_home_entity=sub_data.get(CONF_EV_HOME_ENTITY),
            ev_target_soc=_resolve_ev_target_soc(self.hass, sub_data),
            is_big_consumer=sub_data.get(CONF_IS_BIG_CONSUMER, False),
            battery_max_discharge_override=sub_data.get(
                CONF_BATTERY_DISCHARGE_OVERRIDE
            ),
            on_only=sub_data.get(CONF_ON_ONLY, False),
            min_daily_runtime=(
                timedelta(minutes=min_runtime_min) if min_runtime_min is not None else None
            ),
            max_daily_runtime=(
                timedelta(minutes=max_runtime_min) if max_runtime_min is not None else None
            ),
            schedule_deadline=_parse_time_string(deadline_str),
            start_after=_parse_time_string(sub_data.get(CONF_START_AFTER)),
            end_before=_parse_time_string(sub_data.get(CONF_END_BEFORE)),
            min_battery_soc_start=self._min_battery_soc_start(appliance_id, sub_data),
            switch_interval=int(max(
                5, sub_data.get(CONF_SWITCH_INTERVAL, DEFAULT_SWITCH_INTERVAL)
            )),
            restart_interval=sub_data.get(CONF_RESTART_INTERVAL),
            allow_grid_supplement=sub_data.get(CONF_ALLOW_GRID_SUPPLEMENT, False),
            **self._battery_assist_fields(appliance_id),
            max_grid_power=sub_data.get(CONF_MAX_GRID_POWER),
            cheap_grid_target_current=sub_data.get(CONF_CHEAP_GRID_TARGET_CURRENT),
            cheap_price_threshold=sub_data.get(CONF_CHEAP_PRICE_THRESHOLD),
            averaging_window=sub_data.get(CONF_AVERAGING_WINDOW),
            requires_appliance=sub_data.get(CONF_REQUIRES_APPLIANCE),
            helper_only=sub_data.get(CONF_HELPER_ONLY, False),
            protect_from_preemption=sub_data.get(CONF_PROTECT_FROM_PREEMPTION, False),
            current_step=sub_data.get(CONF_CURRENT_STEP, 0.1),
            override_active=override_active,
            max_daily_activations=(
                int(sub_data[CONF_MAX_DAILY_ACTIVATIONS])
                if sub_data.get(CONF_MAX_DAILY_ACTIVATIONS) is not None
                else None
            ),
            on_threshold=sub_data.get(CONF_ON_THRESHOLD),
            completion_power_threshold=sub_data.get(CONF_COMPLETION_POWER_THRESHOLD),
            dynamic_current_interval=int(max(
                0, sub_data.get(
                    CONF_DYNAMIC_CURRENT_INTERVAL, DEFAULT_DYNAMIC_CURRENT_INTERVAL
                )
            )),
            dynamic_current_min_delta=max(
                0.0, sub_data.get(
                    CONF_DYNAMIC_CURRENT_MIN_DELTA, DEFAULT_DYNAMIC_CURRENT_MIN_DELTA
                )
            ),
            dynamic_current_decrease_bypass=sub_data.get(
                CONF_DYNAMIC_CURRENT_DECREASE_BYPASS,
                DEFAULT_DYNAMIC_CURRENT_DECREASE_BYPASS,
            ),
        )

    async def _turn_off_all_managed(self) -> None:
        """Turn off all currently-ON managed appliances (M11).

        Called when the master switch transitions from enabled to disabled.
        """
        subentries = getattr(self.config_entry, "subentries", {})
        for subentry_id, subentry in subentries.items():
            entity_id = subentry.data.get(CONF_APPLIANCE_ENTITY, "")
            if not entity_id:
                continue
            current_state = self.hass.states.get(entity_id)
            if current_state is None:
                continue
            if current_state.state in _OFF_STATES or current_state.state in _UNAVAILABLE_STATES:
                continue
            domain = entity_id.split(".")[0] if "." in entity_id else "switch"
            name = subentry.data.get(CONF_APPLIANCE_NAME, subentry_id)
            try:
                async with asyncio.timeout(10):
                    await self.hass.services.async_call(
                        domain, "turn_off", {"entity_id": entity_id},
                        blocking=True,
                    )
                _LOGGER.info("Master switch disabled: turned off %s (%s)", name, entity_id)
            except (TimeoutError, Exception) as err:
                _LOGGER.error("Failed to turn off %s on master disable: %s", name, err)

        # Reset battery discharge limit to default (no limiting)
        await self._apply_battery_discharge_limit(BatteryDischargeAction(should_limit=False))

    def _create_empty_plan(self) -> Plan:
        """Create an empty plan with no entries."""
        from .models import BatteryStrategy, BatteryTarget

        return Plan(
            created_at=datetime.now(),
            horizon=timedelta(hours=24),
            entries=[],
            battery_target=BatteryTarget(
                target_soc=100.0,
                target_time=datetime.now() + timedelta(hours=8),
                strategy=BatteryStrategy.BALANCED,
            ),
            confidence=0.0,
        )

    def _build_coordinator_data(self) -> dict[str, Any]:
        """Build a data dict that entity platforms can read."""
        latest_power = self.power_history[-1] if self.power_history else None

        # Compute remaining startup grace period in seconds (None when elapsed)
        elapsed = _seconds_since(self._startup_time)
        if elapsed < DEFAULT_STARTUP_GRACE_PERIOD:
            grace_period_remaining: float | None = DEFAULT_STARTUP_GRACE_PERIOD - elapsed
        else:
            grace_period_remaining = None

        return {
            "power_state": latest_power,
            "power_history": list(self.power_history),
            "current_plan": self.current_plan,
            "control_decisions": list(self.control_decisions),
            "battery_discharge_action": self.battery_discharge_action,
            "appliance_states": dict(self.appliance_states),
            "appliance_configs": {c.id: c for c in self._last_appliance_configs},
            # Dynamic-current throttle context for the status sensor: the
            # current actually written to each appliance, and when. Lets the
            # status string show the *held* current instead of the optimizer's
            # per-cycle computed target while a SET_CURRENT is throttled.
            "applied_currents": dict(self._last_applied_current),
            "current_change_ts": dict(self._last_current_change_ts),
            "grace_period_remaining": grace_period_remaining,
            "enabled": self._enabled,
            "tariff": self._last_tariff_info,
            "analytics": {
                "self_consumption_ratio": self.analytics.self_consumption_ratio,
                "savings_today": self.analytics.savings_today,
                "solar_consumed_kwh": self.analytics.solar_consumed_kwh,
                "grid_export_kwh": self.analytics.grid_export_kwh,
            },
        }
