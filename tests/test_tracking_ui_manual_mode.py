from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from antrack.core.replay import ReplaySnapshot
from antrack.core.telemetry import TelemetryJournal, iter_session
from antrack.gui import tracking_ui
from antrack.gui.connection_ui import ConnectionUiMixin
from antrack.gui.replay_ui import replay_view
from antrack.gui.tracking_ui import TrackingUiMixin
from antrack.tracking.tracking import TrackedObject


class WidgetStub:
    def __init__(self):
        self.enabled = None
        self.value = ""

    def setEnabled(self, enabled):
        self.enabled = bool(enabled)

    def setText(self, value):
        self.value = str(value)

    def text(self):
        return self.value

    def setStyleSheet(self, value):
        self.style = str(value)

    def setToolTip(self, value):
        self.tooltip = str(value)


class GaugeStub:
    def set_angle(self, value):
        self.angle = value

    def set_setpoint(self, value):
        self.setpoint = value

    def set_error(self, value):
        self.error = value

    def set_scan_readout(self, readout):
        self.scan_readout = readout


class TrackingUiStub(TrackingUiMixin):
    def __init__(self):
        self._manual_jog_state = {"az": None, "el": None}
        self._manual_recovery_axes = set()
        self.lineEdit_azimuth_goto_rate = WidgetStub()
        self.lineEdit_elevation_goto_rate = WidgetStub()
        self.pushButton_antenna_manual_left = WidgetStub()
        self.pushButton_antenna_manual_right = WidgetStub()
        self.pushButton_antenna_manual_up = WidgetStub()
        self.pushButton_antenna_manual_bottom = WidgetStub()

    def _stop_manual_jog(self, axis):
        self._manual_jog_state[axis] = None


def test_status_refresh_before_manual_controls_are_initialized():
    ui = TrackingUiStub()
    del ui._manual_jog_state
    del ui._manual_recovery_axes

    ui._refresh_manual_jog_buttons()

    assert not ui.pushButton_antenna_manual_left.enabled
    assert not ui.pushButton_antenna_manual_right.enabled
    assert not ui.pushButton_antenna_manual_up.enabled
    assert not ui.pushButton_antenna_manual_bottom.enabled


def test_manual_mode_enables_controls_and_sets_default_rates():
    ui = TrackingUiStub()

    ui._set_manual_control_mode(True)

    assert ui._manual_control_mode is True
    assert ui.lineEdit_azimuth_goto_rate.value == "150"
    assert ui.lineEdit_elevation_goto_rate.value == "150"
    assert ui.pushButton_antenna_manual_left.enabled is True
    assert ui.pushButton_antenna_manual_up.enabled is True


def test_manual_mode_uses_axis_rates_from_settings():
    ui = TrackingUiStub()
    ui.settings = {
        "ANTENNA": {
            "az_speed_manual": 125,
            "el_speed_manual": 80,
        }
    }

    ui._set_manual_control_mode(True)

    assert ui.lineEdit_azimuth_goto_rate.value == "125"
    assert ui.lineEdit_elevation_goto_rate.value == "80"


def test_auto_mode_disables_manual_controls():
    ui = TrackingUiStub()

    ui._set_manual_control_mode(False)

    assert ui._manual_control_mode is False
    assert ui.lineEdit_azimuth_goto_rate.enabled is False
    assert ui.lineEdit_elevation_goto_rate.enabled is False
    assert ui.pushButton_antenna_manual_right.enabled is False
    assert ui.pushButton_antenna_manual_bottom.enabled is False


