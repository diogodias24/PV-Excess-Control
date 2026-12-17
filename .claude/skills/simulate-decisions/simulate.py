"""Closed-loop simulation of the real Optimizer over many cycles, optionally against another git version.

    .venv/bin/python .claude/skills/simulate-decisions/simulate.py --against HEAD

ponytail: one house model at the optimizer level. Not modelled: planner, safety brake, the
dynamic-current write throttle, feed-in prices and slow devices. Add one when a change touches it.
"""
from __future__ import annotations

import argparse
import ast
import inspect
import io
import json
import logging
import math
import random
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass, fields
from datetime import datetime, time, timedelta
from pathlib import Path

# The current folder when run from the repository, so a copy of this file works too
REPO = Path.cwd() if Path("custom_components").is_dir() else Path(__file__).resolve().parents[3]
START = datetime(2026, 6, 22, 10, 0)
VOLT = 230.0
BATTERY_KWH = 10.0
BATTERY_MAX_W = 5000.0

# A made-up house. Keys are ApplianceConfig fields; --set changes them.
CAR = dict(id="car", priority=10, nominal_power=7360.0, dynamic_current=True, current_entity="number.car",
           min_current=6.0, max_current=32.0, current_step=1.0, switch_interval=600, restart_interval=300)
PUMP = dict(id="pump", priority=100, nominal_power=1000.0, switch_interval=900, restart_interval=900,
            averaging_window=120)
HEATER = dict(id="heater", priority=500, nominal_power=2000.0, switch_interval=300)


@dataclass
class Scenario:
    """Solar and house load (W) by minute, what the sensors hide, and who is there."""

    about: str
    solar: object
    load: object
    apps: tuple = (CAR, PUMP, HEATER)
    soc: float = 80.0
    hidden: object = lambda m: ()  # any of "excess", "soc" for this minute
    hours: float = 6.0
    price: object = lambda m: 0.25  # grid price by minute; below 0.10 is cheap


