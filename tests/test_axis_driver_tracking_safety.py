import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from PyQt5.QtWidgets import QApplication, QWidget

from antrack.core.antenna.types import AntennaConnectionMode
from antrack.gui.motion_settings import MotionSettingsMixin
from antrack.gui.settings_runtime import SettingsRuntimeMixin
from antrack.tracking.pass_trackability import PreviewLimits
from antrack.tracking.reacquisition import MotionEnvelope
from antrack.tracking.tracking import Tracker, TrackedObject, automatic_tracking_elevation_allowed
from antrack.tracking.tracking_manager import TrackingManager
from antrack.utils.settings_loader import open_settings_snapshot, save_settings_batch


class DummyThreadManager:
    def __init__(self):
        self.tracking_manager = None
        self.threads = {}

    def get_worker(self, _name):
        return None

    def start_thread(self, *_args):
        return None

    def stop_thread(self, _name):
        pass


class RecordingTrackingManager(TrackingManager):
    def __init__(self, thread_manager):
        super().__init__(thread_manager)
        self.unregistered = Event()

    def unregister_tracker(self, tracker):
        super().unregister_tracker(tracker)
        self.unregistered.set()


class AxisDriverClient:
    def __init__(self):
        now = time.monotonic()
        self.antenna = SimpleNamespace(
            az=10.0,
            el=20.0,
            az_setrate=0.0,
            el_setrate=0.0,
            az_rate=0.0,
            el_rate=0.0,
            endstop_az=0,
            endstop_el=0,
            last_update_monotonic=now,
        )
        self.axis_status = {"azimuth": "STOP", "elevation": "STOP"}
        self.server_status = "CONNECTED"
        self.polling_intervals = (0.1, 0.25)
        self.commands = []

    def current_mode(self):
        return AntennaConnectionMode.AXIS_DRIVER

    def supports_absolute_targets(self):
        return False

    def set_az_speed(self, speed):
        self.commands.append(("set_az_speed", speed))
        return speed

    def set_el_speed(self, speed):
        self.commands.append(("set_el_speed", speed))
        return speed

    def move_cw(self):
        self.commands.append("move_cw")
        return 100

    def move_ccw(self):
        self.commands.append("move_ccw")
        return 101

    def move_up(self):
        self.commands.append("move_up")
        return 100

    def move_down(self):
        self.commands.append("move_down")
        return 101

    def stop_az(self):
        self.commands.append("stop_az")
        return 10

    def stop_el(self):
        self.commands.append("stop_el")
        return 10


def _tracked_object():
    tracked = TrackedObject()
    tracked.az_set = 50.0
    tracked.el_set = 30.0
    return tracked


def _tracking_settings():
    return {
        "ANTENNA": {
            "az_tracking_error_threshold": 0.05,
            "el_tracking_error_threshold": 0.05,
            "az_approach_error_threshold": 5,
            "el_approach_error_threshold": 5,
            "az_close_error_threshold": 1,
            "el_close_error_threshold": 1,
            "az_speed_far_tracking": 500,
            "az_speed_approach_tracking": 100,
            "az_speed_close_tracking": 10,
            "el_speed_far_tracking": 500,
            "el_speed_approach_tracking": 100,
            "el_speed_close_tracking": 10,
            "az_forbidden_ranges": "",
            "el_forbidden_ranges": "",
        }
    }


def test_tracking_settings_take_effect_together_without_restarting_motion():
    client = AxisDriverClient()
    tracked = _tracked_object()
    tracked.az_set = 35.0
    tracked.el_set = 20.04
    old = _tracking_settings()
    tracker = Tracker(client, settings=old, thread_manager=DummyThreadManager(), tracked_object=tracked)
    tracker.step()
    assert ("set_az_speed", 500.0) in client.commands
    assert "move_cw" in client.commands
    client.commands.clear()

    new = {"ANTENNA": {**old["ANTENNA"], "az_tracking_error_threshold": 0.03,
                      "el_tracking_error_threshold": 0.03, "az_speed_far_tracking": 450}}
    assert not tracker.stage_runtime_settings(new, lambda: True)
    assert tracker.settings["ANTENNA"]["az_tracking_error_threshold"] == 0.05
    assert tracker.settings["ANTENNA"]["el_tracking_error_threshold"] == 0.05
    assert client.commands == []
    tracker.step()

    assert tracker.settings["ANTENNA"]["az_tracking_error_threshold"] == 0.03
    assert tracker.settings["ANTENNA"]["el_tracking_error_threshold"] == 0.03
    assert ("set_az_speed", 450.0) in client.commands
    assert "move_up" in client.commands
    assert "stop_az" not in client.commands and "move_cw" not in client.commands
    assert tracker.stage_runtime_settings(new, lambda: True)


