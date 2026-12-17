"""Constants for the PV Excess Control integration."""
from enum import StrEnum

DOMAIN = "pv_excess_control"
MANUFACTURER = "PV Excess Control"

# Defaults
DEFAULT_CONTROLLER_INTERVAL = 30  # seconds
DEFAULT_PLANNER_INTERVAL = 900  # 15 minutes in seconds
DEFAULT_SWITCH_INTERVAL = 300  # 5 minutes in seconds
DEFAULT_GRID_VOLTAGE = 230
DEFAULT_STARTUP_GRACE_PERIOD = 120  # 2 minutes in seconds

# Hysteresis defaults
DEFAULT_ON_THRESHOLD = 200  # W excess before turning ON
DEFAULT_OFF_THRESHOLD = -50  # W excess before turning OFF
DEFAULT_DYNAMIC_ON_THRESHOLD = 50  # W buffer before starting dynamic current appliance

# "Not drawing" detection (also the EV-charging fallback): grace period after a
# state change before an ON appliance is expected to draw, and the power
# threshold (W) below which it counts as "not actually running". Used by both
# status_formatter._is_not_drawing and the optimizer's _ev_is_charging fallback.
NOT_DRAWING_GRACE_SECONDS = 90
DEFAULT_NOT_DRAWING_THRESHOLD_W = 50.0
# A Phase 3 SHED turn-off bypasses the appliance switch_interval cooldown when the
# AVERAGED excess is below -SHED_COOLDOWN_BYPASS_IMPORT_W (i.e. sustained grid import).
# Stops a grid-importing charge promptly without trading away flap protection. Using the
# averaged excess (not instantaneous) means a transient cloud dip does not trigger it.
SHED_COOLDOWN_BYPASS_IMPORT_W = 200.0  # W of sustained import before a shed-OFF acts immediately
# It also bypasses it when at least SHED_COOLDOWN_BYPASS_SHARE of the readings in this window
# (seconds) show that much import, and their average does: the global average
# (MAX_HISTORY_SIZE cycles) notices it too late. Not all readings: one gap would start over.
# Five minutes: at two, broken clouds switched appliances off after runs of 2 minutes.
SHED_COOLDOWN_BYPASS_WINDOW_S = 300
SHED_COOLDOWN_BYPASS_SHARE = 0.8
# ...or when the battery is this many percent below the appliance's min_battery_soc_start.
SHED_COOLDOWN_BYPASS_SOC_MARGIN = 2.0

# Without an excess reading running appliances go on with the power available at the last
# readings, for at most this long. After that no sun is counted on and they are stopped.
MAX_DROPOUT_S = 3600

# Power history entries the global average uses (~30 min at 30 s intervals). The history
# itself is longer when a short interval needs more entries for MAX_AVERAGING_WINDOW_S.
MAX_HISTORY_SIZE = 60
MAX_AVERAGING_WINDOW_S = 1800  # upper limit of the averaging_window field

# Limits
MIN_PRIORITY = 1
MAX_PRIORITY = 1000
MIN_CURRENT = 0.0
MAX_CURRENT = 32.0
MIN_PHASES = 1
MAX_PHASES = 3


class InverterType(StrEnum):
    """Inverter type."""
    STANDARD = "standard"
    HYBRID = "hybrid"


class BatteryStrategy(StrEnum):
    """Battery charging strategy."""
    BATTERY_FIRST = "battery_first"
    APPLIANCE_FIRST = "appliance_first"
    BALANCED = "balanced"


class PlanInfluence(StrEnum):
    """How much the planner influences optimizer decisions."""
    NONE = "none"
    LIGHT = "light"
    PLAN_FOLLOWS = "plan_follows"


class Action(StrEnum):
    """Control action for an appliance."""
    ON = "on"
    OFF = "off"
    SET_CURRENT = "set_current"
    IDLE = "idle"


class PlanReason(StrEnum):
    """Reason for a planned action."""
    EXCESS_AVAILABLE = "excess_available"
    CHEAP_TARIFF = "cheap_tariff"
    MIN_RUNTIME = "min_runtime"
    DEADLINE = "deadline"
    EXPORT_LIMIT = "export_limit"
    MANUAL_OVERRIDE = "manual_override"
    FORCE_CHARGE = "force_charge"
    WEATHER_PREPLANNING = "weather_preplanning"
    INSUFFICIENT_EXCESS = "insufficient_excess"
    MAX_RUNTIME_REACHED = "max_runtime_reached"
    EV_DISCONNECTED = "ev_disconnected"