def test_manual_buttons_allow_only_retreat_until_endstop_is_clear(monkeypatch):
    import os

    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QApplication, QPushButton

    if "QT_QPA_PLATFORM" not in os.environ:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])

    class JogUi(TrackingUiStub):
        _stop_manual_jog = TrackingUiMixin._stop_manual_jog

    ui = JogUi()
    ui.pushButton_antenna_manual_left = ccw = QPushButton("CCW")
    ui.pushButton_antenna_manual_right = cw = QPushButton("CW")
    ui.pushButton_antenna_manual_up = QPushButton("Up")
    ui.pushButton_antenna_manual_bottom = QPushButton("Down")
    events = []
    blocked_direction = None
    ui.has_connection = lambda: True

    def block_reason(axis, direction):
        return "Endstop" if axis == "az" and direction == blocked_direction else None

    ui.axis_client = SimpleNamespace(
        manual_jog_block_reason=block_reason,
        manual_jog_async=lambda *args: events.append(args),
        stop_manual_axis_async=lambda axis: events.append(("stop", axis)),
    )
    ui.setup_manual_antenna_controls()

    QTest.mousePress(cw, Qt.LeftButton)
    blocked_direction = "CW"
    ui._refresh_manual_jog_buttons()
    assert not cw.isEnabled() and ccw.isEnabled()
    QTest.mouseRelease(cw, Qt.LeftButton)
    ui._start_manual_jog("az", "CW")
    QTest.mousePress(ccw, Qt.LeftButton)
    QTest.mouseRelease(ccw, Qt.LeftButton)
    assert events == [("az", "CW", 150.0), ("stop", "az"), ("az", "CCW", 150.0), ("stop", "az")]

    blocked_direction = None
    ui._refresh_manual_jog_buttons()
    assert cw.isEnabled() and ccw.isEnabled()
    app.processEvents()


@pytest.mark.parametrize(("axis", "angle", "approach", "blocked", "retreat"), [
    ("az", 326.0, 1, "CW", "CCW"),
    ("az", 351.0, 0, "CCW", "CW"),
    ("el", 91.0, 1, "UP", "DOWN"),
    ("el", -3.0, 0, "DOWN", "UP"),
])
def test_manual_buttons_keep_only_retreat_active_when_axis_reports_forced_return(
    monkeypatch, axis, angle, approach, blocked, retreat,
):
    import asyncio
    import logging
    import os
    from concurrent.futures import Future

    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QApplication, QPushButton
    from test_axis_driver_backend_fake_serial import (
        _backend_and_serial_with_responses,
        _fc03_block_response,
        _fc03_response,
        _fc16_response,
        _stopped_driver_responses,
    )

    from antrack.core.antenna.controller_qt import AntennaControllerQt
    from antrack.core.axis.axis_driver_constants import (
        CCW_LIMIT_REGISTER, COMMAND_REGISTER, CW_LIMIT_REGISTER, ENDSTOP_REGISTER,
        MOTION_CCW, MOTION_CW, MOTION_DIRECTION_REGISTER, MOTION_STATE_REGISTER,
        MOTION_STOP, MOTOR_ALARM_REGISTER, RAW_POSITION_REGISTER,
    )
    from antrack.core.axis.modbus_rtu import build_fc03_request, build_fc06_request, build_fc16_request

    class ImmediateThreadManager:
        def run_coro(self, _loop, coro_factory, **_kwargs):
            return asyncio.run(coro_factory())

        def submit_coro(self, loop, coro_factory):
            future = Future()
            try:
                future.set_result(self.run_coro(loop, coro_factory))
            except Exception as exc:
                future.set_exception(exc)
            return future

    if "QT_QPA_PLATFORM" not in os.environ:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    slave = 10 if axis == "az" else 20
    responses = _stopped_driver_responses()
    position = round(angle * 65535 / 360) & 0xFFFF
    cw_limit, ccw_limit = (32500, -800) if axis == "az" else (9000, -250)
    for register, value in ((CW_LIMIT_REGISTER, cw_limit), (CCW_LIMIT_REGISTER, ccw_limit & 0xFFFF)):
        responses[build_fc03_request(slave, register, 1)] = _fc03_response(slave, value)

    def report_axis(endstop, direction, motion=MOTION_STOP, alarm=0):
        for register, value in (
            (MOTION_STATE_REGISTER, motion), (MOTION_DIRECTION_REGISTER, direction),
            (RAW_POSITION_REGISTER, position), (ENDSTOP_REGISTER, endstop), (MOTOR_ALARM_REGISTER, alarm),
        ):
            responses[build_fc03_request(slave, register, 1)] = _fc03_response(slave, value)
        responses[build_fc03_request(slave, MOTION_STATE_REGISTER, 7)] = _fc03_block_response(
            slave, [motion, direction, position, endstop, 150, 2, alarm],
        )

    move = build_fc16_request(slave, COMMAND_REGISTER, [MOTION_CCW if approach else MOTION_CW, 150])
    responses[move] = _fc16_response(slave, COMMAND_REGISTER, 2)
    stop = build_fc06_request(slave, COMMAND_REGISTER, MOTION_STOP)
    backend, serial = _backend_and_serial_with_responses(responses)
    backend.config.stop_reinforce_enabled = False
    report_axis(1, approach)
    controller = AntennaControllerQt(backend, thread_manager=ImmediateThreadManager())
    assert controller.connect()

    ui = TrackingUiStub()
    ui._stop_manual_jog = lambda selected_axis: TrackingUiMixin._stop_manual_jog(ui, selected_axis)
    ui.axis_client = controller
    ui.logger = logging.getLogger(__name__)
    ui.has_connection = controller.is_connected
    buttons = {direction: QPushButton(direction) for direction in ("CW", "CCW", "UP", "DOWN")}
    ui.pushButton_antenna_manual_left = buttons["CCW"]
    ui.pushButton_antenna_manual_right = buttons["CW"]
    ui.pushButton_antenna_manual_up = buttons["UP"]
    ui.pushButton_antenna_manual_bottom = buttons["DOWN"]
    ui.setup_manual_antenna_controls()
    controller.status_updated.connect(lambda _status: ui._refresh_manual_jog_buttons())
    report_axis(2, approach)
    controller.get_status()
    assert {direction for direction, button in buttons.items() if not button.isEnabled()} == {blocked}

    report_axis(3, 1 - approach)
    controller.get_status()
    assert {direction for direction, button in buttons.items() if not button.isEnabled()} == {blocked}
    serial.writes.clear()
    QTest.mouseClick(buttons[blocked], Qt.LeftButton)
    assert not serial.writes

    report_axis(3, 1 - approach, motion=30)
    QTest.mousePress(buttons[retreat], Qt.LeftButton)
    assert move in serial.writes
    assert stop not in serial.writes
    report_axis(3, 1 - approach, alarm=int(blocked == "CW"))
    if blocked == "CW":
        controller.get_status()
        assert not buttons[retreat].isEnabled()
        assert stop in serial.writes  # The GUI stops a manual retreat if it loses eligibility mid-jog.
    QTest.mouseRelease(buttons[retreat], Qt.LeftButton)
    assert serial.writes.count(stop) == 1

    report_axis(1, 1 - approach)
    controller.get_status()
    assert all(button.isEnabled() for button in buttons.values())
    app.processEvents()