def noise(seed: int, choices: list[float], minutes: int = 2):
    rng = random.Random(seed)
    table = [rng.choice(choices) for _ in range(2000)]
    return lambda m: table[int(m // minutes)]


_clouds, _sky = noise(1, [1.0, 1.0, 0.9, 0.5, 0.25]), noise(2, [-600.0, -200.0, 0.0, 200.0, 600.0], 1)
_spikes = noise(3, [0.0] * 14 + [2500.0], 1)
SCENARIOS = {
    "steady_sun": Scenario("7 kW, small noise", lambda m: 7000 + _sky(m), lambda m: 500),
    "fading_sun": Scenario("8 kW falling to 0.8 kW", lambda m: max(8000 - 20 * m, 800), lambda m: 500),
    "car_arrives_late": Scenario("car may start from minute 120, sun falling 20 W/min", lambda m: 9000 - 20 * m,
                                 lambda m: 500, apps=({**CAR, "start_after": time(12, 0)},)),
    "broken_clouds": Scenario("7 kW cut to 25-100 % every 2 min", lambda m: 7000 * _clouds(m), lambda m: 500),
    "kettle": Scenario("pump only, 1-minute 2.5 kW spikes", lambda m: 2300, lambda m: 400 + _spikes(m), apps=(PUMP,)),
    "sudden_load": Scenario("a 4 kW oven from minute 60 to 120", lambda m: 6000, lambda m: 4500 if 60 <= m < 120 else 500),
    "blind_excess": Scenario("no excess reading for 20 min in every hour", lambda m: 5000 + _sky(m), lambda m: 500,
                             hidden=lambda m: ("excess",) if m % 60 >= 40 else ()),
    "blind_assist": Scenario("Battery Assist car, no excess reading from minute 60 to 80", lambda m: 5000 + _sky(m),
                             lambda m: 500, hidden=lambda m: ("excess",) if 60 <= m < 80 else (), soc=90.0, hours=2.0,
                             apps=({**CAR, "battery_assist_enabled": True, "battery_assist_max_share": 30.0,
                                    "battery_assist_min_soc": 50.0},)),
    "blind_assist_floor": Scenario("as above, but little sun and the assist floor is reached while blind",
                                   lambda m: 2800, lambda m: 500, soc=55.0, hours=2.5,
                                   hidden=lambda m: ("excess",) if 10 <= m < 65 else (),
                                   apps=({**CAR, "battery_assist_enabled": True, "battery_assist_max_share": 50.0,
                                          "battery_assist_min_soc": 50.0},)),
    "cheap_night": Scenario("cheap grid from minute 10 to 100, readings missing often and from 60 to 130",
                            lambda m: 0, lambda m: 500, hours=2.5, price=lambda m: 0.05 if 10 <= m < 100 else 0.25,
                            hidden=lambda m: ("excess",) if 60 <= m < 130 or m % 5 == 4 else (),
                            apps=({**CAR, "allow_grid_supplement": True, "cheap_grid_target_current": 16.0},)),
    "patchy_import": Scenario("sun gone after 20 min, one better reading every 4 min", lambda m: 3500 if m < 20 else 0,
                              lambda m: 500 if m < 20 or m % 4 else -1900, apps=({**HEATER, "switch_interval": 3600},),
                              hours=2.0),
    "blind_soc": Scenario("battery at its minimum, SoC sensor out half the time", lambda m: 3500 + _sky(m),
                          lambda m: 1500, soc=20.0, hidden=lambda m: ("soc",) if m % 20 >= 10 else ()),
    "soc_at_start_gate": Scenario("battery hovering at the pump's start level",
                                  lambda m: max(650 + 1500 * math.sin(m / 4), 0), lambda m: 500,
                                  apps=({**PUMP, "min_battery_soc_start": 81.5},)),
}


def simulate(sc: Scenario, interval: int, overrides: dict, trace: bool = False) -> dict[str, float]:
    """Run one scenario with the integration code that is importable now."""
    from custom_components.pv_excess_control import models as m
    from custom_components.pv_excess_control.optimizer import Optimizer

    def build(cls, **kw):
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in kw.items() if k in known})

    blank = dict(phases=1, actual_power_entity=None, dynamic_current=False, current_entity=None, min_current=0.0,
                 max_current=0.0, ev_soc_entity=None, ev_connected_entity=None, is_big_consumer=False,
                 battery_max_discharge_override=None, on_only=False, min_daily_runtime=None, max_daily_runtime=None,
                 schedule_deadline=None, allow_grid_supplement=False, max_grid_power=None, restart_interval=None)
    apps = [build(m.ApplianceConfig, **{**blank, "name": a["id"], "entity_id": f"switch.{a['id']}", **a,
                                        **overrides.get(a["id"], {})}) for a in sc.apps]
    clock = START
    options = dict(grid_voltage=VOLT, now_provider=lambda tz=None: clock)
    opt = Optimizer(**{k: v for k, v in options.items() if k in inspect.signature(Optimizer).parameters})
    if not hasattr(opt, "_now"):  # code without an injectable clock, such as upstream's
        from custom_components.pv_excess_control import optimizer as module

        module.datetime = type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: clock)})
    accepted = set(inspect.signature(opt.optimize).parameters)
    on = {a.id: False for a in apps}
    amps = {a.id: 0.0 for a in apps}
    last: dict[str, datetime] = {}
    runtime = {a.id: timedelta() for a in apps}
    runs: list[float] = []
    started: dict[str, datetime] = {}
    soc, protected, limit, history = sc.soc, False, BATTERY_MAX_W, []
    out = dict(switches=0, shortest_run_min=math.inf, appliance_kwh=0.0, grid_kwh=0.0, battery_kwh=0.0,
               export_kwh=0.0, blind_raises=0, unused_min=0.0)
    hours = interval / 3600
    plan = m.Plan(clock, timedelta(hours=12), [], m.BatteryTarget(90.0, clock, m.BatteryStrategy.BALANCED), 0.8)

    def power(a) -> float:
        return 0.0 if not on[a.id] else amps[a.id] * VOLT * a.phases if a.dynamic_current else a.nominal_power

    for step in range(int(sc.hours * 3600 / interval)):
        minute = step * interval / 60
        clock = START + timedelta(minutes=minute)
        solar, hidden = sc.solar(minute), sc.hidden(minute)
        load = sc.load(minute) + sum(power(a) for a in apps)
        excess = solar - load
        # Physics of this interval: the battery takes the difference first, then the grid.
        room = (100 - soc) / 100 * BATTERY_KWH / hours * 1000
        store = soc / 100 * BATTERY_KWH / hours * 1000
        to_battery = max(-min(BATTERY_MAX_W, store, limit), min(excess, BATTERY_MAX_W, room))
        rest = excess - to_battery
        soc += to_battery * hours / 1000 / BATTERY_KWH * 100
        out["battery_kwh"] += max(-to_battery, 0) * hours / 1000
        out["grid_kwh"] += max(-rest, 0) * hours / 1000
        out["export_kwh"] += max(rest, 0) * hours / 1000
        out["appliance_kwh"] += sum(power(a) for a in apps) * hours / 1000
        if not any(on.values()) and excess > max(1430 if a.dynamic_current else a.nominal_power + 200 for a in apps):
            out["unused_min"] += interval / 60

        reading = m.PowerState(
            pv_production=solar, grid_export=max(rest, 0.0), grid_import=max(-rest, 0.0), load_power=load,
            excess_power=None if "excess" in hidden else excess, battery_soc=None if "soc" in hidden else soc,
            battery_power=to_battery, ev_soc=None, timestamp=clock)
        history = [*history, reading][-max(60, 1800 // interval):]
        states = [build(m.ApplianceState, appliance_id=a.id, is_on=on[a.id], current_power=power(a),
                        current_amperage=amps[a.id] if on[a.id] else None, runtime_today=runtime[a.id],
                        energy_today=0.0, last_state_change=last.get(a.id), ev_connected=None) for a in apps]
        kw = dict(power_state=reading, appliances=apps, appliance_states=states, plan=plan, power_history=history,
                  tariff=m.TariffInfo(sc.price(minute), 0.0, 0.10, 0.10), min_battery_soc=20.0, min_battery_soc_hysteresis=5.0,
                  battery_protection_active=protected, battery_soc_configured=True, controller_interval=interval)
        result = opt.optimize(**{k: v for k, v in kw.items() if k in accepted})
        action = result.battery_discharge_action
        limit = action.max_discharge_watts if action.should_limit else BATTERY_MAX_W
        protected = getattr(result.battery_discharge_action, "soc_protection_active", False)

        by_id = {a.id: a for a in apps}
        for d in result.decisions:
            a = by_id[d.appliance_id]
            want = {"on": True, "set_current": True, "off": False}.get(str(getattr(d.action, "value", d.action)), on[a.id])
            if want != on[a.id]:
                # As PvExcessCoordinator._apply_decisions: a switch waits for its interval
                restart = getattr(a, "restart_interval", None)
                wait = a.switch_interval if on[a.id] or restart is None else restart
                if not d.bypasses_cooldown and a.id in last and (clock - last[a.id]).total_seconds() < wait:
                    continue
                on[a.id], last[a.id] = want, clock
                out["switches"] += 1
                if want:
                    started[a.id] = clock
                else:
                    runs.append((clock - started[a.id]).total_seconds() / 60)
                if trace:
                    print(f"  {minute:6.1f} min  excess {excess:6.0f} W  SoC {soc:3.0f} %  "
                          f"{a.id} {'ON' if want else 'OFF'}: {d.reason}")
            if want and a.dynamic_current:
                target = d.target_current or amps[a.id] or a.min_current
                out["blind_raises"] += "excess" in hidden and amps[a.id] > 0 and target > amps[a.id]
                amps[a.id] = target
            elif not want:
                amps[a.id] = 0.0
        for a in apps:
            runtime[a.id] += timedelta(seconds=interval) if on[a.id] else timedelta()
    out["shortest_run_min"] = min(runs) if runs else math.nan
    return {k: round(v, 2) for k, v in out.items()}


def run_at(root: Path, names: list[str], interval: int, overrides: dict) -> dict[str, dict[str, float]]:
    """Simulate with the code under ``root``, in its own process so two versions never mix."""
    args = json.dumps([names, interval, overrides])
    done = subprocess.run([sys.executable, __file__, "--worker", str(root), args], capture_output=True, text=True)
    if done.returncode:
        sys.exit(f"Simulation failed for {root}:\n{done.stderr[-2000:]}")
    return json.loads(done.stdout.splitlines()[-1])


def parse_settings(items: list[str]) -> dict[str, dict]:
    """['pump.switch_interval=300'] -> {'pump': {'switch_interval': 300}}"""
    from custom_components.pv_excess_control.models import ApplianceConfig

    known = {f.name for f in fields(ApplianceConfig)}
    result: dict[str, dict] = {}
    for item in items:
        path, _, value = item.partition("=")
        app, _, field = path.partition(".")
        if app not in {"car", "pump", "heater"} or field not in known or not value:
            sys.exit(f"--set needs car|pump|heater.<ApplianceConfig field>=value, got {item!r}")
        result.setdefault(app, {})[field] = ast.literal_eval(value)
    return result


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("scenario", nargs="*", help=f"default: all of {', '.join(SCENARIOS)}")
    p.add_argument("--against", metavar="REF", help="also run the code of this git version")
    p.add_argument("--interval", type=int, default=60, choices=[15, 30, 60], help="controller interval in s")
    p.add_argument("--set", action="append", default=[], metavar="APP.FIELD=VALUE", help="change a setting in both runs")
    p.add_argument("--trace", action="store_true", help="print every switch of the current code")
    a = p.parse_args()
    sys.path.insert(0, str(REPO))
    logging.disable(logging.CRITICAL)
    names, overrides = a.scenario or list(SCENARIOS), parse_settings(a.set)
    if unknown := set(names) - set(SCENARIOS):
        p.error(f"unknown scenario: {', '.join(sorted(unknown))}")
    if a.trace:
        for name in names:
            print(f"{name}: {SCENARIOS[name].about}")
            simulate(SCENARIOS[name], a.interval, overrides, trace=True)
        return
    now = run_at(REPO, names, a.interval, overrides)
    before = None
    if a.against:
        with tempfile.TemporaryDirectory() as tmp:
            data = subprocess.run(["git", "-C", REPO, "archive", a.against, "custom_components"],
                                  capture_output=True, check=True).stdout
            tarfile.open(fileobj=io.BytesIO(data)).extractall(tmp, filter="data")
            before = run_at(Path(tmp), names, a.interval, overrides)
    print(f"interval {a.interval} s" + (f", {a.against} -> working tree" if before else ""))
    for name in names:
        print(f"\n{name}: {SCENARIOS[name].about}")
        for key, value in now[name].items():
            if before is None:
                print(f"  {key:18} {value:8}")
            else:
                old = before[name][key]
                same = old == value or (math.isnan(old) and math.isnan(value))
                print(f"  {key:18} {old:8} -> {value:8}{'' if same else '  *'}")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        sys.path.insert(0, sys.argv[2])
        logging.disable(logging.CRITICAL)
        _names, _interval, _overrides = json.loads(sys.argv[3])
        print(json.dumps({n: simulate(SCENARIOS[n], _interval, _overrides) for n in _names}))
    else:
        main()
