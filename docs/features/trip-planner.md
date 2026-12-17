# Trip planner

Plans the night charge of the car from tomorrow's calendar trips. It runs at 20:55 and on demand, and only publishes
sensors; it never writes a helper or talks to the car. Your own automation applies the result.

It runs again when the charge mode enters or leaves the night modes. `Charge Now` is a one-off: a plan already made for that night stays. When the calendar or another input is not ready it
retries after 1 and 2 minutes, so before 21:00, then less often for about two hours. Until then a plan already made for
the same night stays, and `warnings` says "Inputs not available at 20:55: plan from 19:55 kept". If the calendar can be
read and only another input is missing, the new plan replaces it when its target is higher.

## Privacy

Event titles and addresses are never stored, logged or shown by this integration. Positions and times are not fully
private:

- **Waze:** with a Waze entry, the coordinates of home and of the places in your calendar are sent to Waze, once per new
  route.
- **Recorder:** Home Assistant stores every service call as a `call_service` event, including those coordinates. They stay
  in the database and its backups until the recorder purges them.
- **Your helpers:** `input_text.trip_planner_places` and `input_text.trip_planner_geo_1` to `_3` hold coordinates as plain
  states. The recorder stores them too.
- **Sensor:** `warnings` shows the start time of events without a known place to every user of Home Assistant. It is not
  recorded. `km`, `kwh` and `status` are recorded, so the history shows when you travel and how far.
- **Distance cache:** `.storage/pv_excess_control.trip_km_cache.<entry_id>` holds short hashes and km. Someone who has the
  file and knows roughly where home is can work out the places. Treat it, and backups, as private.

To keep the coordinates out of the database, add this to `configuration.yaml`. It stops recording *all* `call_service`
events, not only these:

```yaml
recorder:
  exclude:
    event_types:
      - call_service
    entities:
      - input_text.trip_planner_places
      - input_text.trip_planner_geo_1
      - input_text.trip_planner_geo_2
      - input_text.trip_planner_geo_3
```

Without a Waze entry nothing is sent and the distances are estimates.

## Setup

In the integration options choose the calendar, the Waze Travel Time entry and the origin. Without a calendar the planner
is off and its sensors are not created; existing ones are removed.

The planner also reads entities with fixed names. Check the list under [Entities it reads](#entities-it-reads) first.

## Sensors

| Entity | State | Notes |
| --- | --- | --- |
| `sensor.pv_excess_control_trip_night_target` | night target in %, `unknown` unless the charge mode is Charge at Night or Solar + Night Buffer (during Charge Now it keeps the plan already made for that night) | attributes: `km`, `kwh`, `solar_credit_kwh`, `solar_credit_pct`, `per_day`, `status`, `warnings`, `computed_at`, `days`, `estimate_0800_pct`, `car_limit_pct`, `night_cap_pct`, `floor_pct`, `trips_need_pct`, `plan_date` (the evening it was made for), `wh_per_km`, `wh_source` (`override`, `learned` or `default`), `forecast_source` (`provider`, `shaped`, `mixed` or `none`) |
| `sensor.pv_excess_control_trip_planned_grid_kwh_tonight` | kWh to charge from the grid tonight | `unavailable` without a plan, never 0 |
| `sensor.pv_excess_control_trip_planned_solar_kwh_tomorrow` | kWh to charge from solar tomorrow | `unavailable` without a plan, never 0 |

`days` holds up to 7 rows (`date, weekday, grid_kwh, grid_start, grid_end, grid_to_pct, solar_kwh, solar_start,
solar_end, solar_to_pct, trips_km, trips_kwh, soc_morning, soc_evening, forecast_kwh, home_hours, note`). It is an empty
list, never missing, when there is no plan, for example while the calendar is unavailable. `days`, `per_day` and `warnings` are
excluded from the recorder.

## Days and events

The plan runs from tomorrow to the coming Sunday, at least `input_number.trip_planner_horizon_min_days` days. Before noon
it starts with today.

A place is looked up in this order: coordinates in the location, coordinates with 4 or more decimals in the description,
your place names (whole words), a zone name, the place memory. Inside other text, coordinates in the location also need
4 decimals. Within 250 m of home counts as home.

- **No known place:** adds no km; `warnings` says "Not located: Tue 06 Jan 09:00". So does a map link without
  coordinates. Online meetings (Zoom, Teams, Google Meet, Webex, or any link alone) and events without a location are
  ignored silently, unless the text also names a known place.
- **All-day events:** never add km, also not with a place. `warnings` counts those on the planned days.
- **At home:** an event at home changes nothing, the car is there.
- **Several stops:** between two events the car goes home when an event at home lies between them, or when at least an hour
  is left there and more than the two drives take. The km then include the way home and back, and the time at home can
  charge. Otherwise the car counts as away until the last stop.
- **Already under way:** an event that began earlier counts as away until it ends; only its way home adds km, on that day. One that
  begins later tonight and ends after midnight also adds the way there. An event meanwhile is reached from there, not
  from home. An event that ends before midnight tonight is not read.
- **Routine km:** not added on a day the car is never home.
- **Overlapping events:** only the chain with the most km counts; the car is away during all of them.
- **New routes:** at most 12 Waze lookups per run, the soonest day first. The rest is estimated ("N route(s) estimated")
  and looked up on the next run.

The night charge counts only while the car is at home, and only until the first departure of the day. If that is not
enough, `warnings` says "car leaves at 04:15: up to about 55%, goal 75%" or "car away all night: ...". Nights away later in
the plan raise tonight's target, up to the night cap.

`grid_end` never passes the car stop at 08:00 (the Tesla Plugin Guard stops the car then). `grid_kwh` and `grid_to_pct`
are what the learned night gain (`input_number.trip_planner_night_gain`, measured over 22:00 to 08:00) can deliver by
that time. If that is less than the goal, `warnings` says "car stops at 08:00: up to about N%, goal G%".

`estimate_0800_pct` is a best case, not a forecast: the car plugged in at 22:00 or when it gets home, the learned rate, no
stop. After an early departure it is the level at the departure. It reads the
car limit like the 21:00 writer does (`number.tesla_ble_charging_limit` if 50 or more, else `number.tesla_charge_limit`)
and takes the writer's raise into account: a limit below a goal of 50 or more is raised to the goal, so it caps nothing.
Only a limit the writer leaves below the estimate caps it, and `warnings` says "car limit N% is below the goal G%: the
car stops at N%". `car_limit_pct` is the limit used (`null` when unknown or not trusted). When
`binary_sensor.tesla_home_best` or `binary_sensor.tesla_plugged_best` is off at plan time the limit read is not
trusted and `warnings` says "car away at plan time: estimate assumes plug-in at 22:00 and the car limit at the goal"
("car not plugged in at plan time: ..." when home). None of this changes the target, the floor, the credit or a `days`
number.

## Service

`pv_excess_control.trip_plan_refresh` recomputes the plan now, with the same retries as at 20:55.

## Helper

`input_number.trip_planner_horizon_min_days` (1 to 7, default 2): the least number of days planned ahead.
[`trip-planner-helpers.json`](../../trip-planner-helpers.json) holds its definition; the other helpers are yours to create.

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
