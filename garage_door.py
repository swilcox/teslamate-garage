"""
Garage door automation service.

Subscribes to TeslaMate MQTT for vehicle state and automatically
opens/closes the garage door via Meross when a car approaches home.

Uses distance-based triggering (lat/lon) for opening so we don't have to
wait for TeslaMate's geofence detection, which can lag behind by 20-30s.
Still uses geofence for close (leaving Home).

Usage:
    1. Ensure .env has MEROSS_EMAIL, MEROSS_PASSWORD, MQTT_HOST, MQTT_PORT
    2. uv run python garage_door.py
"""

import asyncio
import importlib.metadata
import logging
import math
import os
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

import paho.mqtt.client as mqtt
import structlog
from meross_iot.http_api import MerossHttpClient
from meross_iot.manager import MerossManager

# Configure structlog
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.processors.TimeStamper(fmt="%H:%M:%S", utc=False),
        structlog.dev.ConsoleRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, LOG_LEVEL, logging.INFO)),
    context_class=dict,
    logger_factory=structlog.PrintLoggerFactory(),
    cache_logger_on_first_use=True,
)

# Quiet down noisy libraries
logging.getLogger("meross_iot").setLevel(logging.WARNING)
logging.getLogger("paho").setLevel(logging.WARNING)

log = structlog.get_logger()
PROJECT_NAME = "teslamate-garage"
PROJECT_ROOT = Path(__file__).resolve().parent


def get_version() -> str:
    """Return the project version from installed metadata or pyproject.toml."""
    env_version = os.environ.get("APP_VERSION")
    if env_version:
        return env_version

    try:
        return importlib.metadata.version(PROJECT_NAME)
    except importlib.metadata.PackageNotFoundError:
        pyproject_path = PROJECT_ROOT / "pyproject.toml"
        if pyproject_path.exists():
            with pyproject_path.open("rb") as f:
                project = tomllib.load(f).get("project", {})
            version = project.get("version")
            if version:
                return version
    return "0.0.0+unknown"


APP_VERSION = get_version()


def load_env():
    """Load .env file if present; otherwise rely on environment variables."""
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    os.environ.setdefault(key.strip(), value.strip())


load_env()

CAR_IDS = [int(x) for x in os.environ.get("CAR_IDS", "1,2").split(",")]
HOME_GEOFENCE = os.environ.get("HOME_GEOFENCE", "Home")
HOME_LAT = float(os.environ.get("HOME_LAT", "37.3944"))  # Default: Tesla HQ
HOME_LON = float(os.environ.get("HOME_LON", "-122.1501"))
OPEN_DISTANCE_M = float(os.environ.get("OPEN_DISTANCE_M", "200"))
OPEN_COOLDOWN = int(os.environ.get("OPEN_COOLDOWN", "120"))
CLOSE_COOLDOWN = int(os.environ.get("CLOSE_COOLDOWN", "300"))
# If the MQTT connection stays down longer than this (seconds), exit so the
# container's restart policy gives us a fresh process. Set to 0 to disable.
MQTT_WATCHDOG_TIMEOUT = int(os.environ.get("MQTT_WATCHDOG_TIMEOUT", "600"))


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


