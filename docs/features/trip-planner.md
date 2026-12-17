# Trip planner

Plans the night charge of the car from tomorrow's calendar trips. It runs at 20:55 and on demand, and only publishes
sensors; it never writes a helper or talks to the car. Your own automation applies the result.

Privacy: only km, kWh and % leave the integration. Event titles and places are never stored, logged or exposed.

## Setup

In the integration options choose the calendar, the Waze Travel Time entry and the origin. Without a calendar the planner
is off and its sensors are not created; existing ones are removed.

The planner also reads entities with fixed names. Check the list under [Entities it reads](#entities-it-reads) first.

## Sensors

| Entity | State | Notes |
| --- | --- | --- |
| `sensor.pv_excess_control_trip_night_target` | night target in %, `unknown` unless the charge mode is Charge at Night or Solar + Night Buffer | attributes: `km`, `kwh`, `solar_credit_kwh`, `solar_credit_pct`, `per_day`, `status`, `warnings`, `computed_at`, `days`, `estimate_0800_pct`, `car_limit_pct`, `night_cap_pct`, `floor_pct`, `trips_need_pct` |
| `sensor.pv_excess_control_trip_planned_grid_kwh_tonight` | kWh to charge from the grid tonight | `unavailable` without a plan, never 0 |
| `sensor.pv_excess_control_trip_planned_solar_kwh_tomorrow` | kWh to charge from solar tomorrow | `unavailable` without a plan, never 0 |

`days` holds up to 7 rows (`date, weekday, grid_kwh, grid_start, grid_end, grid_to_pct, solar_kwh, solar_start,
solar_end, solar_to_pct, trips_km, trips_kwh, soc_morning, soc_evening, forecast_kwh, home_hours, note`). It is an empty
list, never missing, when there is no plan, for example while the calendar is unavailable. `days`, `per_day` and `warnings` are
excluded from the recorder.

`grid_end` never passes the car stop at 08:00 (the Tesla Plugin Guard stops the car then). `grid_kwh` and `grid_to_pct`
are what the learned night gain (`input_number.trip_planner_night_gain`, measured over 22:00 to 08:00) can deliver by
that time. If that is less than the goal, `warnings` says "car stops at 08:00: up to about N%, goal G%".

`estimate_0800_pct` is a best case, not a forecast: the car plugged in at 22:00, the learned rate, no stop. It reads the
car limit like the 21:00 writer does (`number.tesla_ble_charging_limit` if 50 or more, else `number.tesla_charge_limit`)
and takes the writer's raise into account: a limit below a goal of 50 or more is raised to the goal, so it caps nothing.
Only a limit the writer leaves below the estimate caps it, and `warnings` says "car limit N% is below the goal G%: the
car stops at N%". `car_limit_pct` is the limit used (`null` when unknown or not trusted). When
`binary_sensor.tesla_home_best` or `binary_sensor.tesla_plugged_best` is off at plan time the limit read is not
trusted and `warnings` says "car away at plan time: estimate assumes plug-in at 22:00 and the car limit at the goal"
("car not plugged in at plan time: ..." when home). None of this changes the target, the floor, the credit or a `days`
number.

## Service

`pv_excess_control.trip_plan_refresh` recomputes the plan now.

## Helper

`input_number.trip_planner_horizon_min_days` (1 to 7, default 2): the least number of days planned ahead.

`input_number.trip_planner_night_cap_pct` (50 to 90, step 5, set to 80): the night ceiling, strict. No night target, no
planner floor (`floor_pct`) and no look-ahead goal passes it, trip nights included. Without trips that need more, the
target is at most the cap: `max(floor, min(solar limit, cap) - solar credit)`. Missing, unknown or outside 50 to 90 means
80. When the trips need more than the cap (floor or look-ahead, rounded to 5), the numbers stop at the cap, the real need
stays in the `trips_need_pct` attribute and `warnings` says "trips need N%, capped at C%". The owner who wants more
raises the helper (up to 90) or sets tonight's limit slider / night target by hand (21:00 to 22:00), which still wins
over the planner. The cap used is the `night_cap_pct` attribute.

## Entities it reads

The names are fixed (the `E_*` constants in `trip_coordinator.py`) and match one specific installation. Without the
required ones, leave the calendar option empty: the planner stays off and the rest of the integration works normally.

Required, without them there is no plan:

| Entity | Meaning |
| --- | --- |
| `input_select.tesla_charge_mode_helper` | charge mode; a plan needs `Charge at Night` or `Solar + Night Buffer` |
| `input_number.solar_advice_car_battery_kwh` | usable battery size of the car |
| origin (integration option, default `zone.home`) | needs `latitude` and `longitude` |

Optional, with the value used when missing (`warnings` names most of them):

| Entity | Meaning | Without it |
| --- | --- | --- |
| `sensor.tesla_ble_charge_level`, else `sensor.tesla_battery_level` | car battery level | assumed empty |
| `input_number.tesla_solar_limit_pct` | charge limit on solar | no solar credit, limit 80 |
| `input_text.solar_advice_baseline_kw` | house load, 24 comma-separated kW values | no solar credit |
| `input_select.tesla_pool_policy` | pool load during the day: `Car Priority` or a name starting with `Winter` = 0 kW, `Everything Together` = 3.8 kW | no solar credit |
| `binary_sensor.k10_storm_active` | storm mode of the home battery | no solar credit |
| `input_select.k10_top_up_concurrent` | read, but has no effect on the plan yet | off |
| `input_boolean.trip_planner_weather`, `sensor.weather_warning_level` | weather warnings; switch the first one off to ignore them | no solar credit |
| `sensor.energy_production_today_2` / `_3`, `sensor.energy_production_tomorrow_2` / `_3`, their `sensor.power_highest_peak_time_*`, `sun.sun` | solar per array, used when the forecast provider has no hourly data | no solar credit |
| `sensor.solar_forecast_today`, `sensor.solar_forecast_tomorrow` | sets the morning target of the home battery | 35 % |
| `input_number.solar_advice_forecast_scale` | correction factor for the forecast | 1 |
| `input_number.trip_planner_min_target` | lowest target in % | 40 |
| `input_number.trip_planner_surplus` | margin on top of the trips in % | 25 |
| `input_number.trip_planner_charge_kw` | charging power in kW | 4.2 |
| `input_number.trip_planner_night_gain` | % charged in a whole night | 40 |
| `input_number.trip_planner_night_cap_pct` | night ceiling in % | 80 |
| `input_number.trip_planner_horizon_min_days` | days planned ahead | 2 |
| `input_number.trip_planner_wh_per_km_override`, `input_text.trip_planner_learned` (`km;percent`), `input_number.trip_planner_wh_per_km_default` | consumption, first valid one wins | built-in default |
| `input_text.trip_planner_routine_km` | daily routine, 7 values Monday to Sunday separated by `;` | none |
| `input_text.trip_planner_places` | your place names, `name=lat,lon;name=lat,lon` | none |
| `input_text.trip_planner_geo_1` to `_3` | place memory | none |
| `number.tesla_ble_charging_limit`, `number.tesla_charge_limit`, `binary_sensor.tesla_home_best`, `binary_sensor.tesla_plugged_best` | only for the estimate | no car limit in the estimate |
| `weather.forecast_home` | condition shown per day | no conditions |
