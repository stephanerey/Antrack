import asyncio
from concurrent.futures import Future

from antrack.core.antenna.config import AxisDriverConnectionConfig
from antrack.core.antenna.backend import BaseAntennaBackend
from antrack.core.antenna.controller_qt import AntennaControllerQt, _polling_intervals_for_config
from antrack.core.axis.axis_driver_backend import AxisDriverBackend
from antrack.core.antenna.types import AntennaConnectionMode, AntennaConnectionState
from antrack.core.telemetry import TelemetryJournal


class DummyThreadManager:
    def run_coro(self, _loop_name, coro_or_factory, timeout=None):
        coro = coro_or_factory() if callable(coro_or_factory) else coro_or_factory
        return asyncio.run(coro)


class RecordingThreadManager:
    def __init__(self):
        self.timeouts = []

    def run_coro(self, _loop_name, coro_or_factory, timeout=None):
        self.timeouts.append(timeout)
        coro = coro_or_factory() if callable(coro_or_factory) else coro_or_factory
        return asyncio.run(coro)


class SubmittingThreadManager(DummyThreadManager):
    def submit_coro(self, _loop_name, coro_or_factory):
        future = Future()
        coro = coro_or_factory() if callable(coro_or_factory) else coro_or_factory
        try:
            future.set_result(asyncio.run(coro))
        except Exception as exc:
            future.set_exception(exc)
        return future


class FakeBackend(BaseAntennaBackend):
    def __init__(self):
        super().__init__("FakeBackend")
        self.calls = []

    def is_connected(self) -> bool:
        return self.state == AntennaConnectionState.CONNECTED

    async def connect(self) -> None:
        self.calls.append("connect")
        self.state = AntennaConnectionState.CONNECTED
        self.telemetry.az = 12.5
        self.telemetry.el = 34.5

    async def disconnect(self) -> None:
        self.calls.append("disconnect")
        self.state = AntennaConnectionState.DISCONNECTED

    async def set_az_speed(self, speed: float) -> int | None:
        self.calls.append(("set_az_speed", speed))
        self.telemetry.az_setrate = speed
        return int(speed)

    async def set_el_speed(self, speed: float) -> int | None:
        self.calls.append(("set_el_speed", speed))
        self.telemetry.el_setrate = speed
        return int(speed)

    async def move_cw(self) -> int | None:
        self.calls.append("move_cw")
        return 1

    async def move_ccw(self) -> int | None:
        self.calls.append("move_ccw")
        return 1

    async def move_up(self) -> int | None:
        self.calls.append("move_up")
        return 1

    async def move_down(self) -> int | None:
        self.calls.append("move_down")
        return 1

    async def stop_az(self) -> int | None:
        self.calls.append("stop_az")
        return 1

    async def stop_el(self) -> int | None:
        self.calls.append("stop_el")
        return 1

    async def set_target_position(self, azimuth: float, elevation: float) -> None:
        self.calls.append(("set_target_position", azimuth, elevation))

    async def get_position(self):
        self.calls.append("get_position")
        return 12.5, 34.5

    async def get_status(self):
        self.calls.append("get_status")
        return {"endstop_az": 1, "endstop_el": 0}

    async def get_versions(self):
        self.calls.append("get_versions")
        self.versions.server_version = "fake"
        return self.versions


def test_controller_emits_connection_state_changes():
    backend = FakeBackend()
    controller = AntennaControllerQt(backend, thread_manager=DummyThreadManager())
    states = []
    controller.connection_state_changed.connect(states.append)

    assert controller.connect() is True
    controller.disconnect()

    assert states[0] == "CONNECTING"
    assert "CONNECTED" in states
    assert states[-1] == "DISCONNECTED"


def test_controller_exposes_axis_driver_parameter_snapshot_and_async_refresh_only_for_axis_driver():
    manager = SubmittingThreadManager()
    generic = AntennaControllerQt(FakeBackend(), thread_manager=manager)
    assert generic.get_axis_driver_parameters() is None
    assert generic.refresh_axis_driver_parameters() is None

    backend = AxisDriverBackend(AxisDriverConnectionConfig())
    controller = AntennaControllerQt(backend, thread_manager=manager)
    snapshot = controller.get_axis_driver_parameters()
    assert snapshot["backend"] == "AxisDriver"
    assert snapshot["connected"] is False
    refresh = controller.refresh_axis_driver_parameters()
    assert isinstance(refresh, Future)
    assert refresh.result()["status"] == "unavailable"
    assert refresh.result()["snapshot"] is None


