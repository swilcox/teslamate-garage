"""Tests for garage door automation logic."""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from garage_door import (
    HOME_GEOFENCE,
    HOME_LAT,
    HOME_LON,
    CarState,
    GarageDoorService,
    haversine_m,
)


# --- haversine_m ---


def test_haversine_same_point():
    assert haversine_m(35.78, -86.92, 35.78, -86.92) == 0.0


def test_haversine_known_distance():
    # Nashville to Memphis is roughly 316km
    dist = haversine_m(36.1627, -86.7816, 35.1496, -90.0490)
    assert 310_000 < dist < 325_000


def test_haversine_short_distance():
    # ~111m per 0.001 degree latitude at this latitude
    dist = haversine_m(35.781, -86.917, 35.782, -86.917)
    assert 100 < dist < 120


# --- CarState ---


def test_car_state_is_home():
    car = CarState(car_id=1, geofence=HOME_GEOFENCE)
    assert car.is_home is True


def test_car_state_not_home():
    car = CarState(car_id=1, geofence="Work")
    assert car.is_home is False


def test_car_state_not_home_empty():
    car = CarState(car_id=1, geofence="")
    assert car.is_home is False


def test_car_state_is_driving():
    assert CarState(car_id=1, shift_state="D").is_driving is True
    assert CarState(car_id=1, shift_state="R").is_driving is True
    assert CarState(car_id=1, shift_state="P").is_driving is False
    assert CarState(car_id=1, shift_state="").is_driving is False


def test_car_state_is_parked():
    assert CarState(car_id=1, shift_state="P").is_parked is True
    assert CarState(car_id=1, shift_state="D").is_parked is False


def test_car_state_just_left_home():
    car = CarState(car_id=1, geofence="", prev_geofence=HOME_GEOFENCE)
    assert car.just_left_home is True


def test_car_state_just_left_home_false_when_still_home():
    car = CarState(car_id=1, geofence=HOME_GEOFENCE, prev_geofence=HOME_GEOFENCE)
    assert car.just_left_home is False


def test_car_state_just_left_home_false_when_never_home():
    car = CarState(car_id=1, geofence="", prev_geofence="Work")
    assert car.just_left_home is False


def test_distance_from_home_at_home():
    car = CarState(car_id=1, latitude=str(HOME_LAT), longitude=str(HOME_LON))
    assert car.distance_from_home() == 0.0


def test_distance_from_home_no_position():
    car = CarState(car_id=1)
    assert car.distance_from_home() is None


def test_distance_from_home_invalid():
    car = CarState(car_id=1, latitude="bad", longitude="-86.9")
    assert car.distance_from_home() is None


# --- GarageDoorService.handle_update (open logic) ---


class TestHandleUpdateOpen:
    def setup_method(self):
        self.service = GarageDoorService()
        self.service.initialized = True
        self.service.loop = MagicMock()
        # Prevent actual coroutine scheduling
        self.mock_future = MagicMock()
        self.run_patcher = patch(
            "garage_door.asyncio.run_coroutine_threadsafe",
            return_value=self.mock_future,
        )
        self.mock_run = self.run_patcher.start()

    def teardown_method(self):
        self.run_patcher.stop()

    def _place_car_far_away(self, car_id: int):
        """Put a car far from home so it can 'approach'."""
        car = self.service.cars[car_id]
        car.latitude = "36.0"
        car.longitude = "-87.0"
        car.was_near_home = False
        car.shift_state = "D"

    def test_approaching_home_triggers_open(self):
        self._place_car_far_away(1)
        # Simulate position update to within range
        self.service.handle_update(1, "latitude", str(HOME_LAT))
        self.service.handle_update(1, "longitude", str(HOME_LON))

        assert self.mock_run.called
        # The coroutine passed should be open_door
        call_args = self.mock_run.call_args
        coro = call_args[0][0]
        assert "open_door" in str(coro)

    def test_already_near_home_does_not_trigger(self):
        car = self.service.cars[1]
        car.latitude = str(HOME_LAT)
        car.longitude = str(HOME_LON)
        car.was_near_home = True
        car.shift_state = "D"

        self.service.handle_update(1, "latitude", str(HOME_LAT + 0.0001))
        assert not self.mock_run.called

    def test_not_driving_does_not_trigger(self):
        self._place_car_far_away(1)
        self.service.cars[1].shift_state = "P"  # Parked, not driving

        self.service.handle_update(1, "latitude", str(HOME_LAT))
        self.service.handle_update(1, "longitude", str(HOME_LON))
        assert not self.mock_run.called

    def test_not_initialized_does_not_trigger(self):
        self.service.initialized = False
        self._place_car_far_away(1)

        self.service.handle_update(1, "latitude", str(HOME_LAT))
        assert not self.mock_run.called