def test_emergency_stop_stops_controllers_and_both_antenna_axes():
    ui = TrackingUiStub()
    ui._auto_restart_tracking = True
    motion_events = []
    ui.scan_session = SimpleNamespace(is_running=lambda: True)
    ui._stop_scan_session = lambda: motion_events.append("scan stop")
    ui.tracker = SimpleNamespace(stop=lambda: motion_events.append("tracker stop"))
    ui.positioner = SimpleNamespace(stop=lambda: motion_events.append("positioner stop"))
    ui.axis_client = SimpleNamespace(emergency_stop_async=lambda: motion_events.append("axis stop"))
    ui.logger = type("Logger", (), {"error": lambda self, message: None})()
    ui.stop_tracking_ui_timer = lambda: setattr(ui, "timer_stopped", True)
    ui._ui_show_tracking_stopped = lambda: setattr(ui, "stopped_ui_shown", True)

    ui.on_emergency_stop_clicked()

    assert ui._auto_restart_tracking is False
    assert motion_events == ["scan stop", "tracker stop", "positioner stop", "axis stop"]
    assert ui.timer_stopped is True
    assert ui.stopped_ui_shown is True


@pytest.mark.parametrize("command", ["goto", "park"])
def test_valid_manual_fixed_move_cancels_scan_before_scheduling_motion(monkeypatch, command):
    ui = TrackingUiStub()
    events = []
    ui._manual_control_mode = True
    ui.has_connection = lambda: True
    ui.scan_session = SimpleNamespace(is_running=lambda: True)
    ui._stop_scan_session = lambda: events.append("scan stop")
    ui.ephem = SimpleNamespace(stop_object=lambda _name: events.append("ephemeris stop"))
    ui._mark_fixed_target = lambda *_args: None
    ui._apply_manual_setpoints = lambda az, el: events.append((az, el))
    ui._clear_selected_target_details = lambda: None
    ui.status_bar = SimpleNamespace(showMessage=lambda *_args: None)
    invalid = lambda *_args: events.append("invalid input")
    monkeypatch.setattr(tracking_ui, "QMessageBox", SimpleNamespace(information=invalid, warning=invalid))
    monkeypatch.setattr(tracking_ui, "QTimer", SimpleNamespace(singleShot=lambda *_args: events.append("start timer")))

    if command == "goto":
        ui.lineEdit_azimuth_goto_pos = WidgetStub()
        ui.lineEdit_elevation_goto_pos = WidgetStub()
        ui.lineEdit_elevation_goto_pos.setText("20")
        set_azimuth = ui.lineEdit_azimuth_goto_pos.setText
        submit = ui.on_manual_goto_clicked
    else:
        ui.settings = {"ANTENNA": {"PARK_EL": 20}}

        def set_azimuth(value):
            ui.settings["ANTENNA"]["PARK_AZ"] = value

        submit = ui.on_park_button_clicked

    set_azimuth("nan")
    submit()
    assert events == ["invalid input"]
    events.clear()

    set_azimuth("100")
    submit()
    assert events == ["scan stop", "ephemeris stop", (100.0, 20.0), "start timer"]