# --- Optional shift-state triggers (all off by default) ---
# Open the door when a car at Home shifts from P into R (backing out).
OPEN_ON_REVERSE_AT_HOME = env_bool("OPEN_ON_REVERSE_AT_HOME")
# Close the door when a car that just arrived shifts from D/R into P.
CLOSE_ON_PARK_AFTER_ARRIVAL = env_bool("CLOSE_ON_PARK_AFTER_ARRIVAL")
# Close the door once a departing car is this far from home (meters), instead
# of waiting for TeslaMate's lagging geofence exit. 0 disables.
DEPARTURE_CLOSE_DISTANCE_M = float(os.environ.get("DEPARTURE_CLOSE_DISTANCE_M", "0"))
# Seconds to wait after a car parks before closing, so you can re-adjust or
# get out. Shifting out of Park during the wait cancels it.
CLOSE_ON_PARK_DELAY_S = float(os.environ.get("CLOSE_ON_PARK_DELAY_S", "30"))
# Seconds the door may still be moving after a command. The opener only
# reports open/closed (a closing door reads "open"), so a new command waits
# this long after the previous one before reading the door's state.
DOOR_TRAVEL_S = float(os.environ.get("DOOR_TRAVEL_S", "20"))
# Cars the optional triggers above apply to (e.g. only the car that parks in
# the garage). Empty means all CAR_IDS.
GARAGE_CAR_IDS = [
    int(x) for x in os.environ.get("GARAGE_CAR_IDS", "").split(",") if x.strip()
] or list(CAR_IDS)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distance in meters between two lat/lon points."""
    R = 6_371_000  # Earth radius in meters
    rlat1, rlat2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


@dataclass
class CarState:
    car_id: int
    latitude: str = ""
    longitude: str = ""
    speed: str = ""
    geofence: str = ""
    state: str = ""
    shift_state: str = ""
    heading: str = ""
    prev_geofence: str = ""
    was_near_home: bool = False
    # Set when the car drove into the open radius; cleared when it parks or
    # leaves. Used by CLOSE_ON_PARK_AFTER_ARRIVAL.
    arrived_home: bool = False
    # Set when the car shifts out of P at Home; cleared once a departure
    # close fires or it leaves the geofence. Used by DEPARTURE_CLOSE_DISTANCE_M.
    departing: bool = False

    @property
    def is_home(self) -> bool:
        return self.geofence == HOME_GEOFENCE

    @property
    def is_driving(self) -> bool:
        return self.shift_state in ("D", "R")

    @property
    def is_parked(self) -> bool:
        return self.shift_state == "P"

    @property
    def just_left_home(self) -> bool:
        return not self.is_home and self.prev_geofence == HOME_GEOFENCE

    def distance_from_home(self) -> float | None:
        """Returns distance from home in meters, or None if no position."""
        try:
            lat = float(self.latitude)
            lon = float(self.longitude)
        except (ValueError, TypeError):
            return None
        return haversine_m(lat, lon, HOME_LAT, HOME_LON)


class GarageDoorService:
    def __init__(self):
        self.cars: dict[int, CarState] = {cid: CarState(car_id=cid) for cid in CAR_IDS}
        self.meross_manager: MerossManager | None = None
        self.meross_http: MerossHttpClient | None = None
        self.garage_device = None
        self.loop: asyncio.AbstractEventLoop | None = None

        # Cooldowns: prevent re-triggering after open or close
        self.last_open_time: float = 0
        self.last_close_time: float = 0
        self.open_cooldown = OPEN_COOLDOWN
        self.close_cooldown = CLOSE_COOLDOWN

        # Door motion guard: serialize commands and wait out door travel
        self.door_lock = asyncio.Lock()
        self.last_command_time: float = 0
        # Pending delayed park closes, per car (concurrent.futures.Future)
        self.pending_park_close: dict = {}

        # Track if initial retained messages have been processed
        self.initialized = False
        self.init_timer: asyncio.TimerHandle | None = None

        # Heartbeat interval in seconds
        self.heartbeat_interval = int(os.environ.get("HEARTBEAT_INTERVAL", "300"))
        self.heartbeat_handle: asyncio.TimerHandle | None = None

        # Track last MQTT message time per car for staleness detection
        self.last_mqtt_time: dict[int, float] = {cid: 0.0 for cid in CAR_IDS}

        # MQTT client + connection watchdog state. mqtt_down_since is the
        # timestamp the connection went (or was found) down; None means up.
        self.mqtt_client: mqtt.Client | None = None
        self.mqtt_down_since: float | None = None

    async def connect_meross(self):
        email = os.environ.get("MEROSS_EMAIL")
        password = os.environ.get("MEROSS_PASSWORD")
        if not email or not password:
            log.error("meross_config_missing")
            sys.exit(1)

        log.info("meross_connecting")
        self.meross_http = await MerossHttpClient.async_from_user_password(
            api_base_url="https://iot.meross.com",
            email=email,
            password=password,
        )
        self.meross_manager = MerossManager(http_client=self.meross_http)
        await self.meross_manager.async_init()
        await self.meross_manager.async_device_discovery()

        openers = self.meross_manager.find_devices(device_type="msg100")
        if not openers:
            log.error("meross_no_opener")
            sys.exit(1)

        self.garage_device = openers[0]
        await self.garage_device.async_update()
        is_open = self.garage_device.get_is_open()
        log.info("meross_connected",
                 device=self.garage_device.name,
                 status="open" if is_open else "closed")

    async def wait_for_door_travel(self, trigger: str):
        """Wait until the door can't still be moving from our last command."""
        remaining = DOOR_TRAVEL_S - (time.time() - self.last_command_time)
        if remaining > 0:
            log.info("door_motion_wait", trigger=trigger, wait_s=round(remaining, 1))
            await asyncio.sleep(remaining)

    async def open_door(self, reason: str, ignore_cooldowns: bool = False):
        """Open the door if it's closed.

        ignore_cooldowns: for explicit departure intent (shifting into R at
        home), which should work even shortly after the door was closed.
        """
        now = time.time()
        open_elapsed = now - self.last_open_time
        close_elapsed = now - self.last_close_time
        if not ignore_cooldowns and open_elapsed < self.open_cooldown:
            log.info("open_skipped", reason="open_cooldown_active", trigger=reason,
                     cooldown_remaining_s=round(self.open_cooldown - open_elapsed))
            return
        if not ignore_cooldowns and close_elapsed < self.close_cooldown:
            log.info("open_skipped", reason="close_cooldown_active", trigger=reason,
                     cooldown_remaining_s=round(self.close_cooldown - close_elapsed))
            return

        async with self.door_lock:
            await self.wait_for_door_travel(reason)
            log.info("open_checking_device_state", trigger=reason)
            await self.garage_device.async_update()
            if self.garage_device.get_is_open():
                log.info("open_skipped", reason="already_open", trigger=reason)
                return

            log.info("door_opening", reason=reason)
            await self.garage_device.async_open(channel=0)
            self.last_open_time = self.last_command_time = time.time()
            log.info("door_opened", reason=reason)

    async def close_door(self, reason: str, departed_car_id: int | None = None,
                         start_cooldown: bool = True):
        """Close the door if it's open and no car is moving at home.

        departed_car_id: a car already confirmed to be beyond the departure
        distance. It is excluded from the safety check because TeslaMate's
        geofence still reports it at Home; every other car is still checked.

        start_cooldown: whether this close blocks opens for CLOSE_COOLDOWN.
        That cooldown is for a departing car lingering nearby; a close after
        parking skips it so the other car can still arrive.
        """
        async with self.door_lock:
            await self.wait_for_door_travel(reason)
            await self.garage_device.async_update()
            if not self.garage_device.get_is_open():
                log.info("close_skipped", reason="already_closed", trigger=reason)
                return

            # Safety check: don't close if ANY car is in drive/reverse at home
            for car in self.cars.values():
                if car.car_id == departed_car_id:
                    continue
                if car.is_home and car.is_driving:
                    log.warning("close_refused",
                                car=car.car_id,
                                shift_state=car.shift_state,
                                geofence=HOME_GEOFENCE)
                    return

            log.info("door_closing", reason=reason)
            await self.garage_device.async_close(channel=0)
            self.last_command_time = time.time()
            if start_cooldown:
                self.last_close_time = self.last_command_time
            log.info("door_closed", reason=reason)

    async def delayed_park_close(self, car_id: int):
        """Close after CLOSE_ON_PARK_DELAY_S if the car is still parked."""
        await asyncio.sleep(CLOSE_ON_PARK_DELAY_S)
        car = self.cars[car_id]
        self.pending_park_close.pop(car_id, None)
        if not car.is_parked:
            log.info("park_close_skipped", car=car_id, reason="no_longer_parked",
                     shift_state=car.shift_state or "(empty)")
            return
        car.arrived_home = False
        await self.close_door(f"Car {car_id} parked after arriving home",
                              start_cooldown=False)

    def handle_update(self, car_id: int, metric: str, value: str):
        car = self.cars[car_id]
        now = time.time()
        self.last_mqtt_time[car_id] = now

        old_value = getattr(car, metric, None)
        prev_shift = car.shift_state

        if metric == "geofence":
            car.prev_geofence = car.geofence

        setattr(car, metric, value)

        # Log all state changes at INFO, position updates at DEBUG
        if metric in ("latitude", "longitude", "heading", "speed"):
            log.debug("mqtt_update", car=car_id, metric=metric, value=value)
        else:
            if old_value != value:
                log.info("mqtt_state_change", car=car_id, metric=metric,
                         old=old_value or "(empty)", new=value or "(empty)")
            else:
                log.debug("mqtt_update", car=car_id, metric=metric, value=value)

        # Don't act on the initial batch of retained messages
        if not self.initialized:
            log.debug("skipping_pre_init", car=car_id, metric=metric)
            return

        # --- OPEN LOGIC ---
        # Trigger: position update shows car approaching home
        if metric in ("latitude", "longitude"):
            dist = car.distance_from_home()
            if dist is None:
                log.warning("position_incomplete", car=car_id,
                            lat=car.latitude, lon=car.longitude)
                return

            near_home = dist <= OPEN_DISTANCE_M
            log.debug("position_check", car=car_id,
                       distance_m=round(dist),
                       near_home=near_home,
                       was_near_home=car.was_near_home,
                       shift_state=car.shift_state or "(empty)",
                       is_driving=car.is_driving)

            if near_home and not car.was_near_home:
                if car.is_driving:
                    log.info("car_approaching",
                             car=car_id,
                             distance_m=round(dist),
                             shift_state=car.shift_state)
                    car.arrived_home = True
                    car.departing = False
                    asyncio.run_coroutine_threadsafe(
                        self.open_door(f"Car {car_id} within {dist:.0f}m of home"),
                        self.loop,
                    )
                else:
                    log.info("car_near_home_but_not_driving",
                             car=car_id,
                             distance_m=round(dist),
                             shift_state=car.shift_state or "(empty)",
                             state=car.state or "(empty)")
            elif near_home and car.was_near_home:
                log.debug("car_still_near_home", car=car_id,
                          distance_m=round(dist))

            if not near_home:
                car.arrived_home = False
            car.was_near_home = near_home

            # Optional: close early once a departing car is far enough away
            if (DEPARTURE_CLOSE_DISTANCE_M > 0 and car.departing
                    and car_id in GARAGE_CAR_IDS
                    and car.is_driving and dist > DEPARTURE_CLOSE_DISTANCE_M):
                car.departing = False
                log.info("car_departed_distance", car=car_id,
                         distance_m=round(dist),
                         threshold_m=DEPARTURE_CLOSE_DISTANCE_M)
                asyncio.run_coroutine_threadsafe(
                    self.close_door(
                        f"Car {car_id} departed beyond {DEPARTURE_CLOSE_DISTANCE_M:.0f}m",
                        departed_car_id=car_id,
                    ),
                    self.loop,
                )

        # --- OPTIONAL SHIFT-STATE LOGIC ---
        if metric == "shift_state" and value != prev_shift:
            self.handle_shift_change(car, prev_shift)

        # --- CLOSE LOGIC ---
        # Trigger: geofence just changed away from Home (car leaving)
        if metric == "geofence":
            if car.just_left_home:
                car.departing = False
                car.arrived_home = False
                log.info("car_leaving_home", car=car_id, new_geofence=car.geofence)
                asyncio.run_coroutine_threadsafe(
                    self.close_door(f"Car {car_id} left {HOME_GEOFENCE}"),
                    self.loop,
                )
            elif car.geofence == HOME_GEOFENCE and car.prev_geofence != HOME_GEOFENCE:
                log.info("car_arrived_home_geofence", car=car_id,
                         prev_geofence=car.prev_geofence or "(empty)")
            else:
                log.debug("geofence_update_no_action", car=car_id,
                          geofence=car.geofence, prev_geofence=car.prev_geofence)

    def handle_shift_change(self, car: CarState, prev_shift: str):
        """Opt-in triggers based on shift-state transitions at home."""
        car_id = car.car_id
        if car_id not in GARAGE_CAR_IDS:
            return
        new_shift = car.shift_state

        # Shifting out of Park while a park-close is pending means the driver
        # is re-adjusting: cancel it, and keep arrived_home so the next P
        # schedules a fresh close.
        pending = self.pending_park_close.pop(car_id, None)
        readjusting = False
        if pending is not None and not pending.done() and not car.is_parked:
            pending.cancel()
            readjusting = True
            log.info("park_close_cancelled", car=car_id, shift_state=new_shift)

        # Leaving: P -> D/R at home arms the departure-distance close
        if prev_shift == "P" and car.is_driving and car.is_home:
            car.departing = True
            if not readjusting:
                car.arrived_home = False

            if OPEN_ON_REVERSE_AT_HOME and new_shift == "R":
                log.info("car_reversing_at_home", car=car_id)
                asyncio.run_coroutine_threadsafe(
                    self.open_door(f"Car {car_id} shifted P -> R at {HOME_GEOFENCE}",
                                   ignore_cooldowns=True),
                    self.loop,
                )

        # Arriving: D/R -> P after driving into the open radius
        elif prev_shift in ("D", "R") and car.is_parked and car.arrived_home:
            car.departing = False
            if CLOSE_ON_PARK_AFTER_ARRIVAL:
                log.info("car_parked_after_arrival", car=car_id,
                         close_in_s=CLOSE_ON_PARK_DELAY_S)
                self.pending_park_close[car_id] = asyncio.run_coroutine_threadsafe(
                    self.delayed_park_close(car_id), self.loop)
            else:
                car.arrived_home = False

    def log_car_states(self, event: str = "car_state"):
        """Log the current state of all tracked cars."""
        for cid, car in self.cars.items():
            dist = car.distance_from_home()
            last_msg_ago = time.time() - self.last_mqtt_time[cid]
            log.info(event,
                     car=cid,
                     geofence=car.geofence or "(empty)",
                     state=car.state or "(empty)",
                     shift_state=car.shift_state or "(empty)",
                     distance_m=round(dist) if dist is not None else None,
                     near_home=car.was_near_home,
                     last_mqtt_s=round(last_msg_ago) if self.last_mqtt_time[cid] else None)

    def heartbeat(self):
        """Periodic status dump so we can tell the service is alive and data is flowing."""
        self.log_car_states(event="heartbeat")

        # Warn if any car hasn't sent data recently. Note: a car that is parked
        # and asleep legitimately stops publishing, so stale data alone is not
        # proof of a broken connection — the watchdog below uses the actual
        # MQTT connection state for that.
        now = time.time()
        for cid in CAR_IDS:
            last = self.last_mqtt_time[cid]
            if last > 0 and (now - last) > self.heartbeat_interval:
                log.warning("mqtt_data_stale", car=cid,
                            seconds_since_last=round(now - last))

        self.check_mqtt_health(now)

        # Schedule next heartbeat
        if self.loop:
            self.heartbeat_handle = self.loop.call_later(
                self.heartbeat_interval, self.heartbeat)

    def check_mqtt_health(self, now: float):
        """Recover the MQTT connection if it has dropped.

        paho's loop_start() has built-in auto-reconnect, but it can get wedged
        (zombie socket, broker restart, NAT idle timeout) and never recover. We
        nudge it with an explicit reconnect, and if the connection stays down
        past MQTT_WATCHDOG_TIMEOUT we exit so the container restart policy gives
        us a clean process — the automated version of a manual restart.
        """
        client = self.mqtt_client
        if client is None:
            return

        if client.is_connected():
            if self.mqtt_down_since is not None:
                log.info("mqtt_reconnected",
                         down_for_s=round(now - self.mqtt_down_since))
            self.mqtt_down_since = None
            return

        # Connection is down.
        if self.mqtt_down_since is None:
            self.mqtt_down_since = now
        down_for = now - self.mqtt_down_since
        log.warning("mqtt_connection_down", down_for_s=round(down_for))

        if MQTT_WATCHDOG_TIMEOUT and down_for >= MQTT_WATCHDOG_TIMEOUT:
            log.error("mqtt_watchdog_restart",
                      down_for_s=round(down_for),
                      timeout_s=MQTT_WATCHDOG_TIMEOUT)
            # Hard exit; the container's restart policy brings us back fresh.
            os._exit(1)
            return  # pragma: no cover - os._exit does not return

        try:
            client.reconnect()
            log.info("mqtt_reconnect_requested")
        except Exception as exc:
            log.warning("mqtt_reconnect_failed", error=str(exc))

    def mark_initialized(self):
        """Called after a short delay to mark retained messages as processed."""
        self.initialized = True
        for cid, car in self.cars.items():
            dist = car.distance_from_home()
            # Set initial near-home state so we don't false-trigger
            if dist is not None:
                car.was_near_home = dist <= OPEN_DISTANCE_M
        self.log_car_states(event="initial_state")
        log.info("initialized",
                 open_distance_m=OPEN_DISTANCE_M,
                 open_cooldown_s=OPEN_COOLDOWN,
                 close_cooldown_s=CLOSE_COOLDOWN,
                 heartbeat_interval_s=self.heartbeat_interval,
                 open_on_reverse_at_home=OPEN_ON_REVERSE_AT_HOME,
                 close_on_park_after_arrival=CLOSE_ON_PARK_AFTER_ARRIVAL,
                 departure_close_distance_m=DEPARTURE_CLOSE_DISTANCE_M,
                 close_on_park_delay_s=CLOSE_ON_PARK_DELAY_S,
                 door_travel_s=DOOR_TRAVEL_S,
                 garage_car_ids=GARAGE_CAR_IDS)

        # Start periodic heartbeat
        if self.loop:
            self.heartbeat_handle = self.loop.call_later(
                self.heartbeat_interval, self.heartbeat)

    def start_mqtt(self):
        topics = [
            "latitude", "longitude", "speed",
            "geofence", "state", "shift_state", "heading",
        ]

        def on_connect(client, userdata, flags, reason_code, properties):
            if reason_code != 0:
                log.error("mqtt_connect_failed", reason_code=reason_code)
                return
            mqtt_host = os.environ.get("MQTT_HOST", "localhost")
            log.info("mqtt_connected", host=mqtt_host)
            self.mqtt_down_since = None
            for car_id in CAR_IDS:
                for topic in topics:
                    client.subscribe(f"teslamate/cars/{car_id}/{topic}")
            # After retained messages arrive (give it 3 seconds), mark as
            # initialized. Only on the first connect — on a reconnect we must
            # keep our existing state rather than re-baselining near-home.
            if not self.initialized:
                self.init_timer = self.loop.call_later(3.0, self.mark_initialized)

        def on_disconnect(client, userdata, flags, reason_code, properties):
            log.warning("mqtt_disconnected", reason_code=reason_code)
            if self.mqtt_down_since is None:
                self.mqtt_down_since = time.time()

        def on_message(client, userdata, msg):
            parts = msg.topic.split("/")
            if len(parts) != 4:
                log.debug("mqtt_unexpected_topic", topic=msg.topic)
                return
            car_id = int(parts[2])
            if car_id not in self.cars:
                log.debug("mqtt_unknown_car", car_id=car_id, topic=msg.topic)
                return
            metric = parts[3]
            value = msg.payload.decode("utf-8", errors="replace")
            self.handle_update(car_id, metric, value)

        mqtt_host = os.environ.get("MQTT_HOST", "localhost")
        mqtt_port = int(os.environ.get("MQTT_PORT", "1883"))

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message

        log.info("mqtt_connecting", host=mqtt_host, port=mqtt_port)
        client.connect(mqtt_host, mqtt_port, keepalive=60)
        client.loop_start()
        self.mqtt_client = client
        return client

    async def run(self):
        self.loop = asyncio.get_event_loop()
        await self.connect_meross()
        mqtt_client = self.start_mqtt()

        try:
            while True:
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass
        finally:
            log.info("shutting_down")
            if self.heartbeat_handle:
                self.heartbeat_handle.cancel()
            mqtt_client.loop_stop()
            mqtt_client.disconnect()
            if self.meross_manager:
                self.meross_manager.close()
            if self.meross_http:
                await self.meross_http.async_logout()
            log.info("shutdown_complete")


def main():
    log.info("service_starting", version=APP_VERSION, python=sys.version.split()[0])
    service = GarageDoorService()
    try:
        asyncio.run(service.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