# --- GarageDoorService.handle_update (close logic) ---


class TestHandleUpdateClose:
    def setup_method(self):
        self.service = GarageDoorService()
        self.service.initialized = True
        self.service.loop = MagicMock()
        self.run_patcher = patch(
            "garage_door.asyncio.run_coroutine_threadsafe",
            return_value=MagicMock(),
        )
        self.mock_run = self.run_patcher.start()

    def teardown_method(self):
        self.run_patcher.stop()

    def test_leaving_home_triggers_close(self):
        car = self.service.cars[1]
        car.geofence = HOME_GEOFENCE

        self.service.handle_update(1, "geofence", "")

        assert self.mock_run.called
        coro = self.mock_run.call_args[0][0]
        assert "close_door" in str(coro)

    def test_arriving_home_does_not_trigger_close(self):
        car = self.service.cars[1]
        car.geofence = ""

        self.service.handle_update(1, "geofence", HOME_GEOFENCE)
        # Should not have called close (might have called open via distance,
        # but the geofence path shouldn't trigger close)
        for call in self.mock_run.call_args_list:
            coro = call[0][0]
            assert "close_door" not in str(coro)


# --- Optional shift-state triggers ---


class TestOptionalShiftTriggers:
    def setup_method(self):
        self.service = GarageDoorService()
        self.service.initialized = True
        self.service.loop = MagicMock()
        self.future = MagicMock()
        self.future.done.return_value = False
        self.run_patcher = patch(
            "garage_door.asyncio.run_coroutine_threadsafe",
            return_value=self.future,
        )
        self.mock_run = self.run_patcher.start()

    def teardown_method(self):
        self.run_patcher.stop()

    def _scheduled(self, name: str) -> list:
        coros = [c[0][0] for c in self.mock_run.call_args_list]
        for coro in coros:
            coro.close()  # avoid "never awaited" warnings
        return [c for c in coros if name in str(c)]

    def _park_at_home(self, car_id: int):
        car = self.service.cars[car_id]
        car.geofence = HOME_GEOFENCE
        car.latitude = str(HOME_LAT)
        car.longitude = str(HOME_LON)
        car.was_near_home = True
        car.shift_state = "P"
        return car

    def _arrive(self, car_id: int):
        car = self.service.cars[car_id]
        car.latitude, car.longitude = "36.0", "-87.0"
        car.was_near_home = False
        car.shift_state = "D"
        self.service.handle_update(car_id, "latitude", str(HOME_LAT))
        self.service.handle_update(car_id, "longitude", str(HOME_LON))
        for c in self.mock_run.call_args_list:
            c[0][0].close()
        self.mock_run.reset_mock()
        return car

    # Defaults: nothing new happens
    def test_defaults_reverse_does_not_open(self):
        self._park_at_home(1)
        self.service.handle_update(1, "shift_state", "R")
        assert not self.mock_run.called

    def test_defaults_park_does_not_close(self):
        self._arrive(1)
        self.service.handle_update(1, "shift_state", "P")
        assert not self.mock_run.called

    def test_defaults_departure_distance_does_not_close(self):
        self._park_at_home(1)
        self.service.handle_update(1, "shift_state", "D")
        self.service.handle_update(1, "latitude", str(HOME_LAT + 0.001))
        assert not self.mock_run.called

    # OPEN_ON_REVERSE_AT_HOME
    def test_reverse_at_home_opens(self):
        self._park_at_home(1)
        with patch("garage_door.OPEN_ON_REVERSE_AT_HOME", True):
            self.service.handle_update(1, "shift_state", "R")
        assert len(self._scheduled("open_door")) == 1

    def test_reverse_away_from_home_does_not_open(self):
        car = self._park_at_home(1)
        car.geofence = "Work"
        with patch("garage_door.OPEN_ON_REVERSE_AT_HOME", True):
            self.service.handle_update(1, "shift_state", "R")
        assert not self.mock_run.called

    def test_drive_at_home_does_not_open(self):
        self._park_at_home(1)
        with patch("garage_door.OPEN_ON_REVERSE_AT_HOME", True):
            self.service.handle_update(1, "shift_state", "D")
        assert not self.mock_run.called

    def test_reverse_ignored_for_non_garage_car(self):
        self._park_at_home(1)
        with patch("garage_door.OPEN_ON_REVERSE_AT_HOME", True), \
                patch("garage_door.GARAGE_CAR_IDS", [2]):
            self.service.handle_update(1, "shift_state", "R")
        assert not self.mock_run.called

    # CLOSE_ON_PARK_AFTER_ARRIVAL
    def test_park_after_arrival_schedules_delayed_close(self):
        self._arrive(1)
        with patch("garage_door.CLOSE_ON_PARK_AFTER_ARRIVAL", True):
            self.service.handle_update(1, "shift_state", "P")
        assert len(self._scheduled("delayed_park_close")) == 1
        assert not self._scheduled("close_door")
        assert self.service.pending_park_close[1] is self.future

    def test_park_without_arrival_does_not_close(self):
        car = self._park_at_home(1)
        car.shift_state = "D"  # e.g. repositioning in the driveway
        with patch("garage_door.CLOSE_ON_PARK_AFTER_ARRIVAL", True):
            self.service.handle_update(1, "shift_state", "P")
        assert not self.mock_run.called

    def test_shift_out_of_park_cancels_pending_close(self):
        car = self._arrive(1)
        with patch("garage_door.CLOSE_ON_PARK_AFTER_ARRIVAL", True):
            self.service.handle_update(1, "shift_state", "P")
            self.service.handle_update(1, "shift_state", "R")  # re-adjusting
        self.future.cancel.assert_called_once()
        assert 1 not in self.service.pending_park_close
        assert car.arrived_home is True

    def test_repark_after_cancel_reschedules(self):
        self._arrive(1)
        with patch("garage_door.CLOSE_ON_PARK_AFTER_ARRIVAL", True):
            self.service.handle_update(1, "shift_state", "P")
            self.service.handle_update(1, "shift_state", "R")
            self.service.handle_update(1, "shift_state", "P")
        assert len(self._scheduled("delayed_park_close")) == 2
        assert self.future.cancel.call_count == 1

    def test_reverse_after_park_close_fired_is_a_departure(self):
        car = self._arrive(1)
        car.geofence = HOME_GEOFENCE
        with patch("garage_door.CLOSE_ON_PARK_AFTER_ARRIVAL", True):
            self.service.handle_update(1, "shift_state", "P")
            self.future.done.return_value = True  # close already happened
            car.arrived_home = False  # cleared by delayed_park_close
            self.service.handle_update(1, "shift_state", "R")
        self.future.cancel.assert_not_called()
        assert car.departing is True

    def test_park_after_arrival_ignored_for_non_garage_car(self):
        self._arrive(1)
        with patch("garage_door.CLOSE_ON_PARK_AFTER_ARRIVAL", True), \
                patch("garage_door.GARAGE_CAR_IDS", [2]):
            self.service.handle_update(1, "shift_state", "P")
        assert not self.mock_run.called

    # DEPARTURE_CLOSE_DISTANCE_M
    def test_departure_distance_closes(self):
        self._park_at_home(1)
        with patch("garage_door.DEPARTURE_CLOSE_DISTANCE_M", 15):
            self.service.handle_update(1, "shift_state", "D")
            # ~11m away: not yet
            self.service.handle_update(1, "latitude", str(HOME_LAT + 0.0001))
            assert not self._scheduled("close_door")
            # ~33m away: close, and only once
            self.service.handle_update(1, "latitude", str(HOME_LAT + 0.0003))
            self.service.handle_update(1, "latitude", str(HOME_LAT + 0.0005))
        assert len(self._scheduled("close_door")) == 1

    def test_departure_distance_requires_leaving_from_park_at_home(self):
        car = self.service.cars[1]
        car.geofence = HOME_GEOFENCE
        car.latitude, car.longitude = str(HOME_LAT), str(HOME_LON)
        car.was_near_home = True
        car.shift_state = "D"  # never parked at home
        with patch("garage_door.DEPARTURE_CLOSE_DISTANCE_M", 15):
            self.service.handle_update(1, "latitude", str(HOME_LAT + 0.0005))
        assert not self.mock_run.called