class TariffProvider(StrEnum):
    """Supported tariff providers."""
    NONE = "none"
    GENERIC = "generic"
    TIBBER = "tibber"
    AWATTAR = "awattar"
    NORDPOOL = "nordpool"
    OCTOPUS = "octopus"


class ForecastProvider(StrEnum):
    """Supported forecast providers."""
    NONE = "none"
    SOLCAST = "solcast"
    FORECAST_SOLAR = "forecast_solar"
    GENERIC = "generic"


class NotificationEvent(StrEnum):
    """Notification event types."""
    APPLIANCE_ON = "appliance_on"
    APPLIANCE_OFF = "appliance_off"
    OVERRIDE_ACTIVATED = "override_activated"
    FORCE_CHARGE = "force_charge"
    SENSOR_UNAVAILABLE = "sensor_unavailable"
    DAILY_SUMMARY = "daily_summary"
    FORECAST_WARNING = "forecast_warning"
    PLAN_DEVIATION = "plan_deviation"


# Default notification settings (event -> enabled by default)
DEFAULT_NOTIFICATION_SETTINGS: dict[str, bool] = {
    NotificationEvent.APPLIANCE_ON: False,
    NotificationEvent.APPLIANCE_OFF: False,
    NotificationEvent.OVERRIDE_ACTIVATED: True,
    NotificationEvent.FORCE_CHARGE: True,
    NotificationEvent.SENSOR_UNAVAILABLE: True,
    NotificationEvent.DAILY_SUMMARY: False,
    NotificationEvent.FORECAST_WARNING: False,
    NotificationEvent.PLAN_DEVIATION: False,
}

# Config flow keys
CONF_INVERTER_TYPE = "inverter_type"
CONF_GRID_VOLTAGE = "grid_voltage"
CONF_PV_POWER = "pv_power"
CONF_GRID_EXPORT = "grid_export"
CONF_IMPORT_EXPORT = "import_export_power"
CONF_LOAD_POWER = "load_power"
CONF_BATTERY_SOC = "battery_soc"
CONF_BATTERY_POWER = "battery_power"
CONF_BATTERY_CHARGE_POWER = "battery_charge_power"
CONF_BATTERY_DISCHARGE_POWER = "battery_discharge_power"
CONF_BATTERY_CAPACITY = "battery_capacity"
CONF_TARIFF_PROVIDER = "tariff_provider"
CONF_PRICE_SENSOR = "price_sensor"
CONF_CHEAP_PRICE_THRESHOLD = "cheap_price_threshold"
CONF_BATTERY_CHARGE_PRICE_THRESHOLD = "battery_charge_price_threshold"
CONF_FEED_IN_TARIFF = "feed_in_tariff"
CONF_FEED_IN_TARIFF_SENSOR = "feed_in_tariff_sensor"
CONF_FORECAST_PROVIDER = "forecast_provider"
CONF_FORECAST_SENSOR = "forecast_sensor"
CONF_FORECAST_TOMORROW_SENSOR = "forecast_tomorrow_sensor"
CONF_BATTERY_STRATEGY = "battery_strategy"
CONF_BATTERY_TARGET_SOC = "battery_target_soc"
CONF_BATTERY_TARGET_TIME = "battery_target_time"
CONF_ALLOW_GRID_CHARGING = "allow_grid_charging"
CONF_BATTERY_MAX_DISCHARGE_ENTITY = "battery_max_discharge_entity"
CONF_BATTERY_MAX_DISCHARGE_DEFAULT = "battery_max_discharge_default"
CONF_MIN_BATTERY_SOC = "min_battery_soc"
# Re-enable hysteresis band (percentage points) for battery SoC protection.
# Once SoC protection sheds appliances at `min_battery_soc`, the battery must
# climb back to `min_battery_soc + hysteresis` before they are re-allowed.
# Prevents oscillation that whiplashes big consumers (e.g. EV chargers) on/off
# around the threshold. 0 = no hysteresis (legacy single-threshold behaviour).
CONF_MIN_BATTERY_SOC_HYSTERESIS = "min_battery_soc_hysteresis"
DEFAULT_MIN_BATTERY_SOC_HYSTERESIS = 0.0

