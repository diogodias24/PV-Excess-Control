"""Home Assistant glue for the trip planner: reads the calendar, routes and inputs, runs ``trip_planner.plan``.

Nothing here writes to Home Assistant entities: the result is exposed through the trip sensors only (shadow mode).
Titles and addresses are never stored or logged here. Coordinates do leave: every new route is asked from the Waze
service, and Home Assistant's recorder keeps that service call with both positions. The km cache holds short hashes
and numbers; someone who has the file and knows roughly where home is can work the places out, so treat it as private.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .const import (
    CONF_BATTERY_CAPACITY,
    CONF_BATTERY_STRATEGY,
    CONF_EV_SOC_ENTITY,
    CONF_FORECAST_PROVIDER,
    CONF_FORECAST_SENSOR,
    CONF_TRIP_CALENDAR,
    CONF_TRIP_ORIGIN,
    CONF_TRIP_WAZE_ENTRY,
    DEFAULT_TRIP_ORIGIN,
    DOMAIN,
    BatteryStrategy,
    ForecastProvider,
)
from .forecast import create_forecast_provider
from .trip_inputs import (
    SRC_PROVIDER,
    SRC_SHAPED,
    day_line,
    day_row,
    forecast_source,
    hourly_surplus,
    k10_target_0800,
    parse_baseline,
    parse_routine,
    pool_load_kw,
    shaped_hourly_kwh,
    status_line,
    storm_warning_level,
    sun_window,
    to_float,
    wh_per_km,
)
from .trip_places import (
    HOME,
    KIND_ALL_DAY,
    KIND_TRIP,
    KIND_UNLOCATED,
    Lane,
    Located,
    PlaceBook,
    RawEvent,
    Zone,
    assign_lanes,
    estimate_leg,
    lane_legs,
    leg_hash,
    parse_alias_table,
    resolve,
    with_home_stops,
)
from .trip_planner import NIGHT_MODES, STATUS_OK, Day, Params, PlanResult, Trip, away_all_day, horizon_dates, plan

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
STORE_KEY = f"{DOMAIN}.trip_km_cache"
MAX_CACHED_LEGS = 400
CALENDAR_DAYS = 7
SERVICE_TIMEOUT_S = 10  # per service call: they run one after the other under the lock, and 21:00 must not wait
MAX_NEW_ROUTES = 12  # route lookups per run, soonest day first; the rest is estimated and asked on the next run
MAX_NOT_LOCATED_LINES = 5
UNKNOWN_STATES = ("unknown", "unavailable", "")
# Seconds between setup-time retries while the calendar (or route service) is not ready: 1, 2, 5, 10 minutes, then
# every 15 minutes, about two hours in all.
RETRY_DELAYS = (60, 120, 300, 600) + (900,) * 7

E_MASTER_MODE = "input_select.tesla_charge_mode_helper"
MODE_ONE_OFF = "Charge Now"  # goes back to the mode before it when the car is done: the plan for the night stays
E_POOL_POLICY = "input_select.tesla_pool_policy"
E_CAR_KWH = "input_number.solar_advice_car_battery_kwh"
E_SOLAR_LIMIT = "input_number.tesla_solar_limit_pct"
E_BASELINE = "input_text.solar_advice_baseline_kw"
E_MARGIN = "input_number.trip_planner_surplus"
E_MIN_TARGET = "input_number.trip_planner_min_target"
E_CHARGE_KW = "input_number.trip_planner_charge_kw"
E_NIGHT_GAIN = "input_number.trip_planner_night_gain"
E_OVERRIDE = "input_number.trip_planner_wh_per_km_override"
E_DEFAULT_WH = "input_number.trip_planner_wh_per_km_default"
E_LEARNED = "input_text.trip_planner_learned"
E_ROUTINE = "input_text.trip_planner_routine_km"
E_PLACES = "input_text.trip_planner_places"
E_GEO = ("input_text.trip_planner_geo_1", "input_text.trip_planner_geo_2", "input_text.trip_planner_geo_3")
E_HORIZON = "input_number.trip_planner_horizon_min_days"
E_NIGHT_CAP = "input_number.trip_planner_night_cap_pct"
NIGHT_CAP_DEFAULT = 80.0  # also before the helper exists
NIGHT_CAP_RANGE = (50.0, 90.0)
E_WEATHER_ON = "input_boolean.trip_planner_weather"
E_WEATHER_WARNING = "sensor.weather_warning_level"
E_STORM = "binary_sensor.k10_storm_active"
E_CONCURRENT = "input_select.k10_top_up_concurrent"
E_WEATHER = "weather.forecast_home"
E_SOC = ("sensor.tesla_ble_charge_level", "sensor.tesla_battery_level")
E_LIMIT_BLE = "number.tesla_ble_charging_limit"
E_LIMIT_FLEET = "number.tesla_charge_limit"
BLE_LIMIT_MIN = 50.0  # a BLE limit below 50 is not trusted, the Fleet limit is read instead (the writer's rule)
E_CAR_HOME = "binary_sensor.tesla_home_best"
E_CAR_PLUGGED = "binary_sensor.tesla_plugged_best"
E_K10_TODAY = ("sensor.solar_forecast_today", "sensor.energy_production_today_2", "sensor.energy_production_today_3")
E_K10_TOMORROW = (
    "sensor.solar_forecast_tomorrow", "sensor.energy_production_tomorrow_2", "sensor.energy_production_tomorrow_3"
)

E_ARRAYS_TODAY = E_K10_TODAY[1:]
E_ARRAYS_TOMORROW = E_K10_TOMORROW[1:]
E_PEAKS_TODAY = ("sensor.power_highest_peak_time_today_2", "sensor.power_highest_peak_time_today_3")
E_PEAKS_TOMORROW = ("sensor.power_highest_peak_time_tomorrow_2", "sensor.power_highest_peak_time_tomorrow_3")
E_SUN = "sun.sun"
E_FORECAST_SCALE = "input_number.solar_advice_forecast_scale"

# Inputs that change the plan: worth computing again when they are only late (after a restart) or briefly gone.
LATE_INPUTS = (
    E_MASTER_MODE, E_CAR_KWH, E_SOLAR_LIMIT, E_BASELINE, E_POOL_POLICY, E_MARGIN, E_MIN_TARGET, E_CHARGE_KW,
    E_NIGHT_GAIN, E_NIGHT_CAP, E_HORIZON, E_ROUTINE, E_PLACES, *E_GEO, E_STORM, E_WEATHER_WARNING,
    *E_K10_TODAY, *E_K10_TOMORROW,
)

DEFAULTS = {E_MARGIN: 25.0, E_MIN_TARGET: 40.0, E_CHARGE_KW: 4.2, E_NIGHT_GAIN: 40.0, E_HORIZON: 2.0}

MSG_NO_CALENDAR = "Trip planner: calendar not available, nothing planned."
MSG_NO_CALENDAR_RETRYING = "Trip planner: calendar not available, retrying."
MSG_NO_BATTERY = "Trip planner: car battery size invalid, nothing planned."
MSG_NO_ORIGIN = "Trip planner: home origin not available, nothing planned."
MSG_NO_ROUTES = "Trip planner: route service (Waze) not available, distances estimated."
MSG_NOT_NIGHT = "Trip planner: charge mode is not a night mode, nothing planned."
MSG_NOT_CONFIGURED = "Trip planner: no calendar configured, nothing planned."
KEPT_PREFIX = "Inputs not available at"
MSG_PENDING = "Trip planner: not computed yet."


@dataclass(frozen=True)
class TripSnapshot:
    """The outcome of one computation; ``days`` is empty whenever there is no plan."""

    computed_at: datetime | None = None
    result: PlanResult | None = None
    status: str = MSG_PENDING
    warnings: tuple[str, ...] = ()
    days: tuple[dict[str, Any], ...] = ()
    summary: tuple[str, ...] = ()
    km: float | None = None
    kwh: float | None = None
    plan_date: date | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    inputs_pending: bool = False  # the calendar (or the configured route service) was not ready: worth computing again
    late: frozenset[str] = frozenset()  # inputs that could not be read for this plan

    @property
    def has_plan(self) -> bool:
        return self.result is not None and self.result.status == STATUS_OK and self.result.target is not None

    @property
    def target(self) -> float | None:
        return self.result.target if self.has_plan and self.result else None


class TripCoordinator(DataUpdateCoordinator[TripSnapshot]):
    """Computes the trip plan at 20:55, on the ``trip_plan_refresh`` service and when the charge mode enters or leaves
    the night modes; never polls.

    When the calendar or another input is not ready, ``async_first_plan`` retries with a bounded back-off, and once when
    the calendar entity first reports a state. A plan already made for the same night stays until a retry replaces it.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, ev_assist_source: Any | None = None) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN}_trip_planner", update_interval=None)
        self._store: Store = Store(hass, STORE_VERSION, f"{STORE_KEY}.{entry.entry_id}")
        self._legs: dict[str, list[float]] | None = None
        self._lock = asyncio.Lock()
        self._assist_source = ev_assist_source
        self.data = TripSnapshot()
        self._retrying = False
        self._retry_count = 0
        self._retry_timer: CALLBACK_TYPE | None = None
        self._retry_listener: CALLBACK_TYPE | None = None
        self._retry_task: asyncio.Task | None = None
        self._mode_watched = False

    # ------------------------------------------------------------------
    # Input helpers
    # ------------------------------------------------------------------

    def _text(self, entity_id: str) -> str | None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in UNKNOWN_STATES:
            return None
        return state.state

    def _num(self, entity_id: str) -> float | None:
        return to_float(self._text(entity_id))

    def _flag(self, entity_id: str) -> bool | None:
        state = self._text(entity_id)
        return {"on": True, "off": False}.get(state) if state is not None else None

    def _energy_kwh(self, entity_id: str) -> float | None:
        """An energy sensor in kWh, whatever unit it is shown in; without a unit it is taken as kWh."""
        value = self._num(entity_id)
        if value is None:
            return None
        unit = self.hass.states.get(entity_id).attributes.get("unit_of_measurement") or "kWh"
        return EnergyConverter.convert(value, unit, "kWh") if unit in EnergyConverter.VALID_UNITS else None

    def _late(self, entity_id: str) -> bool:
        """Not readable now but likely soon. A missing entity counts only while Home Assistant is still starting,
        and an empty text helper (state unknown) is a normal value."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return self.hass.state is not CoreState.running
        return state.state == "unavailable" or (
            state.state == "unknown" and not entity_id.startswith("input_text.")
        )

    def _inputs_late(self) -> frozenset[str]:
        """The inputs that are not readable now but likely soon."""
        wanted = [e for e in LATE_INPUTS if e != E_WEATHER_WARNING or self._text(E_WEATHER_ON) != "off"]
        if forecast := self.config_entry.data.get(CONF_FORECAST_SENSOR):
            wanted.append(forecast)
        if not any((self._num(e) or 0) > 0 for e in E_SOC):
            wanted.extend(E_SOC)
        return frozenset(e for e in wanted if self._late(e))

    def _car_limit(self) -> float | None:
        """The car's charge limit as the writer reads it: BLE if 50 or more, else Fleet; None when neither is known."""
        ble = self._num(E_LIMIT_BLE)
        if ble is not None and ble >= BLE_LIMIT_MIN:
            return ble
        fleet = self._num(E_LIMIT_FLEET)
        return fleet if fleet is not None and fleet > 0 else None

    def _num_or(self, entity_id: str, warnings: list[str]) -> float:
        value = self._num(entity_id)
        if value is None:
            default = DEFAULTS[entity_id]
            warnings.append(f"{entity_id} unavailable: default {default:g} used.")
            return default
        return value

    def _night_cap(self, warnings: list[str]) -> float:
        """The night ceiling; 80 when the helper is missing, unknown or outside 50..90."""
        value = self._num(E_NIGHT_CAP)
        if value is None:
            warnings.append(f"{E_NIGHT_CAP} unavailable: default {NIGHT_CAP_DEFAULT:g} used.")
            return NIGHT_CAP_DEFAULT
        if not NIGHT_CAP_RANGE[0] <= value <= NIGHT_CAP_RANGE[1]:
            warnings.append(f"{E_NIGHT_CAP} out of range: default {NIGHT_CAP_DEFAULT:g} used.")
            return NIGHT_CAP_DEFAULT
        return value

    def _home_coords(self) -> tuple[float, float] | None:
        origin = self.config_entry.data.get(CONF_TRIP_ORIGIN) or DEFAULT_TRIP_ORIGIN
        state = self.hass.states.get(origin)
        if state is None:
            return None
        lat, lon = to_float(state.attributes.get("latitude")), to_float(state.attributes.get("longitude"))
        return (lat, lon) if lat is not None and lon is not None else None

    # ------------------------------------------------------------------
    # Persistent km cache (hashes and numbers only)
    # ------------------------------------------------------------------

    async def _async_load_legs(self) -> dict[str, list[float]]:
        if self._legs is None:
            stored = await self._store.async_load()
            legs = stored.get("legs") if isinstance(stored, dict) else None
            self._legs = {
                k: [float(v[0]), float(v[1])] for k, v in (legs.items() if isinstance(legs, dict) else ())
                if isinstance(v, list) and len(v) == 2 and to_float(v[0]) is not None and to_float(v[1]) is not None
            }
        return self._legs

    async def _async_save_legs(self) -> None:
        if self._legs is None:
            return
        while len(self._legs) > MAX_CACHED_LEGS:
            self._legs.pop(next(iter(self._legs)))
        await self._store.async_save({"legs": self._legs})

    # ------------------------------------------------------------------
    # Calendar, route service, forecast
    # ------------------------------------------------------------------

    async def _async_call(self, domain: str, service: str, data: dict[str, Any]) -> Any:
        async with asyncio.timeout(SERVICE_TIMEOUT_S):
            return await self.hass.services.async_call(domain, service, data, blocking=True, return_response=True)

    async def _async_events(self, horizon: list[date]) -> list[RawEvent] | None:
        calendar = self.config_entry.data.get(CONF_TRIP_CALENDAR)
        start = dt_util.as_local(datetime.combine(horizon[0], time.min, tzinfo=dt_util.get_default_time_zone()))
        try:
            response = await self._async_call("calendar", "get_events", {
                "entity_id": calendar, "start_date_time": start,
                "end_date_time": start + timedelta(days=CALENDAR_DAYS),
            })
        except Exception:  # noqa: BLE001 - any failure of the calendar means "not available"
            _LOGGER.warning("Trip planner: calendar.get_events failed")
            return None
        entry = (response or {}).get(calendar)
        if not isinstance(entry, dict) or not isinstance(entry.get("events"), list):
            return None
        return [e for e in (_raw_event(item, horizon) for item in entry["events"]) if e is not None]

    def _waze_ready(self) -> bool:
        entry_id = self.config_entry.data.get(CONF_TRIP_WAZE_ENTRY)
        if not entry_id or not self.hass.services.has_service("waze_travel_time", "get_travel_times"):
            return False
        waze = self.hass.config_entries.async_get_entry(entry_id)
        return waze is not None and waze.state is ConfigEntryState.LOADED

    def _waze_region(self) -> str:
        waze = self.hass.config_entries.async_get_entry(self.config_entry.data.get(CONF_TRIP_WAZE_ENTRY) or "")
        return str(waze.data.get("region", "eu")).lower() if waze else "eu"

    async def _async_route(self, origin: str, destination: str) -> tuple[float, float] | None:
        try:
            response = await self._async_call("waze_travel_time", "get_travel_times", {
                "origin": origin, "destination": destination, "region": self._waze_region(), "units": "metric",
            })
            route = response["routes"][0]
            km, minutes = to_float(route["distance"]), to_float(route["duration"])
        except Exception:  # noqa: BLE001 - no route: the caller estimates
            return None
        return (km, minutes) if km is not None and minutes is not None and km > 0 else None

    async def _async_leg_table(
        self, legs: Iterable[tuple[str, str]], home: tuple[float, float], waze_ready: bool
    ) -> tuple[dict[tuple[str, str], tuple[float, float]], int]:
        """km and minutes per leg: cache first, then the route service (once per leg and at most MAX_NEW_ROUTES, in the
        order given), else a straight-line estimate."""
        cache = await self._async_load_legs()
        table: dict[tuple[str, str], tuple[float, float]] = {}
        estimated: set[str] = set()
        changed = False
        home_text = f"{home[0]:.4f},{home[1]:.4f}"
        # The home position is part of the key, rounded to about 100 m so a person or tracker does not miss every time.
        # Entries written before 0.4.10 say "home" instead: they never match again and age out of the cache.
        home_key = f"{home[0]:.3f},{home[1]:.3f}"
        asked: set[str] = set()
        for a, b in legs:
            key = leg_hash(home_key if a == HOME else a, home_key if b == HOME else b)
            if key in cache:
                table[(a, b)] = (cache[key][0], cache[key][1])
                continue
            route = None
            if waze_ready and key not in asked and len(asked) < MAX_NEW_ROUTES:
                asked.add(key)
                route = await self._async_route(home_text if a == HOME else a, home_text if b == HOME else b)
            if route is not None:
                cache[key] = [route[0], route[1]]
                changed = True
                table[(a, b)] = route
                continue
            estimated.add(key)
            table[(a, b)] = estimate_leg(a, b, home)
        if changed:
            await self._async_save_legs()
        return table, len(estimated)

    def _forecast_by_date(self) -> dict[date, dict[int, float]]:
        data = self.config_entry.data
        provider_type = data.get(CONF_FORECAST_PROVIDER, ForecastProvider.NONE)
        entity = data.get(CONF_FORECAST_SENSOR, "")
        if provider_type == ForecastProvider.NONE or not entity:
            return {}
        state = self.hass.states.get(entity)
        if state is None:
            return {}
        try:
            forecast = create_forecast_provider(provider_type, entity).get_forecast(
                {entity: {"state": state.state, "attributes": dict(state.attributes)}}
            )
        except Exception:  # noqa: BLE001 - a provider error means "no hourly forecast"
            _LOGGER.warning("Trip planner: forecast provider failed")
            return {}
        by_date: dict[date, dict[int, float]] = {}
        for hour in forecast.hourly_breakdown:
            start = dt_util.as_local(hour.start).replace(tzinfo=None) if hour.start.tzinfo else hour.start
            by_date.setdefault(start.date(), {}).setdefault(start.hour, 0.0)
            by_date[start.date()][start.hour] += max(to_float(hour.expected_kwh) or 0.0, 0.0)
        return by_date

    @staticmethod
    def _local_time(value: object) -> datetime | None:
        """An ISO time (a state or an attribute) as a local aware datetime, None when it is not a time."""
        if isinstance(value, str):
            try:
                value = dt_util.parse_datetime(value)
            except ValueError:
                return None
        return dt_util.as_local(value) if isinstance(value, datetime) else None

    @staticmethod
    def _hours(moment: datetime) -> float:
        return moment.hour + moment.minute / 60 + moment.second / 3600

    def _sun_hours(self) -> tuple[float, float] | None:
        """Next sunrise and sunset as local hours of the day (the bell curve uses them for tomorrow; minutes of drift)."""
        state = self.hass.states.get(E_SUN)
        if state is None:
            return None
        rising = self._local_time(state.attributes.get("next_rising"))
        setting = self._local_time(state.attributes.get("next_setting"))
        if rising is None or setting is None:
            return None
        return self._hours(rising), self._hours(setting)

    def _shaped_day(self, offset: int) -> tuple[dict[int, float] | None, str | None]:
        """bell-curve hours for today (offset 0) or tomorrow (1), and why there are none (or only some)."""
        arrays = (E_ARRAYS_TODAY, E_ARRAYS_TOMORROW)[offset]
        peaks = (E_PEAKS_TODAY, E_PEAKS_TOMORROW)[offset]
        found = []
        for array, peak in zip(arrays, peaks):
            peak_time = self._local_time(self._text(peak))
            found.append((self._energy_kwh(array), None if peak_time is None else self._hours(peak_time)))
        usable = [(kwh, peak) for kwh, peak in found if kwh is not None]
        if not usable:
            return None, "Solar array forecast unavailable: no solar credit."
        sun = self._sun_hours()
        window = sun_window(*sun) if sun else None
        if window is None:
            return None, "Sunrise or sunset unavailable: no solar credit."
        scale = self._num(E_FORECAST_SCALE)
        hours = shaped_hourly_kwh(usable, window, 1.0 if scale is None else scale)
        if len(usable) < len(arrays):
            return hours, f"{len(arrays) - len(usable)} of {len(arrays)} solar arrays unavailable: partial credit."
        return hours, None

    async def _async_conditions(self, horizon: list[date]) -> tuple[dict[date, str], bool]:
        if self.hass.states.get(E_WEATHER) is None:
            return {}, False
        try:
            response = await self._async_call("weather", "get_forecasts", {"entity_id": E_WEATHER, "type": "daily"})
            out: dict[date, str] = {}
            for item in response[E_WEATHER]["forecast"]:
                when = dt_util.parse_datetime(str(item.get("datetime", "")))
                if when is not None and item.get("condition"):
                    out[dt_util.as_local(when).date() if when.tzinfo else when.date()] = str(item["condition"])
        except Exception:  # noqa: BLE001 - the condition is message text only
            return {}, False
        return {d: out[d] for d in horizon if d in out}, True

    def _battery_assist(self) -> tuple[bool, float]:
        source = self._assist_source
        if source is None:
            return False, 80.0
        for sub_id, sub in getattr(self.config_entry, "subentries", {}).items():
            if sub.data.get(CONF_EV_SOC_ENTITY) and source.appliance_battery_assist.get(sub_id, False):
                return True, float(source.appliance_battery_assist_max_share.get(sub_id, 30.0))
        return False, 80.0

    def _k10_target(self, tomorrow: bool) -> float:
        entities = E_K10_TOMORROW if tomorrow else E_K10_TODAY
        values = [self._energy_kwh(e) for e in entities]
        return k10_target_0800(values[0], all(v is not None for v in values))

    # ------------------------------------------------------------------
    # Computation
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> TripSnapshot:
        async with self._lock:
            snapshot = await self._async_compute(dt_util.now())
            if (self._text(E_MASTER_MODE) or "") not in {"", MODE_ONE_OFF, *NIGHT_MODES} and (
                snapshot.status != MSG_NOT_NIGHT
            ):
                snapshot = await self._async_compute(dt_util.now())  # the night mode was left while computing
            if not snapshot.inputs_pending:
                self.async_stop_retry()
                if (
                    snapshot.status == MSG_NOT_NIGHT and self._text(E_MASTER_MODE) == MODE_ONE_OFF
                    and self.data.has_plan and self.data.plan_date == snapshot.plan_date
                ):
                    return self.data
            elif self._keeps_old(snapshot):
                return _kept(self.data, snapshot.computed_at)
            return snapshot

    def _keeps_old(self, new: TripSnapshot) -> bool:
        """Inputs are missing: the plan already made for the same night stays, unless the new one charges more."""
        old = self.data
        if not old.has_plan or old.plan_date != new.plan_date:
            return False
        # An input that was missing for the old plan as well is no reason to keep it
        return not new.has_plan or (bool(new.late - old.late) and new.target <= old.target)

    # ------------------------------------------------------------------
    # Retry (calendar or another input not ready: after a restart, at 20:55 or on the service)
    # ------------------------------------------------------------------

    async def async_first_plan(self) -> None:
        """Compute now (setup, 20:55 and the service); retries while the calendar or another input is not ready."""
        self.async_stop_retry()
        if not self._mode_watched:
            self._mode_watched = True
            self.config_entry.async_on_unload(
                async_track_state_change_event(self.hass, [E_MASTER_MODE], self._on_mode_state)
            )
        self._retrying = True
        calendar = self.config_entry.data.get(CONF_TRIP_CALENDAR)
        state = self.hass.states.get(calendar) if calendar else None
        if calendar and (state is None or state.state in UNKNOWN_STATES):
            self._retry_listener = async_track_state_change_event(self.hass, [calendar], self._on_calendar_state)
        await self.async_refresh()
        self._arm_retry_timer()

    @callback
    def async_stop_retry(self) -> None:
        """Cancel the timer, the calendar listener and a running retry; safe to call at any time."""
        self._retrying = False
        self._retry_count = 0
        for unsub in (self._retry_timer, self._retry_listener):
            if unsub is not None:
                unsub()
        self._retry_timer = self._retry_listener = None
        task, self._retry_task = self._retry_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _retry_budget_left(self) -> bool:
        return self._retrying and self._retry_count < len(RETRY_DELAYS)

    def _arm_retry_timer(self) -> None:
        if not self.data.inputs_pending or not self._retry_budget_left():
            self.async_stop_retry()
            return
        if self._retry_timer is not None:  # two overlapping runs: one timer chain
            self._retry_timer()
        delay = RETRY_DELAYS[self._retry_count]
        self._retry_count += 1
        self._retry_timer = async_call_later(self.hass, delay, self._on_retry_timer)

    @callback
    def _on_retry_timer(self, _now: datetime) -> None:
        self._retry_timer = None
        self._spawn_retry(rearm=True)

    @callback
    def _on_calendar_state(self, event: Event) -> None:
        new_state = event.data.get("new_state")
        if new_state is None or new_state.state in UNKNOWN_STATES:
            return
        if self._retry_listener is not None:
            self._retry_listener()
            self._retry_listener = None
        self._spawn_retry(rearm=False)

    @callback
    def _on_mode_state(self, event: Event) -> None:
        """Leaving the night modes removes the target, entering one plans it: the sensor never shows another mode's.

        Charge Now is a one-off in between: tonight's plan stays, others read it at 22:00.
        """
        new_state = event.data.get("new_state")
        if new_state is None or new_state.state in (*UNKNOWN_STATES, MODE_ONE_OFF):
            return
        if (new_state.state in NIGHT_MODES) != (self.data.has_plan and not self.data.inputs_pending):
            self.config_entry.async_create_background_task(
                self.hass, self.async_first_plan(), f"{DOMAIN}_trip_mode_plan"
            )

    def _spawn_retry(self, rearm: bool) -> None:
        if not self._retrying:
            return
        task = self.config_entry.async_create_background_task(
            self.hass, self._async_retry(rearm), f"{DOMAIN}_trip_retry"
        )
        if not task.done():  # a task that starts eagerly may already be finished
            self._retry_task = task

    async def _async_retry(self, rearm: bool) -> None:
        try:
            async with self._lock:
                pass  # wait for a compute in flight (for example a manual refresh) before deciding
            if not self._retrying:
                return  # that compute succeeded: nothing left to retry
            await self.async_refresh()
            if rearm:
                self._arm_retry_timer()
        finally:
            if self._retry_task is asyncio.current_task():
                self._retry_task = None

    def _empty(
        self, now: datetime, status: str, warnings: list[str] | None = None, plan_date: date | None = None,
        pending: bool = False,
    ) -> TripSnapshot:
        return TripSnapshot(
            computed_at=now, status=status, warnings=tuple(warnings or ()), plan_date=plan_date, inputs_pending=pending
        )

    async def _async_compute(self, now: datetime) -> TripSnapshot:
        data = self.config_entry.data
        warnings: list[str] = []
        plan_day = now.date() if now.hour >= 12 else now.date() - timedelta(days=1)
        if not data.get(CONF_TRIP_CALENDAR):
            return self._empty(now, MSG_NOT_CONFIGURED, plan_date=plan_day)

        mode = self._text(E_MASTER_MODE)
        cap = self._num(E_CAR_KWH)
        home = self._home_coords()
        if mode is None:
            return self._empty(
                now, "Trip planner: charge mode unavailable, nothing planned.", plan_date=plan_day,
                pending=self._late(E_MASTER_MODE),
            )
        if mode not in NIGHT_MODES:
            return self._empty(now, MSG_NOT_NIGHT, plan_date=plan_day)
        if cap is None or cap <= 0:
            return self._empty(now, MSG_NO_BATTERY, plan_date=plan_day, pending=self._late(E_CAR_KWH))
        if home is None:
            return self._empty(now, MSG_NO_ORIGIN, plan_date=plan_day, pending=True)

        min_days = int(min(max(self._num(E_HORIZON) or DEFAULTS[E_HORIZON], 1), 7))
        horizon = horizon_dates(plan_day, min_days)
        raw_events = await self._async_events(horizon)
        if raw_events is None:
            status = MSG_NO_CALENDAR_RETRYING if self._retry_budget_left() else MSG_NO_CALENDAR
            return self._empty(now, status, plan_date=plan_day, pending=True)

        book = PlaceBook(
            home=home, zones=self._zones(), aliases=parse_alias_table(self._text(E_PLACES) or ""),
            memory=";".join(filter(None, (self._text(e) for e in E_GEO))),
        )
        located = [resolve(e, book) for e in raw_events]
        trips_by_day, stops, unlocated, allday = await self._async_trips(
            located, horizon, home, warnings, dt_util.as_local(now).replace(tzinfo=None)
        )
        for item in unlocated[:MAX_NOT_LOCATED_LINES]:
            warnings.append(f"Not located: {item:%a %d %b %H:%M}")
        if len(unlocated) > MAX_NOT_LOCATED_LINES:
            warnings.append(f"Not located: {len(unlocated) - MAX_NOT_LOCATED_LINES} more")
        if allday:
            warnings.append(f"{allday} all-day event(s) ignored.")
        approx = sum(1 for e in located if e.kind == KIND_TRIP and e.approx and e.start.date() == horizon[0])
        if approx:
            warnings.append(f"{approx} approximate place(s) used (town only).")

        routine_text = self._text(E_ROUTINE)
        routine = parse_routine(routine_text)
        if routine is None:
            warnings.append("Routine km not available: none added.")
        surplus_days, conditions, source = await self._async_day_inputs(horizon, warnings, now.date())
        all_trips = [t for trips in trips_by_day.values() for t in trips]
        for d in horizon:
            if routine is not None and routine[d.weekday()] > 0 and not away_all_day(d, all_trips):
                midnight = datetime.combine(d, time.min)
                trips_by_day.setdefault(d, []).append(Trip(routine[d.weekday()], midnight, midnight))

        override = self._num(E_OVERRIDE)
        wh, wh_source = wh_per_km(override, self._text(E_LEARNED), self._num(E_DEFAULT_WH), cap)
        soc = next((v for v in (self._num(e) for e in E_SOC) if v is not None and v > 0), None)
        if soc is None:
            warnings.append("Battery level unknown: assumed empty.")
        assist_on, assist_share = self._battery_assist()
        strategy = data.get(CONF_BATTERY_STRATEGY)
        k10_target = 100.0 if strategy == BatteryStrategy.APPLIANCE_FIRST else self._k10_target(now.hour >= 12)
        solar_limit = self._num(E_SOLAR_LIMIT)
        if solar_limit is None:
            warnings.append("Solar limit unavailable: no solar credit.")
        storm_active = self._text(E_STORM)
        if storm_active is None:
            warnings.append("Storm sensor unavailable: no solar credit.")
        wx_flag = self._storm_warning(horizon[0], warnings)
        no_credit = solar_limit is None or storm_active is None
        night_cap = self._night_cap(warnings)

        params = Params(
            today=plan_day, mode=mode, battery_kwh=cap, wh_per_km=wh,
            min_target_pct=self._num_or(E_MIN_TARGET, warnings), surplus_margin_pct=self._num_or(E_MARGIN, warnings),
            solar_limit_pct=solar_limit if solar_limit is not None else 80.0, night_cap_pct=night_cap,
            charge_kw=self._num_or(E_CHARGE_KW, warnings), night_gain_pct=self._num_or(E_NIGHT_GAIN, warnings),
            k10_target_0800_pct=k10_target, k10_capacity_kwh=float(data.get(CONF_BATTERY_CAPACITY) or 0.0),
            k10_top_up_concurrent=self._text(E_CONCURRENT) == "on",
            battery_assist_on=assist_on, battery_assist_max_share_pct=assist_share,
            storm_active=storm_active in (None, "on"), storm_warning_tomorrow=wx_flag, horizon_min_days=min_days,
            car_limit_pct=self._car_limit(), car_home=self._flag(E_CAR_HOME), car_plugged=self._flag(E_CAR_PLUGGED),
        )
        days = [
            Day(d, tuple(trips_by_day.get(d, ())), None if no_credit else surplus_days.get(d), conditions.get(d, ""))
            for d in horizon
        ]
        result = plan(days, soc if soc is not None else 0.0, params)
        if all(d.hourly_surplus_kwh is None for d in days[:1]) and not no_credit:
            warnings.append("No hourly solar forecast: no solar credit.")
        warnings.extend(result.warnings)

        first = result.per_day[0]
        late = self._inputs_late()
        return TripSnapshot(
            computed_at=now, result=result, status=status_line(first, stops.get(horizon[0], 0), cap),
            warnings=tuple(warnings), days=tuple(day_row(r) for r in result.per_day),
            summary=tuple(day_line(r) for r in result.per_day), km=first.trips_km, kwh=first.trips_kwh,
            plan_date=plan_day, inputs={
                "wh_per_km": round(wh), "wh_source": wh_source, "forecast_source": source, "night_cap_pct": night_cap,
            },
            inputs_pending=(
                MSG_NO_ROUTES in warnings and bool(data.get(CONF_TRIP_WAZE_ENTRY))
            ) or bool(late),
            late=late,
        )

    def _zones(self) -> tuple[Zone, ...]:
        zones = []
        for state in self.hass.states.async_all("zone"):
            lat, lon = to_float(state.attributes.get("latitude")), to_float(state.attributes.get("longitude"))
            if lat is None or lon is None:
                continue
            radius = (to_float(state.attributes.get("radius")) or 0.0) / 1000
            name = str(state.attributes.get("friendly_name") or state.name or "").lower().strip()
            zones.append(Zone(name, lat, lon, radius, state.entity_id == "zone.home"))
        return tuple(zones)

    def _storm_warning(self, target_day: date, warnings: list[str]) -> bool:
        if self._text(E_WEATHER_ON) == "off":
            return False
        state = self.hass.states.get(E_WEATHER_WARNING)
        if state is None or state.state not in ("none", "yellow", "orange", "red"):
            warnings.append("Weather warning unavailable: no solar credit.")
            return True
        entries: list[Any] = []
        for key in ("warnings", "pending"):
            value = state.attributes.get(key)
            if isinstance(value, list):
                entries.extend(value)
        level = storm_warning_level(entries, target_day, lambda dt: dt_util.as_local(dt).replace(tzinfo=None))
        if level >= 2:
            warnings.append(f"Weather warning ({'red' if level >= 3 else 'orange'}): no solar credit.")
        return level >= 2

    async def _async_day_inputs(
        self, horizon: list[date], warnings: list[str], today: date
    ) -> tuple[dict[date, list[float] | None], dict[date, str], str]:
        baseline = parse_baseline(self._text(E_BASELINE))
        pool = pool_load_kw(self._text(E_POOL_POLICY))
        if baseline is None:
            warnings.append("Baseline table invalid: no solar credit.")
        if pool is None:
            warnings.append("Pool policy unavailable: no solar credit.")
        pv_by_date, sources = self._pv_by_date(horizon, warnings, today)
        surplus = {d: hourly_surplus(pv_by_date.get(d, {}), baseline, pool) for d in horizon}
        conditions, ok = await self._async_conditions(horizon)
        if not ok:
            warnings.append("Weather forecast unavailable: no conditions.")
        return surplus, conditions, forecast_source(sources)

    def _pv_by_date(
        self, horizon: list[date], warnings: list[str], today: date
    ) -> tuple[dict[date, dict[int, float]], set[str]]:
        """Hourly PV per day: the provider's own hours first, else the bell-curve curve for today and tomorrow."""
        provider = self._forecast_by_date()
        pv: dict[date, dict[int, float]] = {}
        sources: set[str] = set()
        for d in horizon:
            if provider.get(d):
                pv[d] = provider[d]
                sources.add(SRC_PROVIDER)
                continue
            offset = (d - today).days
            if offset not in (0, 1):
                continue
            hours, note = self._shaped_day(offset)
            if note and d == horizon[0]:
                warnings.append(note)
            if hours:
                pv[d] = hours
                sources.add(SRC_SHAPED)
        return pv, sources

    async def _async_trips(
        self, located: list[Located], horizon: list[date], home: tuple[float, float], warnings: list[str],
        now: datetime | None = None,
    ) -> tuple[dict[date, list[Trip]], dict[date, int], list[datetime], int]:
        """Trips per day with the day's km on its longest lane; also stops per day, unlocated starts, all-day count.

        Events that run into the first day overlap, so the car is at one of them: the longest one gives the km, on the
        day it ends. That is the way home, plus the way there when it has not begun at ``now``. A chain that starts
        meanwhile starts from there, not from home.
        """
        first = datetime.combine(horizon[0], time.min)
        timed = [e for e in located if e.kind != KIND_ALL_DAY and e.start.date() <= horizon[-1]
                 and (e.start >= first or e.end > first)]
        places = [e for e in timed if e.kind == KIND_TRIP and e.token != HOME]
        at_home = [e for e in timed if e.kind == KIND_TRIP and e.token == HOME]
        unlocated = sorted(e.start for e in timed if e.kind == KIND_UNLOCATED)
        allday = sum(1 for e in located if e.kind == KIND_ALL_DAY)
        running = [e for e in places if e.start < first]
        by_day: dict[date, list[Located]] = {}
        for e in places:
            if e.start >= first:
                by_day.setdefault(e.start.date(), []).append(e)
        lanes_by_day = {
            d: [with_home_stops(lane, at_home, home) for lane in assign_lanes(by_day[d])] for d in sorted(by_day)
        }

        def start_of(lane: Lane) -> str:
            out = [e for e in running if e.end > lane.events[0].start]
            near = min(out, key=lambda e: estimate_leg(e.token, lane.events[0].token, home)[0], default=None)
            return near.token if near else HOME

        needed = dict.fromkeys([
            *((e.token, HOME) for e in running),
            *(leg for lanes in lanes_by_day.values() for lane in lanes for leg in lane_legs(lane, start_of(lane))),
        ])
        waze_ready = self._waze_ready() if needed else True
        table, estimated = await self._async_leg_table(needed, home, waze_ready)
        if needed and not waze_ready:
            warnings.append(MSG_NO_ROUTES)
        elif estimated:
            warnings.append(f"{estimated} route(s) estimated.")

        out: dict[date, list[Trip]] = {}
        stops: dict[date, int] = {}
        ways: list[Trip] = []
        for e in running:
            km, minutes = table[(e.token, HOME)]
            ahead = now is not None and e.start > now
            # A return after the planned days brings no km into them, only the absence.
            ways.append(Trip(
                (2 * km if ahead else km) if e.end.date() in horizon else 0.0, e.start, e.end,
                minutes if ahead else 0.0, minutes,
            ))
            stops[e.end.date()] = stops.get(e.end.date(), 0) + 1
        way = max(ways, key=lambda t: t.km, default=None)
        for t in ways:
            d = t.end.date() if t.end.date() in horizon else horizon[0]
            out.setdefault(d, []).append(t if t is way else replace(t, km=0.0))
        for d, lanes in lanes_by_day.items():
            lane_km = [sum(table[leg][0] for leg in lane_legs(lane, start_of(lane))) for lane in lanes]
            longest = lane_km.index(max(lane_km))
            if way is not None and way.end.date() == d and start_of(lanes[longest]) != HOME:
                # The chain goes on from the running event and has its own way home: the longer of the two counts.
                if lane_km[longest] < way.km:
                    longest = -1
                else:
                    out[d] = [replace(t, km=0.0) if t is way else t for t in out[d]]
            for index, lane in enumerate(lanes):
                previous = start_of(lane)
                for position, ev in enumerate(lane.events):
                    if ev.token == HOME:
                        previous = HOME
                        continue
                    after = lane.events[position + 1] if position + 1 < len(lane.events) else None
                    km, minutes = table.get((previous, ev.token), (0.0, 0.0))
                    if after is None or after.token == HOME:
                        back_km, back_min = table[(ev.token, HOME)]
                        trip = Trip(km + back_km, ev.start, ev.end, minutes, back_min)
                    else:  # the car stays out until the next event
                        trip = Trip(km, ev.start, after.start, minutes, 0.0)
                    out.setdefault(d, []).append(trip if index == longest else replace(trip, km=0.0))
                    previous = ev.token
            stops[d] = stops.get(d, 0) + len(by_day[d])
        return out, stops, unlocated, allday