class TestCloseDoorDepartedCar:
    @pytest.mark.asyncio
    async def test_departed_car_excluded_from_safety_check(self):
        svc = GarageDoorService()
        svc.garage_device = MagicMock()
        svc.garage_device.async_update = AsyncMock()
        svc.garage_device.get_is_open = MagicMock(return_value=True)
        svc.garage_device.async_close = AsyncMock()
        svc.cars[1].geofence = HOME_GEOFENCE
        svc.cars[1].shift_state = "D"
        await svc.close_door("test", departed_car_id=1)
        svc.garage_device.async_close.assert_called_once()

    @pytest.mark.asyncio
    async def test_other_car_driving_still_blocks(self):
        svc = GarageDoorService()
        svc.garage_device = MagicMock()
        svc.garage_device.async_update = AsyncMock()
        svc.garage_device.get_is_open = MagicMock(return_value=True)
        svc.garage_device.async_close = AsyncMock()
        svc.cars[1].geofence = HOME_GEOFENCE
        svc.cars[1].shift_state = "D"
        svc.cars[2].geofence = HOME_GEOFENCE
        svc.cars[2].shift_state = "R"
        await svc.close_door("test", departed_car_id=1)
        svc.garage_device.async_close.assert_not_called()


class TestDelayedParkClose:
    @pytest.fixture
    def service(self):
        svc = GarageDoorService()
        svc.close_door = AsyncMock()
        svc.cars[1].arrived_home = True
        return svc

    @pytest.mark.asyncio
    async def test_closes_after_delay_without_cooldown(self, service):
        service.cars[1].shift_state = "P"
        with patch("garage_door.asyncio.sleep", new=AsyncMock()) as sleep, \
                patch("garage_door.CLOSE_ON_PARK_DELAY_S", 30):
            await service.delayed_park_close(1)
        sleep.assert_awaited_once_with(30)
        service.close_door.assert_awaited_once()
        assert service.close_door.await_args.kwargs["start_cooldown"] is False
        assert service.cars[1].arrived_home is False

    @pytest.mark.asyncio
    async def test_skips_if_no_longer_parked(self, service):
        service.cars[1].shift_state = "D"
        with patch("garage_door.asyncio.sleep", new=AsyncMock()):
            await service.delayed_park_close(1)
        service.close_door.assert_not_awaited()


