<!-- IF YOU EDIT THIS FILE, also update README.de.md -->
<p align="center"><a href="README.de.md">Deutsch</a> · English</p>

# PV Excess Control

**A comprehensive Home Assistant integration for intelligent solar excess power optimization and cheap grid tariff management.**

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![HA Version](https://img.shields.io/badge/HA-2025.8%2B-blue)](https://www.home-assistant.io)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Sponsor](https://img.shields.io/badge/Sponsor-%E2%9D%A4-ea4aaa)](https://github.com/sponsors/InventoCasa)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-%E2%98%95-FFDD00)](https://buymeacoffee.com/henrikic)


## Fork changes

> **This is a fork of [InventoCasa/PV-Excess-Control](https://github.com/InventoCasa/PV-Excess-Control).** The changes below sit on top of upstream release `b8cfc33` and are not part of the upstream integration. Everything after this section is the upstream documentation.

What this fork adds:

- **Battery Assist (solar-led):** a per-appliance mode where the home battery covers a capped share of a dynamic-current appliance's draw (for example an EV charger) while the sun covers the rest, down to a battery SoC floor. See [ADR 0001](docs/adr/0001-battery-assist-solar-led.md).
- **Safety brake:** when grid import would exceed a cap, car current is limited to what fits under it and stays there, also with a manual override or a cheap-window target. An appliance that does not fit, counted with the one it requires, waits. If the limit is still exceeded, running appliances stop, lowest priority first, also with an unmet minimum runtime or a deadline; only "On Only" and a manual override keep one on. Without an import sensor the import is worked out from the other readings as far as they show it, including a battery that charges from the grid; a value above the cap then has to last a minute before something stops. While a reading is missing, nothing starts that might not fit. When PV output drops sharply, current goes to the minimum at once.
- **Dynamic-current throttle:** a minimum interval and a minimum amp change limit how often the charging current is rewritten, to protect rate-limited cloud chargers. See [Dynamic Current](docs/features/dynamic-current.md).
- **Restart interval:** a separate cooldown for turning an appliance back on, so the shed cooldown and the restart wait can be tuned independently.
- **Battery SoC hysteresis:** after the minimum-SoC protection trips, the battery must recover by a set margin before appliances are re-allowed.
- **Start threshold per appliance:** an optional minimum battery SoC an appliance needs before it may start.
- **Daily counters survive restarts:** runtime, energy and activations per appliance are stored and restored the same day. See [ADR 0003](docs/adr/0003-persist-daily-counters.md).
- **Stricter start gates:** nothing starts while the excess reading, or a battery SoC that a limit depends on, is unavailable. Running appliances go on with the power that was available at the last readings, and are lowered or stopped if that was not enough, but never raised on that. After an hour without a reading they are stopped; a restart of Home Assistant starts that hour again. Active battery protection stays on during a dropout, and preemption only starts an appliance after something was really shed.
- **Cheap grid power keeps running:** an appliance allowed to use grid power runs through the whole cheap window instead of switching on and off, within its `max_grid_power`. Its import does not stop other appliances.
- **Starts need the power now:** an appliance starts, or takes over from a lower-priority one, only if the power is there at this moment too, not only on average.
- **Faster stop on sustained import:** a stop for lack of excess skips the switch interval when most readings of the last five minutes show import and the newest one still does, or the battery is more than 2 points below its start threshold.
- **Checks what devices really do:** a charger current or battery discharge limit that the device lost or changed by itself is set again. An unavailable switch no longer counts as a start.
- **Averaging windows in real time:** windows follow the configured controller interval instead of assuming 30 s.
- **Start threshold as a number entity:** `Min Battery SoC to Start` can be changed by an automation without a reload.
- **Trip planner (optional, off by default):** plans a night charge target from calendar trips and the solar forecast. See [Trip planner](docs/features/trip-planner.md).
- **EV guards:** a not-charging guard, a car-at-home gate and an option to follow the car's own target SoC from an entity.
- **Dependencies:** a missing state reading no longer counts as "dependency off". An appliance waits while the one it requires may not run, for example outside its time window or after its maximum daily runtime, instead of starting it for one cycle. When the required one stops, the appliance stops with it, also before its switch interval is over.

## About

PV Excess Control is built and maintained by Henrik Wasserfuhr, founder of [**InventoCasa**](https://inventocasa.de). We are specialized smart home integrators, designing and deploying complete Home Assistant environments for new builds, renovations, and retrofits.

This integration is open source because I believe in giving back to the community that makes Home Assistant great. It’s also a core component I use in my professional builds. If you want a complete smart home designed, configured, and commissioned from start to finish, InventoCasa takes on a limited number of custom projects each year.

→ [inventocasa.de](https://inventocasa.de) - Bring your smart home vision to life

## Features

### Core Optimization & Planning
- **Smart Planning** - 24-hour forward-looking optimizer with weather-aware pre-planning and configurable plan influence.
- **Priority-Based Appliance Control** - Manage multiple appliances with configurable priorities (1-1000).
- **Opportunity Cost** - Factors in feed-in tariff revenue when making decisions.
- **Appliance Dependencies** - Chain appliances so one only runs when another is active.
- **Per-Appliance Averaging Window** - Custom smoothing period per appliance for excess power calculations.
- **Min/Max Runtime & Time Windows** - Ensure appliances run for required durations and restrict them to specific hours.

### EV & Battery Management
- **EV SoC-Aware Charging** - Considers EV battery level, connection status, and user-defined targets.
- **Schedule Deadlines** - Set constraints like "EV must be charged by 7am".
- **Dynamic Current Control** - Variable amperage for EV chargers and wallboxes (6-32 A).
- **Battery-Aware Optimization** - Three strategies: Battery First, Appliance First, Balanced.
- **Minimum Battery SoC Protection** - Shed appliances when battery level drops below a configured threshold.
- **Battery Discharge Protection** - Limit discharge rate when big consumers are running.

### Tariffs & Grid
- **Tariff Integration** - Support for Tibber, Awattar, Nordpool, Octopus Energy, and generic price sensors.
- **Export Limit Management** - Absorb would-be-curtailed power when feed-in caps apply.
- **Grid Supplementation** - Allow a small amount of grid power to top up appliances.

### UI, Analytics & Integrations
- **Solar Forecast Integration** - Solcast, Forecast.Solar, and generic forecast sensors.
- **Extensive Dashboard Examples** — Build your own dashboard with Mushroom, ApexCharts and other community cards. [Full YAML examples included](docs/dashboard-examples.md).
- **Self-Consumption Analytics** - Track savings, self-consumption ratio, energy statistics.
- **Manual Override** - Force appliances on/off from the dashboard.
- **Configurable Notifications** - Per-event toggles for appliance changes, daily summaries, warnings.

## Requirements

- Home Assistant 2025.8 or newer
- A solar inverter with power sensors exposed to Home Assistant
- [HACS](https://hacs.xyz/) for the recommended installation method

## Installation

### HACS (Recommended)

1. Open HACS in your Home Assistant sidebar
2. Click the three-dot menu and select **Custom repositories**
3. Add `https://github.com/InventoCasa/PV-Excess-Control` as an **Integration**
4. Search for "PV Excess Control" and click **Download**
5. Restart Home Assistant
6. Go to **Settings → Devices & Services → Add Integration** and search for **PV Excess Control**

### Manual

1. Download or clone this repository
2. Copy the `custom_components/pv_excess_control` folder into your `config/custom_components/` directory
3. Restart Home Assistant
4. Go to **Settings → Devices & Services → Add Integration** and search for **PV Excess Control**

## Quick Start

1. **Add the integration** - Settings → Devices & Services → Add Integration → PV Excess Control
2. **Configure your inverter** - Select Standard or Hybrid, then map your power sensors
3. **Configure energy pricing** - Select your tariff provider or leave it as None
4. **Add appliances** - Use the integration's sub-device UI to add each appliance
5. **Set up your dashboard** — See the [Dashboard Examples](docs/dashboard-examples.md) for ready-to-use YAML configurations using popular community cards.

See the [full documentation](docs/) for detailed setup guides.

## Documentation

- [Installation Guide](docs/installation.md)
- [Configuration](docs/configuration/)
  - [Initial Setup](docs/configuration/initial-setup.md)
  - [Sensor Mapping](docs/configuration/sensor-mapping.md)
  - [Adding Appliances](docs/configuration/adding-appliances.md)
  - [Energy Pricing](docs/configuration/energy-pricing.md)
  - [Solar Forecast](docs/configuration/solar-forecast.md)
  - [Multi-Inverter Setup](docs/configuration/multi-inverter.md)
- [Features](docs/features/)
  - [Battery Management](docs/features/battery-management.md)
  - [Dynamic Current Control](docs/features/dynamic-current.md)
  - [EV Charging](docs/features/ev-charging.md)
  - [Tariff Optimization](docs/features/tariff-optimization.md)
  - [Export Limiting](docs/features/export-limiting.md)
  - [Weather Pre-Planning](docs/features/weather-preplanning.md)
  - [Notifications](docs/features/notifications.md)
  - [Analytics](docs/features/analytics.md)
- [Dashboard](docs/dashboard/)
  - [Dashboard Examples](docs/dashboard-examples.md)
  - [Entity Reference](docs/dashboard/custom-dashboards.md)
- [Advanced](docs/advanced/)
  - [How It Works](docs/advanced/how-it-works.md)
  - [Priority Guide](docs/advanced/priority-guide.md)
  - [Troubleshooting](docs/advanced/troubleshooting.md)
  - [Automation Examples](docs/advanced/automation-examples.md)
- [Migration from Blueprint](docs/migration.md)

## Architecture

The integration uses a hybrid real-time + planning approach:

- **Real-time Controller** (every 30 s) - Reads live sensor data, applies optimizer decisions
- **Forward-Looking Planner** (every 15 min) - Creates optimal 24-hour schedules using forecast and tariff data
- **Pure-Logic Optimizer** - Zero HA dependencies, fully unit-testable decision engine

## Support this project

PV Excess Control is designed to reduce your energy bills and maximize your solar investment. If this integration brings measurable value to your home and you'd like to support its ongoing development, consider [sponsoring me on GitHub](https://github.com/sponsors/InventoCasa) or [buying me a coffee ☕](https://buymeacoffee.com/henrikic). Every contribution helps keep the code open and actively maintained.

## Contributing

Contributions are welcome! Please open an issue first to discuss proposed changes. Pull requests should include tests for new logic and must pass the existing test suite.

```bash
pip install -r requirements_test.txt
python3 -m pytest tests/ --ignore=tests/playwright --ignore=tests/ha_integration_test.py
```


## License

This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** - see the [LICENSE](LICENSE) file for details.

**What this means:**
- **Personal use** - fully free, no restrictions
- **Commercial use** - if you integrate this into a product or service, you must open-source your entire work under AGPL-3.0
- **Commercial licensing** - for proprietary/commercial use without the AGPL obligations, [contact InventoCasa](https://inventocasa.de/kontakt/) for a commercial license