@pytest.mark.parametrize("idle_first", [True, False])
def test_wait_for_idle_does_not_share_next_cycle_permission(tmp_path, idle_first):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1}', encoding="utf-8")
    snapshot = save_settings_batch(open_settings_snapshot(path), _tracking_settings())

    class Runtime(QWidget, SettingsRuntimeMixin, MotionSettingsMixin):
        pass

    view = Runtime()
    view.settings = snapshot.settings
    view.setup_settings_runtime(snapshot)
    client = AxisDriverClient()
    target = _tracked_object()
    target.az_set, target.el_set = 35.0, 20.04
    view.tracker = Tracker(client, settings=view.settings, thread_manager=None, tracked_object=target)
    tracking = True
    view.tracker.is_running = lambda: tracking

    def save_change(key, value, next_cycle):
        nonlocal snapshot
        snapshot = save_settings_batch(snapshot, {"ANTENNA": {key: value}})
        view._schedule_settings_activation(snapshot, {("ANTENNA", key)}, allow_cycle=next_cycle)

    try:
        view.tracker.step()
        client.commands.clear()
        changes = [("AZ_SPEED_FAR_TRACKING", 450, False), ("EL_TRACKING_ERROR_THRESHOLD", 0.03, True)]
        if not idle_first:
            changes.reverse()
        for change in changes:
            save_change(*change)
        view.tracker.step()
        view._apply_pending_settings()

        assert view.settings["ANTENNA"]["el_tracking_error_threshold"] == 0.03
        assert view.tracker.settings["ANTENNA"]["az_speed_far_tracking"] == 500
        assert ("set_az_speed", 450) not in client.commands
        assert view._settings_pending["tracking"].fields == {("ANTENNA", "AZ_SPEED_FAR_TRACKING")}

        tracking = False
        client.commands.clear()
        view._apply_pending_settings()
        assert not view._settings_pending
        assert view.tracker.settings["ANTENNA"]["az_speed_far_tracking"] == 450
        assert client.commands == []
    finally:
        view.close_settings_runtime()
        view.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("consumed", [False, True])
def test_a_cycle_revision_is_not_valid_after_stop_and_restart(consumed):
    client = AxisDriverClient()
    old = _tracking_settings()
    tracker = Tracker(client, settings=old, thread_manager=DummyThreadManager(), tracked_object=_tracked_object())
    new = {"ANTENNA": {**old["ANTENNA"], "az_speed_far_tracking": 450}}
    assert not tracker.stage_runtime_settings(new, lambda: True, revision=1)
    if consumed:
        tracker.step()
        assert tracker.settings == new
    tracker.stop()
    tracker.start()
    client.commands.clear()
    tracker.step()
    assert tracker.settings == old
    assert ("set_az_speed", 450) not in client.commands


def test_tracking_settings_defer_during_scan_and_stop_keeps_priority():
    client = AxisDriverClient()
    old = _tracking_settings()
    tracker = Tracker(client, settings=old, thread_manager=None, tracked_object=_tracked_object())
    tracker.step()
    client.commands.clear()

    controller = MotionSettingsMixin()
    controller.axis_client = client
    controller._scan_repeat_pending = True
    new = {"ANTENNA": {**old["ANTENNA"], "az_speed_far_tracking": 401}}
    assert not tracker.stage_runtime_settings(new, lambda: not controller._motion_settings_blocked())
    tracker.step()
    assert tracker.settings == old
    assert ("set_az_speed", 401) not in client.commands

    controller._scan_repeat_pending = False
    client.tracking_permission_allowed = False
    tracker.step()
    assert tracker.settings == old
    tracker.stop()
    client.tracking_permission_allowed = True
    tracker.step()
    assert tracker.settings == old
    assert ("set_az_speed", 401) not in client.commands
    assert tracker.configure_while_idle(new)
    assert tracker.stage_runtime_settings(new, lambda: True)