def test_controller_emits_telemetry_and_status_payloads():
    backend = FakeBackend()
    controller = AntennaControllerQt(backend, thread_manager=DummyThreadManager())
    telemetry = []
    statuses = []
    controller.connect()
    controller.antenna_telemetry_updated.connect(telemetry.append)
    controller.status_updated.connect(statuses.append)

    controller.get_position()
    controller.get_status()

    assert telemetry[-1]["az"] == 12.5
    assert statuses[-1]["endstop_az"] == 1


def test_controller_telemetry_payload_includes_index_fields():
    backend = FakeBackend()
    backend.telemetry.index_az = 1
    backend.telemetry.index_el = 2
    controller = AntennaControllerQt(backend, thread_manager=DummyThreadManager())
    controller.connect()

    payload = controller.get_antenna_telemetry()

    assert payload["index_az"] == 1
    assert payload["index_el"] == 2


def test_controller_applies_position_offsets_and_preserves_uncorrected_values():
    backend = FakeBackend()
    backend.telemetry.az = 359.0
    backend.telemetry.el = 10.0
    controller = AntennaControllerQt(
        backend,
        thread_manager=DummyThreadManager(),
        position_offsets=(2.0, -1.5),
    )

    payload = controller.get_antenna_telemetry()

    assert payload["az"] == 1.0
    assert payload["el"] == 8.5
    assert payload["az_uncorrected"] == 359.0
    assert payload["el_uncorrected"] == 10.0
    assert backend.telemetry.az == 359.0
    assert backend.telemetry.el == 10.0


def test_controller_compensates_offsets_for_absolute_target_commands():
    backend = FakeBackend()
    controller = AntennaControllerQt(
        backend,
        thread_manager=DummyThreadManager(),
        position_offsets=(2.0, -1.5),
    )

    controller.set_target_position(1.0, 8.5)

    assert backend.calls == [("set_target_position", 359.0, 10.0)]


def test_controller_reprojects_a_cached_position_without_a_new_measurement():
    backend = FakeBackend()
    backend.telemetry.az = 359.0
    backend.telemetry.el = 10.0
    backend.telemetry.stamp_position_sample(123.0, 456.0)
    controller = AntennaControllerQt(backend, thread_manager=DummyThreadManager())
    controller.get_antenna_telemetry()

    controller.set_position_offsets((2.0, -1.5))
    assert (controller.antenna.az, controller.antenna.el) == (1.0, 8.5)
    payload = controller.get_antenna_telemetry()
    assert payload["position_sample_monotonic"] == 123.0
    assert payload["position_sample_timestamp"] == 456.0
    assert (payload["az_uncorrected"], payload["el_uncorrected"]) == (359.0, 10.0)
    assert backend.calls == []


def test_controller_methods_map_to_backend_calls():
    backend = FakeBackend()
    controller = AntennaControllerQt(backend, thread_manager=DummyThreadManager())
    controller.connect()

    controller.set_az_speed(42, timeout=1.0)
    controller.move_cw(timeout=1.0)
    controller.stop_az(timeout=1.0)

    assert ("set_az_speed", 42) in backend.calls
    assert "move_cw" in backend.calls
    assert "stop_az" in backend.calls


def test_controller_manual_commands_are_submitted_without_blocking_api():
    backend = FakeBackend()
    backend.state = AntennaConnectionState.CONNECTED
    controller = AntennaControllerQt(backend, thread_manager=SubmittingThreadManager())
    results = []
    controller.manual_command_finished.connect(lambda name, ok, error: results.append((name, ok, error)))

    jog_future = controller.manual_jog_async("az", "CW", 42)
    stop_future = controller.stop_manual_axis_async("az")

    assert jog_future.done()
    assert stop_future.done()
    assert backend.calls == [("set_az_speed", 42), "move_cw", "stop_az"]
    assert controller.antenna.az_setrate == 42.0
    assert results == [("jog_az_cw", True, ""), ("stop_az", True, "")]