def _kept(old: TripSnapshot, now: datetime | None) -> TripSnapshot:
    """The good plan for the same night, after a run that could not read its inputs."""
    lines = [w for w in old.warnings if not w.startswith(KEPT_PREFIX)]
    made = f"{old.computed_at:%H:%M}" if old.computed_at else "earlier"
    lines.append(f"{KEPT_PREFIX} {now:%H:%M}: plan from {made} kept." if now else f"{KEPT_PREFIX}: plan kept.")
    return replace(old, warnings=tuple(lines), inputs_pending=True)


def _local_naive(text: str) -> datetime | None:
    """Local naive time; None when it is no time. Raises OverflowError at the edges of the calendar."""
    try:
        when = dt_util.parse_datetime(text)
    except ValueError:
        return None
    return dt_util.as_local(when).replace(tzinfo=None) if when is not None and when.tzinfo else when


def _raw_event(item: Any, horizon: list[date] | None = None) -> RawEvent | None:
    """One calendar item; None when it cannot be read or is an all-day event outside ``horizon``.

    The end is capped after the horizon, so an event without a real end cannot break the date arithmetic.
    """
    if not isinstance(item, dict):
        return None
    start, end = str(item.get("start", "")), str(item.get("end", ""))
    location, description = str(item.get("location") or ""), str(item.get("description") or "")
    if "T" not in start:
        day, until = dt_util.parse_date(start[:10]), dt_util.parse_date(end[:10])
        if horizon and day and (day > horizon[-1] or max(until or day, day + timedelta(days=1)) <= horizon[0]):
            return None
        return RawEvent(None, None, location, description)
    try:
        begin = _local_naive(start)
    except OverflowError:
        return None
    if begin is None:
        return None
    try:
        finish = _local_naive(end) or begin
    except OverflowError:
        finish = datetime.max
    latest = datetime.combine(horizon[-1], time.min) + timedelta(days=2) if horizon else datetime.max
    return RawEvent(begin, max(min(finish, latest), begin), location, description)
