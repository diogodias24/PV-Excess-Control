---
name: simulate-decisions
description: Simulate the real optimizer of this integration over hours of sun, clouds, load spikes and sensor dropouts, and compare switching, short runs, grid and battery use between two git versions or two settings. Use after changing optimizer, coordinator or averaging logic, when an appliance starts late, flaps or runs on the battery, when judging a threshold or interval, and before and after an upstream merge. Unit tests check one cycle; this shows what happens over hundreds.
---

# Simulate decisions

```bash
S=.claude/skills/simulate-decisions/simulate.py
.venv/bin/python $S --against HEAD                        # uncommitted changes against the last commit
.venv/bin/python $S --against origin/fork-changes         # the whole branch
.venv/bin/python $S kettle broken_clouds --interval 30    # some scenarios, another controller interval
.venv/bin/python $S kettle --set pump.switch_interval=1800
.venv/bin/python $S kettle --trace                        # every switch, with its reason
```

Changed values are marked `*`. `--set` takes `car`, `pump` or `heater` and any `ApplianceConfig` field. The house is made up.

| Value | Worse when |
|---|---|
| `switches`, `shortest_run_min` | more switches, shorter runs: wear and flapping |
| `unused_min` | more minutes with enough sun for something and nothing running |
| `grid_kwh`, `battery_kwh` | more import, more battery drain |
| `blind_raises` | above 0: current raised without an excess reading |
| `appliance_kwh`, `export_kwh` | less solar used, more given away |

## How to use it
1. Run all scenarios against the version before the change, at `--interval 60` and `30`.
2. For every `*`, say why the change causes it. If you cannot, use `--trace` and find out.
3. One number is never the verdict: fewer switches may only mean that nothing ran.
4. If no scenario covers the change, add one to `SCENARIOS` with made-up numbers, and first see it show the problem on the old code.
5. A real finding becomes a unit test in `tests/`. The simulator does not replace it.

## Limits
- Optimizer only. Not modelled: planner, feed-in prices, safety brake, the current-change throttle, slow or failing devices.
- `unused_min` ignores battery and time gates, so read it as a comparison only.
- A setting the older version does not know is dropped there, so its result may not be comparable.
- The user's own appliances and live settings are not here. Use their personal `pvexcess` skill if it is available. Never copy those values into the repository.

After changing the simulator: `.venv/bin/python -m pytest .claude`