def test_controller_emergency_stop_submits_both_axis_stops():
    backend = FakeBackend()
    backend.state = AntennaConnectionState.CONNECTED
    controller = AntennaControllerQt(backend, thread_manager=SubmittingThreadManager())

    future = controller.emergency_stop_async()

    assert future.done()
    assert backend.calls == ["stop_az", "stop_el"]
    assert controller.axis_status == {
        "antenna": "STOPPED",
        "azimuth": "STOP",
        "elevation": "STOP",
    }


def test_manual_motion_is_journaled_with_host_dispatch_time(tmp_path):
    backend = FakeBackend()
    backend.state = AntennaConnectionState.CONNECTED
    journal = TelemetryJournal(tmp_path)
    controller = AntennaControllerQt(backend, thread_manager=SubmittingThreadManager(), telemetry=journal)
    try:
        controller.manual_jog_async("az", "CCW", 42).result()
        controller.stop_manual_axis_async("az").result()
        jog, stop = journal.recent_events()
        assert jog.kind == stop.kind == "motion_command"
        assert jog.source == stop.source == "manual"
        assert jog.payload["command"] == "jog_az_ccw"
        assert jog.payload["axis"] == "az"
        assert jog.payload["requested_speed"] == 42
        assert jog.payload["started_monotonic_s"] <= jog.measured_monotonic <= jog.received_monotonic
        assert stop.payload["command"] == "stop_az"
        assert stop.valid
    finally:
        journal.close()


def test_axis_driver_controller_uses_extended_poll_timeouts():
    backend = AxisDriverBackend(
        AxisDriverConnectionConfig(
            comport="COM7",
            command_timeout_s=0.5,
            serial_timeout_s=0.15,
        ),
        serial_factory=lambda **_kwargs: None,
    )
    backend.state = AntennaConnectionState.CONNECTED
    backend.telemetry.az = 12.5
    backend.telemetry.el = 34.5
    thread_manager = RecordingThreadManager()
    controller = AntennaControllerQt(backend, thread_manager=thread_manager)

    async def fake_get_position():
        return 12.5, 34.5

    async def fake_get_status():
        return {"endstop_az": 1, "endstop_el": 0}

    backend.get_position = fake_get_position
    backend.get_status = fake_get_status

    controller.get_position()
    controller.get_status()

    assert thread_manager.timeouts[0] >= 2.0
    assert thread_manager.timeouts[1] >= 5.0


def test_axis_driver_controller_uses_extended_motion_timeout():
    backend = AxisDriverBackend(
        AxisDriverConnectionConfig(
            comport="COM7",
            command_timeout_s=0.5,
            serial_timeout_s=0.15,
        ),
        serial_factory=lambda **_kwargs: None,
    )
    backend.state = AntennaConnectionState.CONNECTED
    thread_manager = RecordingThreadManager()
    controller = AntennaControllerQt(backend, thread_manager=thread_manager)

    async def fake_set_az_speed(_speed):
        return 42

    backend.set_az_speed = fake_set_az_speed

    controller.set_az_speed(42)

    assert thread_manager.timeouts[0] >= 6.0


def test_axis_driver_polling_intervals_are_clamped_for_slow_rs485():
    config = AxisDriverConnectionConfig(
        comport="COM7",
        position_interval_s=0.1,
        status_interval_s=0.25,
    )
    wrapped = type(
        "Cfg",
        (),
        {
            "mode": AntennaConnectionMode.AXIS_DRIVER,
            "selected_config": config,
        },
    )()

    polling = _polling_intervals_for_config(wrapped)

    assert polling == (0.1, 0.25)


def test_axis_driver_polling_intervals_apply_only_busy_loop_floor():
    config = AxisDriverConnectionConfig(
        comport="COM7",
        position_interval_s=0.0,
        status_interval_s=0.0,
    )
    wrapped = type(
        "Cfg",
        (),
        {
            "mode": AntennaConnectionMode.AXIS_DRIVER,
            "selected_config": config,
        },
    )()

    polling = _polling_intervals_for_config(wrapped)

    assert polling == (0.1, 0.1)
