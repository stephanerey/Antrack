import json
import threading
from pathlib import Path
from types import SimpleNamespace

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QAction, QApplication, QMainWindow, QStatusBar
from PyQt5.uic import loadUi

from antrack.gui import diagnostics_ui, main_ui, replay_ui
from antrack.gui.widgets.angle_gauge_widget import AngleGauge


def _wait_for(predicate, milliseconds=2000):
    for _ in range(milliseconds // 10):
        if predicate():
            return
        QTest.qWait(10)
    assert predicate()


def _write_session(path: Path) -> bytes:
    records = [
        (0.0, "session", {"state": "opened"}),
        (1.0, "target", {"name": "Target A", "az": 15.0, "el": 20.0}),
        (1.0, "tracking", {"state": "stopped", "target_sequence": 2}),
        (4.0, "target", {"name": "Target B", "az": 25.0, "el": 35.0, "dist_km": 123456789.0}),
        (4.0, "antenna", {"az": 27.0, "el": 37.0}),
        (4.0, "tracking", {
            "state": "tracking", "target_sequence": 4, "antenna_sequence": 5,
            "az_set_deg": 26.0, "el_set_deg": 36.0, "az_error_deg": -1.0, "el_error_deg": -1.0,
        }),
        (7.0, "target", {"name": "Target B", "valid": False}),
        (7.0, "antenna", {"valid": False}),
        (8.0, "session", {"state": "closed"}),
    ]
    lines = []
    for sequence, (position, kind, payload) in enumerate(records, 1):
        lines.append(json.dumps({
            "version": 1,
            "session_id": "ui-fixture",
            "sequence": sequence,
            "received_at": "2026-12-08T10:00:00+00:00",
            "received_monotonic": 1_000.0 + position,
            "measured_at": None,
            "measured_monotonic": None,
            "kind": kind,
            "source": "simulation",
            "payload": {key: value for key, value in payload.items() if key != "valid"},
            "valid": payload.get("valid", True),
        }))
    content = ("\n".join(lines) + "\n").encode("utf-8")
    path.write_bytes(content)
    return content


def test_tools_replay_takes_archived_session_through_load_play_pause_and_seek(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    logs = tmp_path / "sessions"
    logs.mkdir()
    archive = logs / "archive.jsonl"
    content = _write_session(archive)
    active_path = logs / "live.jsonl"
    active_content = _write_session(active_path)
    read_thread_ids = set()
    real_session = replay_ui.ReplaySession

    class RecordingSession(real_session):
        def __init__(self, *args, **kwargs):
            read_thread_ids.add(threading.get_ident())
            super().__init__(*args, **kwargs)

        def snapshot_at(self, position_s):
            read_thread_ids.add(threading.get_ident())
            return super().snapshot_at(position_s)

    class LiveWindow(QMainWindow, diagnostics_ui.DiagnosticsUiMixin):
        def __init__(self):
            super().__init__()
            self.telemetry = SimpleNamespace(path=active_path, publish=self.unexpected_motion)
            self.axis_client = SimpleNamespace(set_target_position=self.unexpected_motion)
            self.setup_menu()

        def unexpected_motion(self, *args):
            raise AssertionError("Replay accessed the live runtime")

    monkeypatch.setattr(diagnostics_ui, "get_logs_dir", lambda: tmp_path)
    monkeypatch.setattr(replay_ui, "ReplaySession", RecordingSession)
    window = LiveWindow()
    try:
        action = next(a for a in window.findChildren(QAction) if a.text() == "Session Replay...")
        action.trigger()
        dialog = window._session_replay
        assert dialog.windowModality() == Qt.NonModal
        dialog.open_session(active_path)
        _wait_for(lambda: "active recording" in dialog.status_label.text())
        assert not dialog.play_button.isEnabled()
        dialog.open_session(archive)
        _wait_for(dialog.play_button.isEnabled)
        slider = dialog.timeline_slider
        assert slider.value() == slider.minimum()

        slider.setValue(slider.maximum() // 4)
        _wait_for(lambda: "Target A" in dialog.target_label.text())
        slider.setValue(3 * slider.maximum() // 4)
        _wait_for(lambda: "Target B" in dialog.target_label.text())
        slider.setValue(slider.maximum() // 4)
        _wait_for(lambda: "Target A" in dialog.target_label.text())
        assert dialog.az_measured_label.text() == "—"
        assert dialog.az_error_label.text() == "—"

        start = slider.value()
        dialog.play_button.click()
        _wait_for(lambda: slider.value() > start)
        dialog.play_button.click()
        _wait_for(lambda: dialog.status_label.text() == "Paused")
        paused = slider.value()
        QTest.qWait(150)
        assert slider.value() == paused

        dialog.play_button.click()
        _wait_for(lambda: slider.value() > paused)
        dialog.close()
        action.trigger()
        assert window._session_replay is dialog
        assert dialog.status_label.text() == "Paused"
        reopened = slider.value()
        QTest.qWait(100)
        assert slider.value() == reopened
        assert read_thread_ids and threading.get_ident() not in read_thread_ids
    finally:
        dialog = getattr(window, "_session_replay", None)
        if dialog is not None:
            dialog.close()
        window.close()
        app.processEvents()

    assert archive.read_bytes() == content
    assert active_path.read_bytes() == active_content


def test_replay_mirrors_main_window_and_restores_latest_live_display(tmp_path):
    app = QApplication.instance() or QApplication([])
    archive = tmp_path / "archive.jsonl"
    content = _write_session(archive)

    class MainWindow(main_ui.MainUi):
        def __init__(self):
            QMainWindow.__init__(self)
            loadUi(str(Path(main_ui.__file__).with_name("main_3.ui")), self)
            self._replay_target_panel = None
            self._replay_display_active = False
            self.status_bar = QStatusBar(self)
            self.setStatusBar(self.status_bar)
            self.setup_menu()
            self._setup_selected_target_groupbox()
            self.g1 = AngleGauge()
            self.g2 = AngleGauge(start_angle_deg=-10, span_angle=110)
            self.verticalLayout_gauges.layout().addWidget(self.g1)
            self.verticalLayout_gauges.layout().addWidget(self.g2)
            self.tracker = SimpleNamespace(is_running=lambda: False)
            self.axis_client = SimpleNamespace(stop_manual_axis_async=self.record_jog_stop)
            self.stop_events = []

        def has_connection(self):
            raise AssertionError("Replay should block the start command before checking the connection")

        def _stop_tracking_loop_from_ui(self):
            self.stop_events.append("track")

        def record_jog_stop(self, axis):
            self.stop_events.append(axis)

        def closeEvent(self, event):
            QMainWindow.closeEvent(self, event)

    window = MainWindow()
    window.show()
    window.show_session_replay()
    dialog = window._session_replay
    try:
        dialog.open_session(archive)
        _wait_for(dialog.play_button.isEnabled)
        panel = window._replay_target_panel
        assert panel.isVisible()
        assert "Replay" in window.groupBox_5.title()
        assert "Replay" in window.groupBox_SelectedTarget.title()
        assert window.g1._replay_values == (None, None, None)
        assert not window.label_tracked_object.isVisible()

        slider = dialog.timeline_slider
        slider.setValue(slider.maximum() // 4)
        _wait_for(lambda: panel.values["Azimuth"].text() == "15.00°")
        assert window.g1._replay_values == (None, 15.0, None)
        assert window.g2._replay_values == (None, 20.0, None)
        assert window.g1._replay_setpoint_label == "Target"

        slider.setValue(3 * slider.maximum() // 4)
        _wait_for(lambda: panel.values["Azimuth"].text() == "25.00°")
        assert panel.values["Distance (km)"].text() == "123 456 789"
        assert window.g1._replay_values == (27.0, 26.0, -1.0)
        assert window.g2._replay_values == (37.0, 36.0, -1.0)
        assert window.g1._replay_setpoint_label == "Set"

        window.label_tracked_object.setText("Live target")
        window.label_antenna_az_set_deg.setText("41.00°")
        window.g1.set_angle(40.0)
        window.g1.set_setpoint(41.0)
        window.g1.set_error(1.0)
        app.processEvents()
        assert panel.values["Azimuth"].text() == "25.00°"
        assert window.g1._replay_values == (27.0, 26.0, -1.0)

        window.on_track_button_clicked()
        assert "Close replay" in window.status_bar.currentMessage()
        window.tracker = SimpleNamespace(is_running=lambda: True)
        window.on_track_button_clicked()
        window._manual_jog_state = {"az": "cw", "el": None}
        window._stop_manual_jog("az")
        assert window.stop_events == ["track", "az"]

        slider.setValue(slider.maximum())
        _wait_for(lambda: dialog.status_label.text() == "End of session")
        assert panel.values["Azimuth"].text() == "—"
        assert window.g1._replay_values == (None, None, None)

        QTest.keyClick(dialog, Qt.Key_Escape)
        assert not panel.isVisible()
        assert not window._replay_display_active
        assert window.label_tracked_object.isVisible()
        assert window.label_tracked_object.text() == "Live target"
        assert window.label_antenna_az_set_deg.text() == "41.00°"
        assert window.g1._replay_values is None
        assert (window.g1._angle, window.g1._setpoint, window.g1._error) == (40.0, 41.0, 1.0)
    finally:
        dialog.close()
        window.close()
        app.processEvents()

    assert archive.read_bytes() == content