def test_superseding_settings_cancels_a_tracking_update_before_gui_acknowledgement():
    old = _tracking_settings()
    client = AxisDriverClient()
    tracker = Tracker(client, settings=old, thread_manager=None, tracked_object=_tracked_object())
    new = {"ANTENNA": {**old["ANTENNA"], "az_speed_far_tracking": 425}}
    assert not tracker.stage_runtime_settings(new, lambda: True)
    tracker.step()
    assert tracker.settings == new
    tracker.cancel_runtime_settings()
    assert tracker.settings == old
    assert tracker.stage_runtime_settings(old, lambda: True)


def test_mechanical_settings_wait_for_idle_with_no_motion_command():
    controller = MotionSettingsMixin()
    client = AxisDriverClient()
    client.is_connected = lambda: True
    controller.axis_client = client
    controller.preview_axes_stationary = lambda: True
    offsets = []
    client.set_position_offsets = offsets.append
    new = {"ANTENNA": {"az_position_offset": 1.0, "el_position_offset": -2.0}}
    fields = frozenset({("ANTENNA", "az_position_offset"), ("ANTENNA", "el_position_offset")})

    controller._scan_current_stage = "paused"
    assert not controller.apply_motion_configuration(new, fields)
    controller._scan_current_stage = "completed"
    controller._scan_repeat_pending = True
    assert not controller.apply_motion_configuration(new, fields)
    controller._scan_repeat_pending = False
    client.antenna.endstop_el = 3
    assert not controller.apply_motion_configuration(new, fields)
    assert not offsets

    client.antenna.endstop_el = 0
    assert controller.apply_motion_configuration(new, fields)
    assert offsets == [(1.0, -2.0)]
    assert not client.commands


def test_idle_performance_and_diagnostic_settings_change_without_movement():
    client = AxisDriverClient()
    old = {
        **_tracking_settings(), "PERFORMANCE": {
            "cpu_optimized": True, "min_move_duration": 0.4, "move_refresh_interval": 2.0,
        },
    }
    tracker = Tracker(client, settings=old, thread_manager=None)
    tracker._refresh_runtime_tuning()
    assert tracker.get_loop_interval() == pytest.approx(0.4)
    assert tracker._move_refresh_interval == pytest.approx(2.0)
    assert not tracker.diagnostics_enabled

    new = {
        **old, "PERFORMANCE": {**old["PERFORMANCE"], "cpu_optimized": False},
        "TRACKING_DIAGNOSTICS": {"enabled": True, "log_to_csv": False},
    }
    controller = MotionSettingsMixin()
    controller.tracker = tracker
    assert controller.apply_motion_configuration(
        new, {("PERFORMANCE", "cpu_optimized"), ("TRACKING_DIAGNOSTICS", "enabled")},
    )
    tracker._refresh_runtime_tuning()
    assert tracker.get_loop_interval() == pytest.approx(0.1)
    assert tracker._move_refresh_interval == pytest.approx(1.0)
    assert tracker.diagnostics_enabled
    assert not client.commands


def test_automatic_tracking_horizon_rule_allows_zero_but_not_negative():
    assert automatic_tracking_elevation_allowed(0.0)
    assert automatic_tracking_elevation_allowed(0.01)
    assert not automatic_tracking_elevation_allowed(-0.01)


def test_tracker_suspends_negative_elevation_without_repeated_stop_commands():
    client = AxisDriverClient()
    tracked = _tracked_object()
    tracked.el_set = -0.35
    tracker = Tracker(client, settings=_tracking_settings(), thread_manager=DummyThreadManager(), tracked_object=tracked)
    tracker._stop_motors = lambda force=False: client.commands.append("below_horizon_stop") or {"AZ": [], "EL": []}

    tracker.step()
    tracker.step()

    assert client.commands == ["below_horizon_stop"]
    assert tracker._below_horizon_active is True


def test_tracker_axis_driver_stale_telemetry_safety_stop():
    client = AxisDriverClient()
    client.antenna.last_update_monotonic = time.monotonic() - 2.0
    client.axis_status["azimuth"] = "CW"
    client.axis_status["elevation"] = "UP"
    tracker = Tracker(client, settings={}, thread_manager=DummyThreadManager(), tracked_object=_tracked_object())
    tracker._last_az_cmd = "CW"
    tracker._last_el_cmd = "UP"
    tracker._stop_motors = lambda force=False: client.commands.append("stale_stop") or {"AZ": [], "EL": []}

    tracker.step()

    assert "stale_stop" in client.commands