class TestDoorMotionGuard:
    @pytest.fixture
    def service(self):
        svc = GarageDoorService()
        svc.garage_device = MagicMock()
        svc.garage_device.async_update = AsyncMock()
        svc.garage_device.get_is_open = MagicMock(return_value=False)
        svc.garage_device.async_open = AsyncMock()
        svc.garage_device.async_close = AsyncMock()
        return svc

    @pytest.mark.asyncio
    async def test_open_waits_for_recent_command(self, service):
        service.last_command_time = time.time()
        with patch("garage_door.asyncio.sleep", new=AsyncMock()) as sleep, \
                patch("garage_door.DOOR_TRAVEL_S", 20):
            await service.open_door("test", ignore_cooldowns=True)
        sleep.assert_awaited_once()
        assert 19 < sleep.await_args.args[0] <= 20
        service.garage_device.async_open.assert_called_once_with(channel=0)

    @pytest.mark.asyncio
    async def test_no_wait_when_door_idle(self, service):
        with patch("garage_door.asyncio.sleep", new=AsyncMock()) as sleep:
            await service.open_door("test")
        sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_close_waits_for_recent_open(self, service):
        service.garage_device.get_is_open = MagicMock(return_value=True)
        service.last_command_time = time.time()
        with patch("garage_door.asyncio.sleep", new=AsyncMock()) as sleep:
            await service.close_door("test")
        sleep.assert_awaited_once()
        service.garage_device.async_close.assert_called_once_with(channel=0)

    @pytest.mark.asyncio
    async def test_commands_record_last_command_time(self, service):
        await service.open_door("test")
        assert service.last_command_time > 0
        assert service.last_open_time == service.last_command_time

    @pytest.mark.asyncio
    async def test_close_without_cooldown(self, service):
        service.garage_device.get_is_open = MagicMock(return_value=True)
        await service.close_door("test", start_cooldown=False)
        assert service.last_close_time == 0
        assert service.last_command_time > 0


