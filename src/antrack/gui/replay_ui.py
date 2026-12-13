"""Read-only playback of recorded Antrack sessions."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import CancelledError, Future
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from math import ceil, isfinite
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from time import monotonic
from types import MappingProxyType

from PyQt5.QtCore import QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QBoxLayout,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from antrack.core.replay import ReplaySession, ReplaySnapshot
from antrack.gui.widgets.angle_gauge_widget import ScanAxisReadout


_UNAVAILABLE = "—"
_TRACKING_STATES = {
    "stopped": "Stopped",
    "tracking": "Tracking",
    "positioning": "Positioning",
    "suspended": "Suspended",
}


@dataclass(frozen=True, slots=True)
class ReplayView:
    has_events: bool
    target_name: str | None
    target_valid: bool
    target_payload: Mapping
    target_az_deg: float | None
    target_el_deg: float | None
    antenna_valid: bool
    tracking_state: str | None
    az_set_deg: float | None
    el_set_deg: float | None
    az_measured_deg: float | None
    el_measured_deg: float | None
    az_error_deg: float | None
    el_error_deg: float | None
    command_name: str | None
    scan_state: str | None
    scan_az: ScanAxisReadout | None = None
    scan_el: ScanAxisReadout | None = None


def block_live_command_during_replay(window) -> bool:
    """Prevent new live pointing actions while the main readouts show history."""
    if not getattr(window, "_replay_display_active", False):
        return False
    window.status_bar.showMessage("Close replay before commanding the antenna.", 5000)
    return True


def replay_view(snapshot: ReplaySnapshot | None) -> ReplayView:
    """Project the recorded values that can safely be displayed together."""
    events = snapshot.events if snapshot is not None else {}
    target = events.get("target")
    antenna = events.get("antenna")
    tracking = events.get("tracking")
    target_valid = target is not None and target.valid
    antenna_valid = antenna is not None and antenna.valid
    recorded_state = tracking.payload if tracking is not None and tracking.valid else {}
    target_sequence = recorded_state.get("target_sequence")
    antenna_sequence = recorded_state.get("antenna_sequence")
    matching_target = target_valid and type(target_sequence) is int and target_sequence == target.sequence
    matching_antenna = antenna_valid and type(antenna_sequence) is int and antenna_sequence == antenna.sequence
    setpoints = recorded_state if matching_target or (target is None and target_sequence is None) else {}
    measurements = antenna.payload if antenna_valid else {}
    errors = recorded_state if matching_target and matching_antenna else {}
    target_payload = target.payload if target is not None else {}
    command = events.get("motion_command")
    scan = events.get("scan_state")
    scan_state = _recorded_text(scan.payload.get("state")) if scan is not None else None
    az_measured = _finite_angle(measurements.get("az"))
    el_measured = _finite_angle(measurements.get("el"))
    scan_axes = recorded_state.get("scan_pointing")
    show_scan = (
        scan_state in {"running", "paused"} and isinstance(scan_axes, Mapping)
        and (matching_target or recorded_state.get("static_setpoint") is True)
    )
    scan_az = scan_el = None
    if show_scan:
        scan_az = _recorded_scan_axis(scan_axes.get("az"), az_measured, recorded_state.get("az_error_deg"), matching_antenna)
        scan_el = _recorded_scan_axis(scan_axes.get("el"), el_measured, recorded_state.get("el_error_deg"), matching_antenna)
    return ReplayView(
        has_events=bool(events),
        target_name=_recorded_text(target_payload.get("name")),
        target_valid=target_valid,
        target_payload=MappingProxyType(deepcopy(target_payload)),
        target_az_deg=_finite_angle(target_payload.get("az")) if target_valid else None,
        target_el_deg=_finite_angle(target_payload.get("el")) if target_valid else None,
        antenna_valid=antenna_valid,
        tracking_state=_recorded_text(recorded_state.get("state")),
        az_set_deg=_finite_angle(setpoints.get("az_set_deg")),
        el_set_deg=_finite_angle(setpoints.get("el_set_deg")),
        az_measured_deg=az_measured,
        el_measured_deg=el_measured,
        az_error_deg=_finite_angle(errors.get("az_error_deg")),
        el_error_deg=_finite_angle(errors.get("el_error_deg")),
        command_name=_recorded_text(command.payload.get("command")) if command is not None else None,
        scan_state=scan_state,
        scan_az=scan_az,
        scan_el=scan_el,
    )


def _recorded_scan_axis(values, actual: float | None, residual, matching_antenna: bool) -> ScanAxisReadout | None:
    if not isinstance(values, Mapping):
        return None
    reference = _finite_angle(values.get("set_deg"))
    offset = _finite_angle(values.get("offset_deg"))
    if reference is None or offset is None:
        return None
    return ScanAxisReadout(
        reference, actual, offset,
        _finite_angle(values.get("error_deg")) if matching_antenna else None,
        _finite_angle(residual) if matching_antenna else None,
    )


def _read_requests(requests: Queue) -> None:
    while (request := requests.get()) is not None:
        operation, future = request
        if future.set_running_or_notify_cancel():
            try:
                future.set_result(operation())
            except Exception as error:
                future.set_exception(error)


def _read_session(path: Path, active_path: Path | None, cancel: Event) -> tuple[ReplaySession, ReplaySnapshot]:
    path = path.resolve()
    if active_path is not None and path == active_path.resolve():
        raise ValueError("Wait for the active recording to finish.")
    session = ReplaySession(path, cancelled=cancel.is_set)
    if cancel.is_set():
        raise CancelledError()
    return session, session.snapshot_at(0)


def _readout(text: str = _UNAVAILABLE) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


def _recorded_text(value) -> str | None:
    return value[:160] if isinstance(value, str) and value else None


def _finite_angle(value) -> float | None:
    try:
        if type(value) in (int, float) and isfinite(value):
            return float(value)
    except OverflowError:
        pass
    return None


def _format_angle(value: float | None) -> str:
    return _UNAVAILABLE if value is None else f"{value:.2f}°"


class ReplayTargetPanel(QWidget):
    """Display archived ephemerides alongside the independent live target panel."""

    def __init__(self, live_header: QLabel, live_panel: QWidget) -> None:
        container = live_panel.parentWidget()
        super().__init__(container)
        self._header = _readout()
        self._header.setParent(live_header.parentWidget())
        self._header.setWordWrap(live_header.wordWrap())
        self._header.setAlignment(live_header.alignment())
        self._header.setFont(live_header.font())
        self._header.setStyleSheet(live_header.styleSheet())
        self._header.setSizePolicy(live_header.sizePolicy())
        shared_layout = container.layout() if container is not None else None
        if (
            isinstance(shared_layout, QBoxLayout)
            and shared_layout.indexOf(live_header) >= 0
            and shared_layout.indexOf(live_panel) >= 0
        ):
            shared_layout.insertWidget(shared_layout.indexOf(live_header) + 1, self._header)
            shared_layout.insertWidget(shared_layout.indexOf(live_panel) + 1, self, 1)
        else:
            self.setGeometry(live_panel.geometry())
            self._header.setGeometry(live_header.geometry())
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(8)
        layout.setVerticalSpacing(3)
        layout.setColumnStretch(1, 1)
        self.values = {}
        for row, title in enumerate((
            "Azimuth", "Elevation", "Distance (km)", "RA", "DEC", "Distance (AU)",
            "Visible", "AOS (UTC)", "LOS (UTC)", "Duration", "Max EL", "Max EL @ (UTC)", "Recorded tracking",
        )):
            label = _readout(title)
            label.setWordWrap(False)
            value = _readout()
            self.values[title] = value
            layout.addWidget(label, row, 0)
            layout.addWidget(value, row, 1)
        self.set_replay_visible(False)

    def set_replay_visible(self, visible: bool) -> None:
        self._header.setVisible(visible)
        self.setVisible(visible)

    def display(self, view: ReplayView) -> None:
        payload = view.target_payload if view.target_valid else {}
        name = view.target_name or _UNAVAILABLE
        header_text = name
        if not self._header.wordWrap():
            header_text = self._header.fontMetrics().elidedText(name, Qt.ElideRight, self._header.width() - 4)
        self._header.setText(header_text)
        self._header.setToolTip(name if view.target_valid else "Ephemeris unavailable in the recording")
        visible = payload.get("visible_now")
        state = view.tracking_state or _UNAVAILABLE
        display_values = {
            "Azimuth": _format_angle(view.target_az_deg),
            "Elevation": _format_angle(view.target_el_deg),
            "Distance (km)": (self._decimal(payload.get("dist_km"), ",.0f") or _UNAVAILABLE).replace(",", " "),
            "RA": self._coordinate(payload.get("ra_hms"), ("h", "m", "s")),
            "DEC": self._coordinate(payload.get("dec_dms"), ("°", "′", "″")),
            "Distance (AU)": self._decimal(payload.get("dist_au"), ".4g"),
            "Visible": {True: "YES", False: "NO"}.get(visible) if isinstance(visible, bool) else None,
            "AOS (UTC)": _recorded_text(payload.get("aos_utc")),
            "LOS (UTC)": _recorded_text(payload.get("los_utc")),
            "Duration": _recorded_text(payload.get("dur_str")),
            "Max EL": _format_angle(_finite_angle(payload.get("max_el_deg"))),
            "Max EL @ (UTC)": _recorded_text(payload.get("max_el_time_utc")),
            "Recorded tracking": _TRACKING_STATES.get(state, state),
        }
        for title, value in display_values.items():
            self.values[title].setText(value or _UNAVAILABLE)

    @staticmethod
    def _decimal(value, spec: str) -> str | None:
        number = _finite_angle(value)
        return format(number, spec) if number is not None else None

    @staticmethod
    def _coordinate(values, units: tuple[str, str, str]) -> str | None:
        if not isinstance(values, (tuple, list)) or len(values) != 3:
            return None
        first, minute, second = map(_finite_angle, values)
        if first is None or minute is None or second is None:
            return None
        return f"{first:.0f}{units[0]} {minute:.0f}{units[1]} {second:04.1f}{units[2]}"


def _format_duration(seconds: float) -> str:
    if not isfinite(seconds):
        return _UNAVAILABLE
    whole, fraction = divmod(seconds, 1.0)
    total_ms = int(whole) * 1000 + round(fraction * 1000)
    whole_seconds, millis = divmod(total_ms, 1000)
    minutes, seconds = divmod(whole_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{millis:03}"


class SessionReplayDialog(QDialog):
    """Browse recorded telemetry using a modeless dialog and an isolated reader."""

    view_changed = pyqtSignal(object)

    def __init__(self, directory: Path, parent=None, *, active_session_path: Path | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Session Replay (read-only)")
        self.setModal(False)
        self.resize(580, 360)
        self._directory = directory
        self._active_session_path = active_session_path
        self._file_dialog: QFileDialog | None = None
        self._reader: Thread | None = None
        self._requests: Queue | None = None
        self._work: tuple[Future, int, bool] | None = None
        self._generation = 0
        self._load_cancel: Event | None = None
        self._pending_file: Path | None = None
        self._pending_position: float | None = None
        self._session: ReplaySession | None = None
        self._displayed_snapshot: ReplaySnapshot | None = None
        self._closed = False
        self._requested_position = 0.0
        self._shown_position = 0.0
        self._play_started_at: float | None = None
        self._play_origin = 0.0

        self.open_button = QPushButton("Open session…")
        self.play_button = QPushButton("Play")
        self.timeline_slider = QSlider(Qt.Horizontal)
        self.time_label = _readout()
        self.session_label = _readout("No session open")
        self.status_label = _readout("")
        self.target_label = _readout()
        self.tracking_state_label = _readout()
        self.validity_label = _readout()
        self.az_set_label = _readout()
        self.el_set_label = _readout()
        self.az_measured_label = _readout()
        self.el_measured_label = _readout()
        self.az_error_label = _readout()
        self.el_error_label = _readout()
        self.command_label = _readout()
        self.scan_label = _readout()

        self._build_layout()
        self._clear_timeline()
        self.open_button.clicked.connect(self._choose_session)
        self.play_button.clicked.connect(self._toggle_playback)
        self.timeline_slider.valueChanged.connect(self._seek_from_slider)
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self.finished.connect(self._stop_reader)

    def _build_layout(self) -> None:
        playback = QHBoxLayout()
        playback.addWidget(self.play_button)
        playback.addWidget(self.timeline_slider, 1)
        playback.addWidget(self.time_label)
        details = QGroupBox("Recorded state")
        layout = QVBoxLayout(details)
        form = QFormLayout()
        form.addRow("Target", self.target_label)
        form.addRow("Tracking", self.tracking_state_label)
        layout.addLayout(form)
        angles = QGridLayout()
        angles.addWidget(QLabel("AZ"), 0, 1)
        angles.addWidget(QLabel("EL"), 0, 2)
        for row, (label, az, el) in enumerate(
            (
                ("Setpoint", self.az_set_label, self.el_set_label),
                ("Measured position", self.az_measured_label, self.el_measured_label),
                ("Error", self.az_error_label, self.el_error_label),
            ),
            start=1,
        ):
            angles.addWidget(QLabel(label), row, 0)
            angles.addWidget(az, row, 1)
            angles.addWidget(el, row, 2)
        angles.setColumnStretch(1, 1)
        angles.setColumnStretch(2, 1)
        layout.addLayout(angles)
        layout.addWidget(self.validity_label)
        last_events = QFormLayout()
        last_events.addRow("Last command", self.command_label)
        last_events.addRow("Scan", self.scan_label)
        layout.addLayout(last_events)

        close_button = QPushButton("Close")
        close_button.setAutoDefault(False)
        close_button.clicked.connect(self.close)
        self.open_button.setAutoDefault(False)
        self.play_button.setAutoDefault(False)
        window = QVBoxLayout(self)
        window.addWidget(self.open_button, alignment=Qt.AlignLeft)
        window.addWidget(self.session_label)
        window.addLayout(playback)
        window.addWidget(details)
        window.addWidget(self.status_label)
        window.addStretch()
        window.addWidget(close_button, alignment=Qt.AlignRight)

    def _choose_session(self) -> None:
        if self._file_dialog is None:
            picker = QFileDialog(self, "Open a recorded session", str(self._directory))
            picker.setOption(QFileDialog.DontUseNativeDialog)
            picker.setNameFilter("Antrack sessions (*.jsonl)")
            picker.setFileMode(QFileDialog.ExistingFile)
            picker.setModal(False)
            picker.fileSelected.connect(lambda selected: self.open_session(Path(selected)))
            self._file_dialog = picker
        self._file_dialog.show()
        self._file_dialog.raise_()
        self._file_dialog.activateWindow()

    def open_session(self, path: Path) -> None:
        """Index and display a recorded session, starting paused."""
        self._closed = False
        if self._load_cancel is not None:
            self._load_cancel.set()
        self._generation += 1
        self._load_cancel = Event()
        self._pending_file = Path(path)
        self._pending_position = None
        self._requested_position = 0.0
        self._shown_position = 0.0
        self._session = None
        self._pause()
        self._clear_timeline()
        self.session_label.setText(self._pending_file.name)
        self.status_label.setText("Loading session…")
        self._begin_read()
        self._timer.start()

    def _begin_read(self) -> None:
        if self._work is not None or (self._pending_file is None and self._pending_position is None):
            return
        if self._requests is None:
            if self._reader is not None and self._reader.is_alive():
                return
            # One request can be waiting for the reader, plus the shutdown sentinel.
            self._requests = Queue(maxsize=2)
            self._reader = Thread(target=_read_requests, args=(self._requests,), name="SessionReplay", daemon=True)
            self._reader.start()

        loading = self._pending_file is not None
        if loading:
            operation = partial(_read_session, self._pending_file, self._active_session_path, self._load_cancel)
            self._pending_file = None
        else:
            operation = partial(self._session.snapshot_at, self._pending_position)
            self._pending_position = None
        future = Future()
        self._work = (future, self._generation, loading)
        self._requests.put_nowait((operation, future))

    def _collect_result(self) -> None:
        if self._work is None:
            return
        future, generation, loading = self._work
        if not future.done():
            return
        self._work = None
        if generation != self._generation or future.cancelled():
            return
        try:
            result = future.result()
        except CancelledError:
            return
        except (OSError, ValueError) as error:
            self._pause()
            self._session = None
            self._pending_position = None
            self._load_cancel = None
            self._clear_timeline()
            self.status_label.setText(f"Read error · {error}")
            return

        if loading:
            self._session, snapshot = result
            self._load_cancel = None
            self._show_session_info()
        else:
            snapshot = result
        self._render_snapshot(snapshot)

    def _show_session_info(self) -> None:
        session = self._session
        details = [session.path.name, f"{session.started_at:%Y-%m-%d %H:%M:%S} UTC"]
        if session.missing_events:
            details.append(f"Missing events {session.missing_events}")
        if not session.ended_cleanly:
            details.append("No recorded session end")
        self.session_label.setText(" · ".join(details))
        duration = session.duration_s
        self.timeline_slider.setRange(0, ceil(min(1_000_000, duration * 1000)))
        self.timeline_slider.setEnabled(duration > 0)
        self.play_button.setEnabled(duration > 0)

    def _position_at(self, now: float) -> float:
        return min(self._session.duration_s, self._play_origin + (now - self._play_started_at))

    def _queue_position(self, position: float) -> None:
        self._requested_position = position
        self._pending_position = position
        self._begin_read()
        if not self._timer.isActive():
            self._timer.start()

    def _toggle_playback(self) -> None:
        if self._session is None:
            return
        now = monotonic()
        if self._play_started_at is not None:
            position = self._position_at(now)
            self._pause()
            self._generation += 1
            self._queue_position(position)
            return
        self._play_origin = self._requested_position
        if self._play_origin >= self._session.duration_s:
            self._play_origin = 0.0
            self._generation += 1
            self._queue_position(0.0)
        self._play_started_at = now
        self.play_button.setText("Pause")
        self.status_label.setText("Playing")
        self._timer.start()

    def _pause(self) -> None:
        self._play_started_at = None
        self.play_button.setText("Play")

    def _seek_from_slider(self, value: int) -> None:
        if self._session is None or not self.timeline_slider.maximum():
            return
        position = self._session.duration_s * (value / self.timeline_slider.maximum())
        if self._play_started_at is not None:
            self._play_origin = position
            self._play_started_at = monotonic()
        self._generation += 1
        self.status_label.setText("Seeking…")
        self._queue_position(position)

    def _tick(self) -> None:
        self._collect_result()
        if self._play_started_at is not None:
            position = self._position_at(monotonic())
            if position >= self._session.duration_s:
                self._pause()
                self._generation += 1
            self._queue_position(position)
        self._begin_read()
        if self._work is None and self._pending_file is None and self._pending_position is None:
            self._timer.stop()

    def _clear_timeline(self) -> None:
        self.play_button.setEnabled(False)
        self.timeline_slider.setEnabled(False)
        with QSignalBlocker(self.timeline_slider):
            self.timeline_slider.setRange(0, 0)
        self.time_label.setText(_UNAVAILABLE)
        self._displayed_snapshot = None
        self._render_view(replay_view(None))
        self.view_changed.emit(None)

    def _render_snapshot(self, snapshot: ReplaySnapshot) -> None:
        self._shown_position = snapshot.position_s
        self._displayed_snapshot = snapshot
        self._show_playback_position()
        view = replay_view(snapshot)
        self._render_view(view)
        self.view_changed.emit(view)

    def _show_playback_position(self) -> None:
        duration = self._session.duration_s
        position = self._shown_position
        fraction = position / duration if duration else 0
        with QSignalBlocker(self.timeline_slider):
            self.timeline_slider.setValue(round(fraction * self.timeline_slider.maximum()))
        self.time_label.setText(f"{_format_duration(position)} / {_format_duration(duration)}")
        if self._play_started_at is not None:
            self.status_label.setText("Playing")
        elif duration and position >= duration:
            self.status_label.setText("End of session")
        else:
            self.status_label.setText("Paused")

    def _render_view(self, view: ReplayView) -> None:
        self.target_label.setText(view.target_name or _UNAVAILABLE)
        state = view.tracking_state or _UNAVAILABLE
        self.tracking_state_label.setText(_TRACKING_STATES.get(state, state))
        self.az_set_label.setText(_format_angle(view.az_set_deg))
        self.el_set_label.setText(_format_angle(view.el_set_deg))
        self.az_measured_label.setText(_format_angle(view.az_measured_deg))
        self.el_measured_label.setText(_format_angle(view.el_measured_deg))
        self.az_error_label.setText(_format_angle(view.az_error_deg))
        self.el_error_label.setText(_format_angle(view.el_error_deg))
        target_status = "Target valid" if view.target_valid else "Target unavailable"
        antenna_status = "Position valid" if view.antenna_valid else "Position unavailable"
        self.validity_label.setText(f"{target_status} · {antenna_status}" if view.has_events else _UNAVAILABLE)
        self.command_label.setText(view.command_name or _UNAVAILABLE)
        self.scan_label.setText(view.scan_state or _UNAVAILABLE)

    def _stop_reader(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._timer.stop()
        self._pause()
        self._generation += 1
        if self._load_cancel is not None:
            self._load_cancel.set()
            self._load_cancel = None
        if self._work is not None:
            self._work[0].cancel()
            self._work = None
        if self._requests is not None:
            self._requests.put_nowait(None)
            self._requests = None
        self._pending_file = None
        self._pending_position = None
        if self._file_dialog is not None:
            self._file_dialog.reject()
        if self._session is not None:
            self._requested_position = self._shown_position
            self._show_playback_position()
        elif self.status_label.text() == "Loading session…":
            self.session_label.setText("No session open")
            self.status_label.clear()
        self.view_changed.emit(None)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not event.spontaneous():
            self._closed = False
            if self._displayed_snapshot is not None:
                self.view_changed.emit(replay_view(self._displayed_snapshot))

    def hideEvent(self, event) -> None:
        if not event.spontaneous():
            self._stop_reader()
        super().hideEvent(event)