def test_valid_jog_cancels_scan_before_issuing_motion(monkeypatch):
    ui = TrackingUiStub()
    events = []
    ui._manual_control_mode = True
    ui.has_connection = lambda: True
    ui.scan_session = SimpleNamespace(is_running=lambda: True)
    ui._stop_scan_session = lambda: events.append("scan stop")
    ui.axis_client = SimpleNamespace(manual_jog_async=lambda *args: events.append(args))
    monkeypatch.setattr(
        tracking_ui, "QMessageBox", SimpleNamespace(information=lambda *_args: events.append("invalid rate")),
    )

    ui.lineEdit_azimuth_goto_rate.setText("inf")
    ui._start_manual_jog("az", "cw")
    assert events == ["invalid rate"]
    events.clear()

    ui.lineEdit_azimuth_goto_rate.setText("120")
    ui._start_manual_jog("az", "cw")
    assert events == ["scan stop", ("az", "cw", 120.0)]


def test_ensure_positioner_replaces_controller_bound_to_previous_connection():
    ui = TrackingUiStub()
    old_client = object()
    new_client = object()
    old_positioner = type(
        "OldPositioner",
        (),
        {
            "axis_client_qt": old_client,
            "stop": lambda self: setattr(self, "stopped", True),
        },
    )()
    ui.positioner = old_positioner
    ui.axis_client = new_client
    ui.settings = {}
    ui.thread_manager = object()
    ui.tracked_object = object()
    ui.logger = type("Logger", (), {"error": lambda self, message: None})()

    assert ui._ensure_positioner() is True

    assert old_positioner.stopped is True
    assert ui.positioner is not old_positioner
    assert ui.positioner.axis_client_qt is new_client


def test_stopped_tracking_still_displays_selected_target_setpoints_and_errors():
    ui = TrackingUiStub()
    ui._manual_control_mode = False
    ui._manual_setpoint_mode = False
    ui._positioning_motion_expected = False
    ui.telemetry_ready = False
    motion = SimpleNamespace(running=True, stop_calls=0)
    motion_events = []

    def stop():
        motion.stop_calls += 1
        motion.running = False
        motion_events.append("tracker stop")

    ui.tracker = SimpleNamespace(is_running=lambda: motion.running, stop=stop)
    ui.scan_session = SimpleNamespace(is_running=lambda: True)
    ui._scan_active_center_mode = "tracking_relative"
    ui._stop_scan_session = lambda: motion_events.append("scan stop")
    ui.positioner = None
    ui.tracked_object = type("Target", (), {"az_set": 125.0, "el_set": 35.0})()
    antenna = type("Antenna", (), {"az": 123.5, "el": 36.0})()
    ui.axis_client = type("AxisClient", (), {"antenna": antenna})()
    ui.settings = {"ANTENNA": {"az_error_threshold": 0.05, "el_error_threshold": 0.05}}
    ui.logger = SimpleNamespace(info=lambda *args: None)
    ui.label_antenna_status = WidgetStub()
    ui.label_antenna_az_set_deg = WidgetStub()
    ui.label_antenna_el_set_deg = WidgetStub()
    ui.label_antenna_az_error = WidgetStub()
    ui.label_antenna_el_error = WidgetStub()
    ui.pushButton_antenna_track = WidgetStub()
    ui.g1 = GaugeStub()
    ui.g2 = GaugeStub()
    ui.stop_tracking_ui_timer = lambda: None
    ui.ui_update_tracked_display = lambda payload: None

    ui._update_tracking_ui()

    assert ui.pushButton_antenna_track.value == "Stop Tracking"
    assert ui.g1.setpoint == 125.0
    assert ui.g2.setpoint == 35.0
    assert ui.g1.error == -1.5
    assert ui.g2.error == 1.0

    ui._stop_tracking_loop_from_ui()
    ui._on_pose_updated("primary", {"az": 130.0, "el": 38.0})

    assert motion_events == ["scan stop", "tracker stop"]
    assert motion.stop_calls == 1
    assert not motion.running
    assert ui.pushButton_antenna_track.value == "Start Tracking"
    assert ui._manual_control_mode
    assert ui.g1.setpoint == 130.0
    assert ui.g2.setpoint == 38.0
    assert ui.g1.error == -6.5
    assert ui.g2.error == -2.0