def test_tracker_axis_driver_tolerates_short_position_poll_delay_while_moving():
    client = AxisDriverClient()
    client.antenna.last_update_monotonic = time.monotonic() - 0.6
    client.axis_status["azimuth"] = "CW"
    client.axis_status["elevation"] = "UP"
    tracker = Tracker(client, settings=_tracking_settings(), thread_manager=DummyThreadManager(), tracked_object=_tracked_object())
    tracker._kickstart_pending = False
    tracker._must_apply_speeds = False
    tracker._last_az_cmd = "CW"
    tracker._last_el_cmd = "UP"
    tracker._stop_motors = lambda force=False: client.commands.append("stale_stop") or {"AZ": [], "EL": []}

    tracker.step()

    assert "stale_stop" not in client.commands


def test_tracker_axis_driver_inactive_configured_endstop_does_not_stop_axis():
    client = AxisDriverClient()
    client.antenna.endstop_az = 1
    tracked = _tracked_object()
    tracked.az_set = 30.0
    tracker = Tracker(client, settings={}, thread_manager=DummyThreadManager(), tracked_object=tracked)
    tracker._kickstart_pending = False
    tracker._must_apply_speeds = False

    tracker.step()

    assert "stop_az" not in client.commands
    assert "move_cw" in client.commands


def test_tracker_axis_driver_active_endstop_stops_affected_axis():
    client = AxisDriverClient()
    client.antenna.endstop_az = 2
    client.axis_status["azimuth"] = "CW"
    tracked = _tracked_object()
    tracked.az_set = 30.0
    tracker = Tracker(client, settings={}, thread_manager=DummyThreadManager(), tracked_object=tracked)
    tracker._kickstart_pending = False
    tracker._must_apply_speeds = False
    tracker._last_az_cmd = "CW"

    tracker.step()

    assert "stop_az" in client.commands
    assert "move_cw" not in client.commands


def test_tracker_recovery_stops_only_other_axis_and_does_not_restart_after_clear():
    client = AxisDriverClient()
    client.antenna.endstop_az = 3
    client.antenna.endstop_el = 2
    tracker = Tracker(client, settings=_tracking_settings(), thread_manager=None, tracked_object=_tracked_object())

    tracker.step()
    tracker.step()
    client.antenna.endstop_az = 1
    client.antenna.endstop_el = 1
    tracker.step()
    assert client.commands == ["stop_el"]

    client.antenna.endstop_az = 3
    tracker.stop()
    assert client.commands[-2:] == ["stop_az", "stop_el"]


def test_tracker_recovery_seen_after_first_speed_prevents_remaining_auto_commands():
    client = AxisDriverClient()
    set_az_speed = client.set_az_speed
    confirmed = []
    client.backend = SimpleNamespace(get_forced_return_axes=lambda: tuple(confirmed))

    def change_during_speed(speed):
        confirmed.append("EL")
        return set_az_speed(speed)

    client.set_az_speed = change_during_speed
    tracker = Tracker(client, settings=_tracking_settings(), thread_manager=None, tracked_object=_tracked_object())
    tracker.step()
    tracker.step()

    names = [command[0] if isinstance(command, tuple) else command for command in client.commands]
    assert names[names.index("set_az_speed"):] == ["set_az_speed", "stop_az"]


def test_tracker_confirmed_full_turn_limits_prevent_wrapping_over_physical_endpoint():
    client = AxisDriverClient()
    client.antenna.az = client.antenna.az_uncorrected = 350.0
    client.antenna.el_uncorrected = 20.0
    envelope = MotionEnvelope(0.0, 360.0, el_min_deg=5.0, el_max_deg=40.0)
    client.get_effective_axis_limits = lambda _settings: (PreviewLimits(), envelope, "axis")
    target = _tracked_object()
    target.az_set = 5.0
    tracker = Tracker(client, settings=_tracking_settings(), thread_manager=None, tracked_object=target)
    tracker.step()

    assert "move_ccw" in client.commands
    assert "move_cw" not in client.commands
    client.commands.clear()
    target.el_set = 41.0
    tracker.step()
    assert client.commands == ["stop_az", "stop_el"]