# Inverter forced grid-charge (auto + manual)
CONF_AUTO_BATTERY_GRID_CHARGE = "auto_battery_grid_charge"
CONF_BATTERY_GRID_CHARGE_POWER_W = "battery_grid_charge_power_w"
CONF_GRID_CHARGE_ENGAGE_MIN_DURATION_MINUTES = "grid_charge_engage_min_duration_minutes"

CONF_INVERTER_FORCE_CHARGE_ENABLE_ENTITY = "inverter_force_charge_enable_entity"
CONF_INVERTER_FORCE_CHARGE_ENABLE_ENGAGE_VALUE = "inverter_force_charge_enable_engage_value"
CONF_INVERTER_FORCE_CHARGE_ENABLE_DISENGAGE_VALUE = "inverter_force_charge_enable_disengage_value"
CONF_INVERTER_FORCE_CHARGE_MODE_ENTITY = "inverter_force_charge_mode_entity"
CONF_INVERTER_FORCE_CHARGE_MODE_ENGAGE_VALUE = "inverter_force_charge_mode_engage_value"
CONF_INVERTER_FORCE_CHARGE_MODE_DISENGAGE_VALUE = "inverter_force_charge_mode_disengage_value"
CONF_INVERTER_FORCE_CHARGE_POWER_ENTITY = "inverter_force_charge_power_entity"

DEFAULT_GRID_CHARGE_ENGAGE_MIN_DURATION_MINUTES = 5

CONF_EXPORT_LIMIT = "export_limit"
CONF_CONTROLLER_INTERVAL = "controller_interval"
CONF_PLANNER_INTERVAL = "planner_interval"
CONF_NOTIFICATION_SERVICE = "notification_service"
CONF_ENABLE_PREEMPTION = "enable_preemption"

# Appliance subentry config keys
CONF_APPLIANCE_NAME = "appliance_name"
CONF_APPLIANCE_ENTITY = "appliance_entity"
CONF_APPLIANCE_PRIORITY = "appliance_priority"
CONF_NOMINAL_POWER = "nominal_power"
CONF_ACTUAL_POWER_ENTITY = "actual_power_entity"
CONF_PHASES = "phases"
CONF_DYNAMIC_CURRENT = "dynamic_current"
CONF_CURRENT_ENTITY = "current_entity"
CONF_MIN_CURRENT = "min_current"
CONF_MAX_CURRENT = "max_current"
CONF_EV_SOC_ENTITY = "ev_soc_entity"
CONF_EV_CONNECTED_ENTITY = "ev_connected_entity"
CONF_EV_CHARGING_ENTITY = "ev_charging_entity"
CONF_EV_HOME_ENTITY = "ev_home_entity"
CONF_IS_BIG_CONSUMER = "is_big_consumer"
CONF_BATTERY_DISCHARGE_OVERRIDE = "battery_discharge_override"
CONF_ON_ONLY = "on_only"
CONF_MIN_DAILY_RUNTIME = "min_daily_runtime"
CONF_MAX_DAILY_RUNTIME = "max_daily_runtime"
CONF_MAX_DAILY_ACTIVATIONS = "max_daily_activations"
CONF_SCHEDULE_DEADLINE = "schedule_deadline"
CONF_START_AFTER = "start_after"
CONF_END_BEFORE = "end_before"
CONF_MIN_BATTERY_SOC_START = "min_battery_soc_start"
CONF_NOTIFY_APPLIANCE_ON = "notify_appliance_on"
CONF_NOTIFY_APPLIANCE_OFF = "notify_appliance_off"
CONF_NOTIFY_DAILY_SUMMARY = "notify_daily_summary"
CONF_SWITCH_INTERVAL = "switch_interval"
CONF_RESTART_INTERVAL = "restart_interval"