def test_scan_gauges_separate_target_error_from_command_residual_and_replay_it(tmp_path):
    ui = TrackingUiStub()
    ui.settings = {}
    ui.logger = SimpleNamespace(error=pytest.fail)
    ui.g1, ui.g2 = GaugeStub(), GaugeStub()
    ui.label_antenna_az_set_deg = WidgetStub()
    ui.label_antenna_el_set_deg = WidgetStub()
    ui.tracker = SimpleNamespace(is_running=lambda: True)
    scan = SimpleNamespace(running=True)
    ui.scan_session = SimpleNamespace(is_running=lambda: scan.running)
    ui._scan_active_config = {"center_mode": "tracking_relative"}
    ui.tracked_object = TrackedObject()
    ui.tracked_object.az_theoretical_deg = 359.6
    ui.tracked_object.el_theoretical_deg = 35.0
    ui.set_scan_probe_offset(1.3, -0.3)

    journal = TelemetryJournal(tmp_path)
    ui.telemetry = journal
    try:
        journal.publish("target", "ephemeris", {"az": 359.6, "el": 35.0})
        journal.publish("antenna", "fake", {"az": 0.93, "el": 34.66})
        journal.publish("scan_state", "scan", {"state": "running"})
        ui._update_tracking_ui()

        assert ui.tracked_object.az_set == pytest.approx(360.9)
        assert ui.label_antenna_az_set_deg.text() == "359.60°"
        assert ui.g1.scan_readout.actual_deg == pytest.approx(0.93)
        assert ui.g1.scan_readout.offset_deg == pytest.approx(1.3)
        assert ui.g1.scan_readout.error_deg == pytest.approx(1.33)
        assert ui.g1.scan_readout.residual_deg == pytest.approx(0.03)
        assert ui.g2.scan_readout.error_deg == pytest.approx(-0.34)
        assert ui.g2.scan_readout.residual_deg == pytest.approx(-0.04)

        kinds = ("target", "tracking", "antenna", "scan_state")
        recorded = replay_view(ReplaySnapshot(0, journal.latest_many(*kinds)))
        assert recorded.scan_az == ui.g1.scan_readout
        assert recorded.scan_el == ui.g2.scan_readout
        journal.publish("antenna", "fake", {"az": 0.95, "el": 34.67})
        recorded = replay_view(ReplaySnapshot(0, journal.latest_many(*kinds)))
        assert recorded.scan_az.actual_deg == 0.95
        assert recorded.scan_az.error_deg is None
        assert recorded.scan_az.residual_deg is None

        scan.running = False
        ui.clear_scan_probe_offset()
        ui._update_tracking_ui()
        assert ui.g1.scan_readout is None and ui.g2.scan_readout is None
        assert "scan_pointing" not in journal.latest("tracking").payload
    finally:
        journal.close()


