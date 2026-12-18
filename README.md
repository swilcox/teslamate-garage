# teslamate-garage

[![CI](https://github.com/swilcox/teslamate-garage/actions/workflows/ci.yml/badge.svg)](https://github.com/swilcox/teslamate-garage/actions/workflows/ci.yml)
[![Docker](https://github.com/swilcox/teslamate-garage/actions/workflows/docker.yml/badge.svg)](https://github.com/swilcox/teslamate-garage/actions/workflows/docker.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Automatically opens and closes a Meross smart garage door based on Tesla vehicle proximity, using [TeslaMate](https://github.com/teslamate-org/teslamate) MQTT data.

## How it works

- **Open**: Subscribes to TeslaMate MQTT lat/lon updates. When a vehicle in Drive enters within 200m of home, the garage door opens via the Meross cloud API.
- **Close**: When a vehicle's TeslaMate geofence changes away from "Home", the door closes (with a safety check that no other vehicle is in Drive/Reverse at home).
- **Cooldowns**: After opening, a 2-minute cooldown prevents re-triggering. After closing, a 5-minute cooldown prevents the door from reopening if the car lingers nearby.
- **Optional shift-state triggers** (off by default): open when backing out of the garage, close after pulling in and shifting to Park, and close sooner on departure based on distance instead of the lagging geofence exit. See [Optional shift-state triggers](#optional-shift-state-triggers).
- **Connection watchdog**: A periodic heartbeat verifies the MQTT connection is alive. If it drops, the service forces a reconnect; if it stays down past `MQTT_WATCHDOG_TIMEOUT`, the process exits so the container restart policy brings it back fresh. This recovers from wedged connections (broker restarts, NAT idle-timeouts, zombie sockets) that previously required a manual container restart.

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) for dependency management
- A [TeslaMate](https://github.com/teslamate-org/teslamate) instance publishing to an MQTT broker
- A [Meross](https://www.meross.com/) MSG100 smart garage door opener
- A Meross cloud account (email/password)

## Setup

```bash
# Clone and install
cd teslamate-garage
uv sync

# Configure
cp .env.example .env
# Edit .env with your Meross credentials and MQTT broker details
```

## Configuration

Copy `.env.example` to `.env`, then set the required values and optionally override the defaults:

```
MEROSS_EMAIL=your_email@example.com
MEROSS_PASSWORD=your_password
MQTT_HOST=your_mqtt_broker_host
MQTT_PORT=1883
```

Supported `.env` settings:

| Variable | Default | Description |
|---|---|---|
| `MEROSS_EMAIL` | — | Required. Meross cloud account email. |
| `MEROSS_PASSWORD` | — | Required. Meross cloud account password. |
| `MQTT_HOST` | `localhost` | MQTT broker hostname used for TeslaMate topics. |
| `MQTT_PORT` | `1883` | MQTT broker port. |
| `LOG_LEVEL` | `INFO` | Application log level such as `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |
| `CAR_IDS` | `1,2` | Comma-separated TeslaMate car IDs to monitor. |
| `HOME_GEOFENCE` | `Home` | TeslaMate geofence name that represents home. |
| `HOME_LAT` | `37.3944` | Home latitude used for proximity-based open detection. |
| `HOME_LON` | `-122.1501` | Home longitude used for proximity-based open detection. |
| `OPEN_DISTANCE_M` | `200` | Distance in meters from home that triggers an open while driving. |
| `OPEN_COOLDOWN` | `120` | Minimum seconds between open actions. |
| `CLOSE_COOLDOWN` | `300` | Minimum seconds after a close before opening is allowed again. |
| `HEARTBEAT_INTERVAL` | `300` | Seconds between heartbeat status logs and MQTT staleness checks. |
| `MQTT_WATCHDOG_TIMEOUT` | `600` | Seconds the MQTT connection may stay down before the process exits for a container restart. The check runs each heartbeat, so the effective timing is rounded up to the next `HEARTBEAT_INTERVAL` tick. Set to `0` to disable the self-restart and keep only reconnect attempts. |
| `OPEN_ON_REVERSE_AT_HOME` | `false` | Open the door when a car at the Home geofence shifts from P to R. Ignores open/close cooldowns. |
| `CLOSE_ON_PARK_AFTER_ARRIVAL` | `false` | Close the door when a car that drove into `OPEN_DISTANCE_M` shifts from D/R to P. |
| `CLOSE_ON_PARK_DELAY_S` | `30` | Seconds to wait after parking before that close. Shifting out of P during the wait cancels it. |
| `DEPARTURE_CLOSE_DISTANCE_M` | `0` | When > 0, close the door once a car that left Park at Home is farther than this many meters from home, instead of waiting for the geofence exit. `0` disables. |
| `DOOR_TRAVEL_S` | `20` | Seconds the door may still be moving after a command. A new command waits this long after the previous one before checking the door's state, since a closing door still reads "open". |
| `GARAGE_CAR_IDS` | all `CAR_IDS` | Comma-separated car IDs the three optional triggers above apply to, e.g. only the car that parks in the garage. |

## Optional shift-state triggers

These are all **off by default** because they're aggressive and depend on your setup. For example, they don't suit a household where one car parks outside, since that car backing out of the driveway would open the door. Use `GARAGE_CAR_IDS` to limit them to the car(s) that actually park in the garage.

```env
OPEN_ON_REVERSE_AT_HOME=true
CLOSE_ON_PARK_AFTER_ARRIVAL=true
DEPARTURE_CLOSE_DISTANCE_M=15
GARAGE_CAR_IDS=2
```

- **Leaving**: P → R at Home opens the door right away (no delay, and it ignores cooldowns). Between TeslaMate reporting the shift, the Meross cloud, and the door's own travel time, expect roughly 15–20 seconds before the door is fully up, so **wait for the door before backing out**. This saves you a button press; it doesn't make the door faster. Once the car is beyond `DEPARTURE_CLOSE_DISTANCE_M` (still in D/R), the door closes. The departing car is excluded from the "no car moving at home" safety check because TeslaMate still reports it in the Home geofence, but every other car is still checked. The normal geofence-exit close still applies as a fallback.
- **Arriving**: entering `OPEN_DISTANCE_M` in Drive opens the door as usual. The next D/R → P shift schedules a close after `CLOSE_ON_PARK_DELAY_S`. If you shift out of Park during the wait (to re-adjust), the close is cancelled and a fresh one is scheduled when you park again. The "no car moving at home" safety check runs when the close fires. This close doesn't start `CLOSE_COOLDOWN`, so your other car arriving soon after still gets the door opened. Parking without a fresh arrival (e.g. repositioning in the driveway) does not close the door.

**Door in motion:** the opener only reports open or closed, and a closing door reads "open". Every command (including the default open/close triggers) waits until `DOOR_TRAVEL_S` has passed since the previous command before checking the door's state. For example, shifting into R while the door is still closing waits for it to finish closing, then opens it, instead of skipping because it read "open".

Pick `DEPARTURE_CLOSE_DISTANCE_M` with GPS jitter in mind: if it's too small, a parked car's position can drift past it.

## Usage

```bash
# Run the service
uv run python garage_door.py
```

## Docker Compose

```bash
# Local development: build from the checked-out source
docker compose up --build -d

# Deployment: pull the published GHCR image
docker compose -f docker-compose.deploy.yml up -d
```

## Utility scripts

```bash
# Test Meross connectivity and control
uv run python diag_meross.py discover   # List devices
uv run python diag_meross.py status     # Door open/closed
uv run python diag_meross.py open       # Open the door
uv run python diag_meross.py close      # Close the door

# Monitor TeslaMate MQTT data
uv run python diag_mqtt.py
```

## Running tests

```bash
uv run ruff check .
uv run pytest --cov=garage_door --cov-report=term-missing
```
