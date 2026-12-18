"""Read-only output from the established AxisDriver position and status reads."""

from __future__ import annotations

from concurrent.futures import CancelledError
from math import isfinite

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import (
    QAbstractItemView, QHeaderView, QHBoxLayout, QLabel, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from antrack.core.antenna.operational_status import decode_axis_endstop_state
from antrack.core.axis.axis_driver_constants import (
    CCW_LIMIT_REGISTER, CW_LIMIT_REGISTER, ENDSTOP_REGISTER, INDEX_REGISTER, MOTION_DIRECTION_REGISTER, MOTION_STATE_REGISTER,
    MOTOR_ALARM_REGISTER, RAW_POSITION_REGISTER, RELEASE_REGISTER, SPEED_REGISTER,
)
from antrack.core.axis.axis_protocol import raw_az_to_deg, raw_el_to_deg
from antrack.tracking.axis_limits import axis_motion_envelope, effective_axis_limits, repositioning_options
from antrack.tracking.pass_trackability import PreviewLimits


_READS = (
    ("Firmware", RELEASE_REGISTER, "release"),
    ("Position", RAW_POSITION_REGISTER, "°"),
    ("Encoder", RAW_POSITION_REGISTER, "raw"),
    ("Motion state", MOTION_STATE_REGISTER, "code"),
    ("Motion direction", MOTION_DIRECTION_REGISTER, "code"),
    ("Endstop", ENDSTOP_REGISTER, "state"),
    ("Index", INDEX_REGISTER, "code"),
    ("Motor alarm", MOTOR_ALARM_REGISTER, "code"),
    ("Speed readback", SPEED_REGISTER, "raw"),
)


def _text(value) -> str:
    return "—" if value is None else str(value)


def _age(reading: dict) -> str:
    age = reading.get("age_s")
    return f"{max(0.0, age):.1f} s" if isinstance(age, (int, float)) and isfinite(age) else "—"


def _format_value(label: str, axis: str, info: dict, value) -> str:
    if label == "Firmware":
        return _text(info.get("firmware"))
    if value is None:
        return "—"
    if label == "Position":
        decode = raw_az_to_deg if axis == "AZ" else raw_el_to_deg
        return f"{decode(value):.2f}"
    if label == "Endstop":
        return decode_axis_endstop_state(value).value
    if label == "Motion state":
        return {0: "Stopped", 1: "Disabled", 10: "Stop", 20: "Init", 30: "Moving"}.get(value, str(value))
    if label == "Motion direction":
        labels = {0: "CCW", 1: "CW"} if axis == "AZ" else {0: "Down", 1: "Up"}
        return labels.get(value, str(value))
    if label == "Index":
        return "Not seen" if value == 0 else "Seen" if value == 1 else "Pulse active" if value >= 2 else str(value)
    if label == "Motor alarm":
        return {0: "Clear", 1: "Active"}.get(value, str(value))
    return str(value)


def _limit_text(ranges, *, separator="…") -> str:
    return ", ".join(f"{start:g}{separator}{end:g}" for start, end in ranges) or "—"


class AxisParametersPage(QWidget):
    def __init__(self, context, settings, parent=None):
        super().__init__(parent)
        self._context = context
        self._settings = settings
        self._future = None
        self._reading_controller = None
        self._result = ""

        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.read_button = QPushButton("Read from Axis")
        self.read_button.clicked.connect(self._request_read)
        controls.addWidget(self.read_button)
        self.status = QLabel()
        self.status.setWordWrap(True)
        controls.addWidget(self.status, 1)
        layout.addLayout(controls)
        self.table = QTableWidget(0, 6)
        self.table.setObjectName("axisParametersTable")
        self.table.setHorizontalHeaderLabels(("Parameter", "AZ", "EL", "Unit", "Source", "Age AZ / EL"))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        layout.addWidget(self.table, 1)

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._update_table)
        self._update_table()

    def showEvent(self, event):
        super().showEvent(event)
        self._update_table()
        self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def cancel_pending(self) -> None:
        if self._future is not None:
            self._future.cancel()
        self._future = self._reading_controller = None

    def _request_read(self) -> None:
        controller, blocked_reason = self._context()
        if controller is None or blocked_reason or self._future is not None:
            return
        reader = getattr(controller, "refresh_axis_driver_parameters", None)
        if reader is None:
            return
        try:
            self._future = reader()
        except (OSError, RuntimeError, ValueError) as exc:
            self._result = f"Read failed. {exc}"
        else:
            self._reading_controller = controller if self._future is not None else None
            self._result = "Reading AxisDriver registers…" if self._future is not None else "Readback unavailable."
        self._update_table()

    def update_settings(self, settings) -> None:
        self._settings = settings
        if self.isVisible():
            self._update_table()

    def _update_table(self) -> None:
        controller, blocked_reason = self._context()
        if self._reading_controller is not None and controller is not self._reading_controller:
            self.cancel_pending()
            self._result = ""
        if self._future is not None and self._future.done():
            try:
                result = self._future.result()
            except CancelledError:
                self._result = "Read cancelled."
            except (OSError, RuntimeError, ValueError) as exc:
                self._result = f"Read failed. {exc}"
            else:
                self._result = result.get("detail") or (
                    "Read complete. Both axes responded." if result.get("status") == "refreshed" else "Read unavailable."
                )
            self._future = None

        get_snapshot = getattr(controller, "get_axis_driver_parameters", None)
        snapshot = get_snapshot() if get_snapshot is not None else None
        connected = bool(snapshot and snapshot.get("connected"))
        can_read = connected and getattr(controller, "refresh_axis_driver_parameters", None) is not None
        self.read_button.setEnabled(can_read and not blocked_reason and self._future is None)
        status = blocked_reason or self._result
        if not status:
            status = "AxisDriver connected. Readback is read-only." if connected else "Connect AxisDriver to read its registers."
        self.status.setText(status)

        local_limits = PreviewLimits.from_settings(self._settings)
        active_limits, envelope, active_source = effective_axis_limits(self._settings, snapshot)
        options = repositioning_options(self._settings)
        requested = str(options.get("limits_source", "auto")).strip().lower()
        active_text = "Axis RS485" if active_source == "axis" else "Local settings"
        batch = (snapshot or {}).get("limits") or {}
        readback, readback_reason = axis_motion_envelope(self._settings, snapshot)
        if connected and requested != "local" and readback is None and readback_reason:
            self.status.setText(f"{status} {readback_reason}")
        if envelope is None:
            travel_az, travel_el, travel_age = self._configured_travel(options), "—", "—"
            soft_limits = None
        else:
            travel_az = f"{envelope.az_min_deg:g}…{envelope.az_max_deg:g}"
            travel_el = f"{envelope.el_min_deg:g}…{envelope.el_max_deg:g}"
            travel_age = _age(batch)
            soft_limits = envelope.el_soft_limits_deg
        rows = [
            ("Effective limits source", active_text, active_text, "", "Automatic selection" if requested != "local" else "Settings", "—"),
            ("Active forbidden sectors", _limit_text(active_limits.az_forbidden),
             _limit_text(active_limits.el_forbidden, separator="..."), "°", active_text,
             _age(batch) if envelope is not None else "—"),
            ("Local forbidden sectors", _limit_text(local_limits.az_forbidden), _limit_text(local_limits.el_forbidden), "°", "Settings file", "—"),
            ("Mechanical travel for preview", travel_az, travel_el, "°", active_text, travel_age),
        ]
        if soft_limits is not None and soft_limits != (envelope.el_min_deg, envelope.el_max_deg):
            rows.insert(-1, ("Axis soft travel", travel_az, _limit_text((soft_limits,)),
                             "°", active_text, travel_age))
        for label, field, register in (
            ("CW soft limit", "cw_deg", CW_LIMIT_REGISTER),
            ("CCW soft limit", "ccw_deg", CCW_LIMIT_REGISTER),
        ):
            defined = [batch.get(axis, {}).get(field) for axis in ("AZ", "EL")]
            register_source = f"RS485 · FC03 · {register}"
            if register == CCW_LIMIT_REGISTER and readback is not None and readback.az_min_deg != defined[0]:
                defined[0] = readback.az_min_deg % 360.0
                register_source += " (wrapped AZ)"
            az_value, el_value = (f"{value:.2f}" if value is not None else "—" for value in defined)
            rows.append((label, az_value, el_value, "°", register_source, _age(batch)))
        axes = snapshot.get("axes", {}) if connected else {}
        driver = self._settings.get("AXIS_DRIVER", self._settings.get("axis_driver", {})) or {}
        addresses = [_text(axes.get(axis, {}).get("slave_address", driver.get(f"{axis.lower()}_slave_address")))
                     for axis in ("AZ", "EL")]
        rows.append(("Slave address", *addresses, "address", "Connection settings", "—"))
        for label, register, unit in _READS:
            infos = [axes.get(axis, {}) for axis in ("AZ", "EL")]
            cells = [info.get("registers", {}).get(register, {}) for info in infos]
            values = [_format_value(label, axis, info, cell.get("value"))
                      for axis, info, cell in zip(("AZ", "EL"), infos, cells)]
            rows.append((label, *values, unit, f"RS485 · FC03 · {register}", " / ".join(map(_age, cells))))
        self._display_rows(rows)

    @staticmethod
    def _configured_travel(options) -> str:
        low, high = options.get("az_travel_min_deg"), options.get("az_travel_max_deg")
        return f"{low}…{high}" if low is not None and high is not None else "—"

    def _display_rows(self, rows) -> None:
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(rows))
            for row, values in enumerate(rows):
                for column, value in enumerate(values):
                    item = self.table.item(row, column)
                    if item is None:
                        self.table.setItem(row, column, QTableWidgetItem(value))
                    elif item.text() != value:
                        item.setText(value)
        finally:
            self.table.setUpdatesEnabled(True)