def test_spacecraft_target_distance_display_and_model_clear_when_range_disappears():
    ui = TrackingUiStub()
    ui.tracked_object = TrackedObject()
    ui.telemetry_ready = False
    ui.label_object_distance_km = WidgetStub()
    ui.distance_label = WidgetStub()
    ui.target_dist_au_label = WidgetStub()
    ui.label_object_distance_au = WidgetStub()
    ui._update_tracking_ui = lambda: None
    fields = {
        "name": "Voyager 1",
        "object_type": "Spacecraft",
        "dist_km": 24982493121.0,
        "dist_au": 167.0,
    }

    assert ui.tracked_object.distance_km is None
    assert ui.tracked_object.distance_au is None
    ui._on_pose_updated("primary", fields)
    assert ui.tracked_object.distance_km == fields["dist_km"]
    assert ui.tracked_object.distance_au == fields["dist_au"]
    assert ui.label_object_distance_km.value == "24 982 493 121"
    assert ui.distance_label.value == "Distance: 24 982 493 121 km"
    assert ui.target_dist_au_label.value == ui.label_object_distance_au.value == "167.000"
    assert "Geocentric" in ui.target_dist_au_label.tooltip

    ui._on_pose_updated("primary", {**fields, "dist_km": None, "dist_au": float("nan")})
    assert ui.tracked_object.distance_km is None
    assert ui.tracked_object.distance_au is None
    assert ui.label_object_distance_km.value == "-"
    assert ui.distance_label.value == "Distance: N/A"
    assert ui.target_dist_au_label.value == ui.label_object_distance_au.value == "-"
    assert ui.target_dist_au_label.tooltip == ""

    ui._on_pose_updated("primary", fields)
    ui._clear_selected_target_details()
    assert ui.tracked_object.distance_km is None
    assert ui.tracked_object.distance_au is None
    assert ui.target_dist_au_label.value == ui.label_object_distance_au.value == "-"


def test_track_button_cancels_pending_start_and_rejects_its_retry(monkeypatch):
    ui = TrackingUiStub()
    callbacks = []
    monkeypatch.setattr(tracking_ui, "QTimer", SimpleNamespace(singleShot=lambda _, callback: callbacks.append(callback)))
    commands = []
    ui.telemetry_ready = False
    ui.tracked_object = SimpleNamespace(az_set=30.0, el_set=40.0)
    ui.tracker = SimpleNamespace(
        stop=lambda: commands.append("stop"),
        start=lambda: commands.append("start"),
        is_running=lambda: "start" in commands,
    )
    ui.thread_manager = SimpleNamespace(stop_thread=lambda name: None)
    ui.validate_tracking_start = lambda **kwargs: True
    ui.prime_axis_motion = lambda: commands.append("prime")
    ui.pushButton_antenna_track = WidgetStub()
    ui.logger = SimpleNamespace(info=lambda *args: None)
    ui.stop_tracking_ui_timer = lambda: None
    ui.start_tracking_ui_timer = lambda: None
    ui._update_tracking_ui = lambda: None
    ui._auto_restart_tracking = True

    ui._start_tracker_when_ready()
    obsolete_retry = callbacks.pop()
    assert ui.pushButton_antenna_track.value == "Cancel Start"
    ui.on_track_button_clicked()
    assert ui.pushButton_antenna_track.value == "Start Tracking"

    ui._auto_restart_tracking = True
    ui._start_tracker_when_ready()
    current_retry = callbacks.pop()
    ui.telemetry_ready = True
    obsolete_retry()
    assert commands == ["stop"]

    current_retry()
    assert commands == ["stop", "prime", "start"]
    assert ui.pushButton_antenna_track.value == "Stop Tracking"