# Battery Assist (solar-led): runtime knobs per dynamic-current appliance.
# Numbers persist in subentry data under these keys; the switch persists a list
# of appliance IDs in config_entry.data under CONF_BATTERY_ASSIST_APPLIANCES.
CONF_BATTERY_ASSIST_MAX_SHARE = "battery_assist_max_share"
CONF_BATTERY_ASSIST_MIN_SOC = "battery_assist_min_soc"
CONF_BATTERY_ASSIST_APPLIANCES = "battery_assist_appliances"
BATTERY_ASSIST_SEED_ENTITY = "input_number.battery_assist_threshold"
DEFAULT_BATTERY_ASSIST_MAX_SHARE = 30.0  # percent of the car's draw the battery may cover
DEFAULT_BATTERY_ASSIST_MIN_SOC = 61.0  # percent; floor below which the battery is not used
MAX_BATTERY_ASSIST_SHARE = 90.0  # cap: the sun always covers >= 10%
BATTERY_ASSIST_SOC_HYSTERESIS = 2.0  # percent above the floor needed to re-engage
CONF_AVERAGING_WINDOW = "averaging_window"
CONF_REQUIRES_APPLIANCE = "requires_appliance"
CONF_HELPER_ONLY = "helper_only"
CONF_PLAN_INFLUENCE = "plan_influence"
CONF_EV_TARGET_SOC = "ev_target_soc"
CONF_EV_FOLLOW_TARGET_SOC = "ev_follow_target_soc"
CONF_EV_TARGET_SOC_ENTITY = "ev_target_soc_entity"
CONF_ALLOW_GRID_SUPPLEMENT = "allow_grid_supplement"
CONF_MAX_GRID_POWER = "max_grid_power"
CONF_CHEAP_GRID_TARGET_CURRENT = "cheap_grid_target_current"
CONF_PROTECT_FROM_PREEMPTION = "protect_from_preemption"
CONF_CURRENT_STEP = "current_step"
CONF_ON_THRESHOLD = "on_threshold"
CONF_COMPLETION_POWER_THRESHOLD = "completion_power_threshold"
CONF_OFF_THRESHOLD = "off_threshold"

# Dynamic-current write throttling (per appliance). Limits how often the
# charging current is rewritten, to avoid burning through EV-charger API
# command quotas (e.g. Tesla/TeslaFi). All default to current behaviour.
CONF_DYNAMIC_CURRENT_INTERVAL = "dynamic_current_interval"
CONF_DYNAMIC_CURRENT_MIN_DELTA = "dynamic_current_min_delta"
CONF_DYNAMIC_CURRENT_DECREASE_BYPASS = "dynamic_current_decrease_bypass"
DEFAULT_DYNAMIC_CURRENT_INTERVAL = 0  # seconds; 0 = no time throttle (write every cycle)
DEFAULT_DYNAMIC_CURRENT_MIN_DELTA = 0.0  # amps; 0 = no delta buffer
DEFAULT_DYNAMIC_CURRENT_DECREASE_BYPASS = True  # let current reductions bypass the throttle

# Grid import cap and PV drop detection (safety brake for EV charging)
CONF_GRID_IMPORT_CAP_W = "grid_import_cap_w"
CONF_PV_DROP_THRESHOLD_W = "pv_drop_threshold_w"
DEFAULT_GRID_IMPORT_CAP_W = 5000  # watts; reduce EV current if grid import exceeds this
DEFAULT_PV_DROP_THRESHOLD_W = 2000  # watts; reduce EV current if PV drops by this amount
# Number of consecutive samples the PV drop must persist before the safety brake
# fires. Filters transient cloud dips so the brake doesn't slam dynamic-current
# appliances to minimum on a single-sample blip.
SAFETY_BRAKE_PV_DROP_MIN_SAMPLES = 2
# Share of the grid import cap left free when a current is raised towards it
GRID_CAP_RAISE_MARGIN = 0.05
# After a stop at the grid import cap, wait this long for a new meter reading
# before the next one: a slow meter still shows the old import.
GRID_CAP_SETTLE_S = 60
# Import worked out from several sensors counts as above the cap after this long:
# one of them may be late when a load starts or a cloud passes
DERIVED_IMPORT_CONFIRM_S = 60
# A device may show the old value this long after a write (cloud polling)
READBACK_GRACE_S = 300

# Trip planner (night charge target from calendar trips and the solar forecast)
CONF_TRIP_CALENDAR = "trip_calendar_entity"
CONF_TRIP_WAZE_ENTRY = "trip_waze_entry_id"
CONF_TRIP_ORIGIN = "trip_origin_entity"
DEFAULT_TRIP_ORIGIN = "zone.home"
SERVICE_TRIP_PLAN_REFRESH = "trip_plan_refresh"
TRIP_COMPUTE_HOUR = 20
TRIP_COMPUTE_MINUTE = 55