def test_tracker_stop_waits_for_an_in_flight_command_and_discards_the_rest_of_the_step():
    client = AxisDriverClient()
    speed_command_started = Event()
    return_speed_command = Event()
    set_az_speed = client.set_az_speed

    def delayed_set_az_speed(speed):
        result = set_az_speed(speed)
        speed_command_started.set()
        assert return_speed_command.wait(2)
        return result

    client.set_az_speed = delayed_set_az_speed
    thread_manager = DummyThreadManager()
    thread_manager.tracking_manager = RecordingTrackingManager(thread_manager)
    tracked = _tracked_object()
    tracked.az_set = 30.0
    tracker = Tracker(client, settings={}, thread_manager=thread_manager, tracked_object=tracked)
    tracker.start()
    tracker._kickstart_pending = False
    tracker._must_apply_speeds = False

    with ThreadPoolExecutor(max_workers=2) as pool:
        step = pool.submit(tracker.step)
        try:
            assert speed_command_started.wait(2)
            stopping = pool.submit(tracker.stop)
            assert thread_manager.tracking_manager.unregistered.wait(2)
        finally:
            return_speed_command.set()
        step.result(timeout=2)
        stopping.result(timeout=2)

    assert client.commands == [("set_az_speed", 500.0), "stop_az", "stop_el"]


@pytest.mark.parametrize("absolute_targets", [False, True])
def test_tracker_discards_a_delayed_step_across_stop_and_restart(absolute_targets):
    client = AxisDriverClient()
    step_waiting = Event()
    resume_step = Event()

    def supports_absolute_targets():
        step_waiting.set()
        assert resume_step.wait(2)
        return absolute_targets

    client.supports_absolute_targets = supports_absolute_targets
    client.set_target_position = lambda azimuth, elevation: client.commands.append(
        ("set_target_position", azimuth, elevation)
    )
    thread_manager = DummyThreadManager()
    thread_manager.tracking_manager = RecordingTrackingManager(thread_manager)
    tracked = _tracked_object()
    tracked.az_set = 30.0
    tracker = Tracker(client, settings={}, thread_manager=thread_manager, tracked_object=tracked)
    tracker.start()

    with ThreadPoolExecutor(max_workers=1) as pool:
        previous_step = pool.submit(tracker.step)
        try:
            assert step_waiting.wait(2)
            tracker.stop()
            tracker.start()
        finally:
            resume_step.set()
        previous_step.result(timeout=2)

    assert client.commands == ["stop_az", "stop_el"]
    client.antenna.last_update_monotonic = time.monotonic()
    tracker.step()
    expected_move = ("set_target_position", 30.0, 30.0) if absolute_targets else "move_cw"
    assert expected_move in client.commands


def test_tracker_attempts_both_stops_before_waiting_for_legacy_worker():
    client = AxisDriverClient()
    stop_az = client.stop_az

    def failing_stop_az():
        stop_az()
        raise TimeoutError("STOP AZ acknowledgement timed out")

    client.stop_az = failing_stop_az
    thread_manager = DummyThreadManager()
    thread_manager.stop_thread = lambda name: client.commands.append(("stop_thread", name))
    tracker = Tracker(client, settings={}, thread_manager=thread_manager, tracked_object=_tracked_object())

    tracker.stop()

    assert client.commands == ["stop_az", "stop_el", ("stop_thread", "TrackingLoop")]


def test_tracker_journals_stop_failure_and_ack_without_enabling_csv():
    client = AxisDriverClient()
    client.backend_name = "AxisDriver"
    stop_az = client.stop_az

    def failing_stop_az():
        stop_az()
        raise TimeoutError("connection details are not part of journal data")

    client.stop_az = failing_stop_az
    events = []
    telemetry = SimpleNamespace(publish=lambda *event, **timing: events.append((event, timing)))
    thread_manager = DummyThreadManager()
    thread_manager.tracking_manager = RecordingTrackingManager(thread_manager)
    tracker = Tracker(client, settings={}, thread_manager=thread_manager, telemetry=telemetry)

    tracker.stop()

    assert client.commands == ["stop_az", "stop_el"]
    assert not tracker.diagnostics_enabled
    assert [event[:2] for event, _ in events] == [("motion_command", "tracker")] * 2
    assert [event[2]["backend"] for event, _ in events] == ["AxisDriver", "AxisDriver"]
    assert [event[2]["command"] for event, _ in events] == ["stop_az", "stop_el"]
    assert [event[2]["result"] for event, _ in events] == [None, 10]
    assert [event[2]["error_type"] for event, _ in events] == ["TimeoutError", None]
    assert [timing["valid"] for _, timing in events] == [False, True]
    assert all(
        timing["measured_monotonic"] >= event[2]["started_monotonic_s"]
        for event, timing in events
    )
    assert "connection details" not in repr(events)