def test_journal_feeds_tracking_ui_and_marks_disconnected_positions_unavailable(tmp_path):
    class Harness(TrackingUiStub, ConnectionUiMixin):
        def _refresh_reference_status_panel(self, data):
            self._latest_antenna_status_payload = data

    ui = Harness()
    ui._latest_antenna_status_payload = {}
    ui._manual_control_mode = True
    ui._manual_setpoint_mode = False
    ui.telemetry_ready = False
    ui.tracker = ui.positioner = None
    ui.tracked_object = SimpleNamespace(az_set=None, el_set=None)
    ui.axis_client = SimpleNamespace(
        backend_name="simulator",
        is_connected=lambda: True,
        antenna=SimpleNamespace(az=1.0, el=2.0),
    )
    ui.settings = {}
    ui.logger = SimpleNamespace()
    ui.g1, ui.g2 = GaugeStub(), GaugeStub()
    ui.stop_tracking_ui_timer = lambda: None
    ui.ui_update_tracked_display = lambda payload: None
    for name in ("server_status", "az_rate", "el_rate", "az_setrate", "el_setrate", "endstop_az", "endstop_el"):
        setattr(ui, f"label_antenna_{name}", WidgetStub())
    ui.telemetry = TelemetryJournal(tmp_path)
    timestamp = datetime(2026, 12, 8, tzinfo=UTC)
    sample = {
        "az": 123.5,
        "el": 36.0,
        "az_setrate": 0.0,
        "el_setrate": 0.0,
        "last_update_monotonic": 10.0,
    }

    try:
        ui.set_server_status("CONNECTED")
        ui.ui_display_antenna_status(sample)
        ui.ui_display_antenna_status(dict(sample, az=70.0, last_update_monotonic=9.0))
        ui._on_pose_updated("primary", {"name": "A", "az": 130.0, "el": 38.0, "calculated_at": timestamp})

        position = ui.telemetry.latest("antenna")
        target = ui.telemetry.latest("target")
        tracking = ui.telemetry.latest("tracking")
        assert target.measured_at == timestamp
        assert position.measured_monotonic == 10.0
        assert ui.g1.angle == 123.5
        assert ui.g1.error == -6.5
        assert tracking.payload["antenna_sequence"] == position.sequence
        assert tracking.payload["target_sequence"] == target.sequence
        assert tracking.payload["az_error_deg"] == -6.5

        ui.axis_client.is_connected = lambda: False
        ui.set_server_status("DISCONNECTED")
        ui.ui_display_antenna_status(sample)
        ui._update_tracking_ui()
        assert ui.g1.error is None
        assert not ui.telemetry.latest("antenna").valid
        assert ui.telemetry.latest("tracking").payload["az_error_deg"] is None
    finally:
        assert ui.telemetry.close()

    events = list(iter_session(ui.telemetry.path))
    assert events[-1].payload["az_error_deg"] is None


def test_connection_loss_invalidates_scan_before_stopping_motion():
    class Harness(TrackingUiStub, ConnectionUiMixin):
        pass

    ui = Harness()
    events = []
    ui.scan_session = SimpleNamespace(is_running=lambda: True)
    ui._stop_scan_session = lambda: events.append("scan stop")
    ui.tracker = SimpleNamespace(stop=lambda: events.append("tracker stop"))
    ui.pushButton_server_connect = WidgetStub()
    ui.set_server_status = lambda state: events.append(state)
    ui.stop_tracking_ui_timer = lambda: None
    ui.ui_set_default_state = lambda: None
    ui._refresh_connection_panel = lambda: None
    ui.logger = SimpleNamespace(info=lambda _message: None)

    ui.on_axis_connection_state_changed("DISCONNECTED")

    assert events == ["DISCONNECTED", "scan stop", "tracker stop"]


def test_fixed_reference_pick_loads_static_setpoints_without_ephemeris_start():
    ui = TrackingUiStub()
    ui._fixed_references_by_name = {
        "cold sky": {
            "name": "Cold Sky",
            "description": "Known quiet direction",
            "azimuth": 120.0,
            "elevation": 45.0,
        }
    }
    ui.positioner = None
    ui.tracked_object = type("Target", (), {})()
    ui.ephem = type(
        "Ephem",
        (),
        {
            "stop_object": lambda self, key: setattr(self, "stopped_key", key),
            "start_object": lambda self, *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected start")),
        },
    )()
    ui.ui_update_tracked_display = lambda payload: setattr(ui, "display_payload", payload)
    ui._update_tracking_ui = lambda: setattr(ui, "gauges_updated", True)
    ui.status_bar = type("StatusBar", (), {"showMessage": lambda self, *args: None})()
    ui.logger = type("Logger", (), {"error": lambda self, message: None})()

    ui._on_multi_pick("Reference", "Cold Sky")

    assert ui.ephem.stopped_key == "primary"
    assert ui.tracked_object.az_set == 120.0
    assert ui.tracked_object.el_set == 45.0
    assert ui.display_payload["name"] == "Cold Sky"
    assert ui.gauges_updated is True