# --- GarageDoorService.open_door cooldowns ---


class TestOpenDoorCooldowns:
    @pytest.fixture
    def service(self):
        svc = GarageDoorService()
        svc.garage_device = MagicMock()
        svc.garage_device.async_update = AsyncMock()
        svc.garage_device.get_is_open = MagicMock(return_value=False)
        svc.garage_device.async_open = AsyncMock()
        return svc

    @pytest.mark.asyncio
    async def test_open_cooldown_blocks(self, service):
        service.last_open_time = time.time()
        await service.open_door("test")
        service.garage_device.async_open.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_cooldown_blocks_open(self, service):
        service.last_close_time = time.time()
        await service.open_door("test")
        service.garage_device.async_open.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_cooldown_opens(self, service):
        service.last_open_time = 0
        service.last_close_time = 0
        await service.open_door("test")
        service.garage_device.async_open.assert_called_once_with(channel=0)

    @pytest.mark.asyncio
    async def test_ignore_cooldowns_opens(self, service):
        service.last_open_time = time.time()
        service.last_close_time = time.time()
        await service.open_door("test", ignore_cooldowns=True)
        service.garage_device.async_open.assert_called_once_with(channel=0)

    @pytest.mark.asyncio
    async def test_already_open_skips(self, service):
        service.garage_device.get_is_open = MagicMock(return_value=True)
        await service.open_door("test")
        service.garage_device.async_open.assert_not_called()


# --- GarageDoorService.close_door safety ---


class TestCloseDoorSafety:
    @pytest.fixture
    def service(self):
        svc = GarageDoorService()
        svc.garage_device = MagicMock()
        svc.garage_device.async_update = AsyncMock()
        svc.garage_device.get_is_open = MagicMock(return_value=True)
        svc.garage_device.async_close = AsyncMock()
        return svc

    @pytest.mark.asyncio
    async def test_close_when_safe(self, service):
        # No cars driving at home
        await service.close_door("test")
        service.garage_device.async_close.assert_called_once_with(channel=0)

    @pytest.mark.asyncio
    async def test_close_refused_car_driving_at_home(self, service):
        car = service.cars[1]
        car.geofence = HOME_GEOFENCE
        car.shift_state = "D"
        await service.close_door("test")
        service.garage_device.async_close.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_refused_car_reversing_at_home(self, service):
        car = service.cars[2]
        car.geofence = HOME_GEOFENCE
        car.shift_state = "R"
        await service.close_door("test")
        service.garage_device.async_close.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_ok_car_driving_not_home(self, service):
        car = service.cars[1]
        car.geofence = ""
        car.shift_state = "D"
        await service.close_door("test")
        service.garage_device.async_close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_already_closed_skips(self, service):
        service.garage_device.get_is_open = MagicMock(return_value=False)
        await service.close_door("test")
        service.garage_device.async_close.assert_not_called()