def test_tracker_stops_both_axes_if_the_journal_raises():
    client = AxisDriverClient()

    def unavailable_journal(*_args, **_kwargs):
        raise OSError("journal unavailable")

    thread_manager = DummyThreadManager()
    thread_manager.tracking_manager = RecordingTrackingManager(thread_manager)
    tracker = Tracker(
        client, settings={}, thread_manager=thread_manager,
        telemetry=SimpleNamespace(publish=unavailable_journal),
    )

    tracker.stop()

    assert client.commands == ["stop_az", "stop_el"]


def test_tracker_discards_moves_when_permission_is_withdrawn_mid_step():
    client = AxisDriverClient()
    set_az_speed = client.set_az_speed

    def set_speed_and_inhibit_tracking(speed):
        result = set_az_speed(speed)
        client.tracking_permission_allowed = False
        return result

    client.set_az_speed = set_speed_and_inhibit_tracking
    tracked = _tracked_object()
    tracked.az_set = 30.0
    tracker = Tracker(client, settings={}, thread_manager=DummyThreadManager(), tracked_object=tracked)
    tracker._kickstart_pending = False
    tracker._must_apply_speeds = False

    tracker.step()

    assert client.commands == [("set_az_speed", 500.0)]


def test_tracker_reapplies_far_speed_when_internal_rate_bucket_changes_from_close():
    client = AxisDriverClient()
    client.antenna.az = 0.0
    client.antenna.el = 0.0
    client.antenna.az_setrate = 500.0
    client.antenna.el_setrate = 500.0
    tracked = TrackedObject()
    tracked.az_set = 20.0
    tracked.el_set = 20.0
    tracker = Tracker(client, settings=_tracking_settings(), thread_manager=DummyThreadManager(), tracked_object=tracked)
    tracker._kickstart_pending = False
    tracker._must_apply_speeds = False
    tracker._last_az_speed_requested = 10.0
    tracker._last_el_speed_requested = 10.0

    tracker.step()

    assert ("set_az_speed", 500.0) in client.commands
    assert ("set_el_speed", 500.0) in client.commands


def test_tracker_reapplies_far_speed_after_large_target_jump_even_when_rate_cached():
    client = AxisDriverClient()
    client.antenna.az = 0.0
    client.antenna.el = 0.0
    client.antenna.az_setrate = 500.0
    client.antenna.el_setrate = 500.0
    tracked = TrackedObject()
    tracked.az_set = 20.0
    tracked.el_set = 20.0
    tracker = Tracker(client, settings=_tracking_settings(), thread_manager=DummyThreadManager(), tracked_object=tracked)
    tracker._kickstart_pending = False
    tracker._must_apply_speeds = False
    tracker._last_az_speed_requested = 500.0
    tracker._last_el_speed_requested = 500.0
    tracker._last_rate_target = (0.0, 0.0)

    tracker.step()

    assert ("set_az_speed", 500.0) in client.commands
    assert ("set_el_speed", 500.0) in client.commands


def test_tracker_does_not_rewrite_speed_for_axis_already_on_target():
    client = AxisDriverClient()
    client.antenna.az = 50.0
    client.antenna.el = 0.0
    tracked = TrackedObject()
    tracked.az_set = 50.01
    tracked.el_set = 20.0
    tracker = Tracker(client, settings=_tracking_settings(), thread_manager=DummyThreadManager(), tracked_object=tracked)
    tracker._kickstart_pending = False
    tracker._must_apply_speeds = False

    tracker.step()

    assert not any(command[0] == "set_az_speed" for command in client.commands if isinstance(command, tuple))
    assert ("set_el_speed", 500.0) in client.commands


def test_tracker_uses_axis_specific_approach_thresholds():
    client = AxisDriverClient()
    client.antenna.az = 0.0
    client.antenna.el = 0.0
    tracked = TrackedObject()
    tracked.az_set = 20.0
    tracked.el_set = 20.0
    settings = _tracking_settings()
    settings["ANTENNA"]["az_approach_error_threshold"] = 10
    settings["ANTENNA"]["el_approach_error_threshold"] = 30
    settings["ANTENNA"]["az_close_error_threshold"] = 2
    settings["ANTENNA"]["el_close_error_threshold"] = 2
    tracker = Tracker(client, settings=settings, thread_manager=DummyThreadManager(), tracked_object=tracked)
    tracker._kickstart_pending = False
    tracker._must_apply_speeds = False

    tracker.step()

    assert ("set_az_speed", 500.0) in client.commands
    assert ("set_el_speed", 100.0) in client.commands