# --- GarageDoorService.check_mqtt_health (connection watchdog) ---


class TestCheckMqttHealth:
    def setup_method(self):
        self.service = GarageDoorService()
        self.client = MagicMock()
        self.service.mqtt_client = self.client

    def test_no_client_is_noop(self):
        self.service.mqtt_client = None
        # Should not raise even though there is no client.
        self.service.check_mqtt_health(time.time())

    def test_connected_clears_down_state(self):
        self.client.is_connected.return_value = True
        self.service.mqtt_down_since = time.time() - 30

        self.service.check_mqtt_health(time.time())

        assert self.service.mqtt_down_since is None
        self.client.reconnect.assert_not_called()

    def test_connected_stays_clear(self):
        self.client.is_connected.return_value = True
        self.service.mqtt_down_since = None

        self.service.check_mqtt_health(time.time())

        assert self.service.mqtt_down_since is None
        self.client.reconnect.assert_not_called()

    def test_down_first_time_records_and_reconnects(self):
        self.client.is_connected.return_value = False
        self.service.mqtt_down_since = None
        now = time.time()

        with patch("garage_door.MQTT_WATCHDOG_TIMEOUT", 600):
            self.service.check_mqtt_health(now)

        # Marks the start of the outage and nudges a reconnect.
        assert self.service.mqtt_down_since == now
        self.client.reconnect.assert_called_once()

    def test_down_under_timeout_reconnects_without_exit(self):
        self.client.is_connected.return_value = False
        now = time.time()
        self.service.mqtt_down_since = now - 60  # well under the 600s timeout

        with patch("garage_door.MQTT_WATCHDOG_TIMEOUT", 600), \
                patch("garage_door.os._exit") as mock_exit:
            self.service.check_mqtt_health(now)

        mock_exit.assert_not_called()
        self.client.reconnect.assert_called_once()

    def test_watchdog_exits_after_timeout(self):
        self.client.is_connected.return_value = False
        now = time.time()
        self.service.mqtt_down_since = now - 601  # just past the 600s timeout

        with patch("garage_door.MQTT_WATCHDOG_TIMEOUT", 600), \
                patch("garage_door.os._exit") as mock_exit:
            self.service.check_mqtt_health(now)

        mock_exit.assert_called_once_with(1)
        # We exit instead of attempting another reconnect.
        self.client.reconnect.assert_not_called()

    def test_watchdog_disabled_when_timeout_zero(self):
        self.client.is_connected.return_value = False
        now = time.time()
        self.service.mqtt_down_since = now - 100_000  # very stale

        with patch("garage_door.MQTT_WATCHDOG_TIMEOUT", 0), \
                patch("garage_door.os._exit") as mock_exit:
            self.service.check_mqtt_health(now)

        # Timeout of 0 disables the self-restart; we just keep reconnecting.
        mock_exit.assert_not_called()
        self.client.reconnect.assert_called_once()

    def test_reconnect_exception_is_swallowed(self):
        self.client.is_connected.return_value = False
        self.client.reconnect.side_effect = OSError("connection refused")
        now = time.time()
        self.service.mqtt_down_since = now - 60

        with patch("garage_door.MQTT_WATCHDOG_TIMEOUT", 600):
            # A failing reconnect must not crash the heartbeat.
            self.service.check_mqtt_health(now)

        self.client.reconnect.assert_called_once()
