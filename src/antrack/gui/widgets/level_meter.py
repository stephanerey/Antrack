"""Compact SDR level meter widget with selectable units."""

from __future__ import annotations

import math

from PyQt5 import QtCore, QtGui
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QMenu, QSizePolicy, QToolButton, QVBoxLayout, QWidget


class _LevelBarWidget(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._value = 0.0
        self._minimum = -140.0
        self._maximum = 0.0
        self._relative = False
        self._unit_key = "dbm"
        self.setMinimumHeight(36)

    def set_measure(self, value: float, minimum: float, maximum: float, *, relative: bool, unit_key: str) -> None:
        self._value = float(value)
        self._minimum = float(minimum)
        self._maximum = float(max(minimum + 1e-6, maximum))
        self._relative = bool(relative)
        self._unit_key = str(unit_key).strip().lower()
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        rect = self.rect().adjusted(0, 4, -1, -10)
        painter.setPen(QtGui.QPen(QtGui.QColor("#98a0a6"), 1))
        painter.setBrush(QtGui.QColor("#243039"))
        painter.drawRoundedRect(rect, 4, 4)

        if self._relative:
            usable_width = max(1, rect.width() - 1)
            center_x = rect.left() + (usable_width // 2)
            painter.setPen(QtGui.QPen(QtGui.QColor("#d8e0e6"), 1))
            painter.drawLine(center_x, rect.top() + 2, center_x, rect.bottom() - 2)
            span_half = max(1e-6, max(abs(self._minimum), abs(self._maximum)))
            value_norm = max(-1.0, min(1.0, self._value / span_half))
            value_x = center_x + int(round(value_norm * (usable_width * 0.5)))
            left_x = min(center_x, value_x)
            right_x = max(center_x, value_x)
            bar_width = max(0, right_x - left_x)
            if bar_width > 0:
                color = QtGui.QColor("#58d26a") if self._value >= 0.0 else QtGui.QColor("#e26a5a")
                painter.fillRect(QtCore.QRect(left_x, rect.top() + 2, bar_width, rect.height() - 4), color)
        else:
            norm = (self._value - self._minimum) / max(1e-6, self._maximum - self._minimum)
            norm = max(0.0, min(1.0, norm))
            bar_width = int(norm * rect.width())
            if bar_width > 0:
                bar_rect = QtCore.QRect(rect.left(), rect.top() + 2, bar_width, rect.height() - 4)
                if self._unit_key == "dbm":
                    painter.fillRect(bar_rect, QtGui.QColor("#4ab8d8"))
                    return

                threshold_dbm = -93.0
                threshold_norm = (threshold_dbm - self._minimum) / max(1e-6, self._maximum - self._minimum)
                threshold_norm = max(0.0, min(1.0, threshold_norm))
                threshold_x = rect.left() + int(threshold_norm * rect.width())
                green_color = QtGui.QColor("#58d26a")
                red_color = QtGui.QColor("#d9534f")

                bar_right = bar_rect.right() + 1
                green_right = min(bar_right, threshold_x)
                if green_right > rect.left():
                    painter.fillRect(
                        QtCore.QRect(rect.left(), rect.top() + 2, green_right - rect.left(), rect.height() - 4),
                        green_color,
                    )
                if bar_right > max(rect.left(), threshold_x):
                    red_left = max(rect.left(), threshold_x)
                    painter.fillRect(
                        QtCore.QRect(red_left, rect.top() + 2, bar_right - red_left, rect.height() - 4),
                        red_color,
                    )


class _LevelScaleWidget(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._ticks: list[tuple[float, str, bool]] = []
        self.setMinimumHeight(20)

    def set_ticks(self, ticks: list[tuple[float, str, bool]]) -> None:
        self._ticks = list(ticks)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.TextAntialiasing, True)
        rect = self.rect().adjusted(0, 0, -1, -1)
        painter.setPen(QtGui.QPen(self.palette().windowText().color(), 1))
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)
        usable_width = max(1, rect.width() - 1)
        for position, label, show_label in self._ticks:
            x = rect.left() + int(round(max(0.0, min(1.0, position)) * usable_width))
            painter.drawLine(x, 0, x, 5)
            if not show_label:
                continue
            label_width = 44
            if label.startswith("+"):
                label_width = 32
            if position <= 0.001:
                text_rect = QtCore.QRect(x, 6, label_width, 12)
                align = Qt.AlignLeft | Qt.AlignTop
            elif position >= 0.999:
                text_rect = QtCore.QRect(x - label_width, 6, label_width, 12)
                align = Qt.AlignRight | Qt.AlignTop
            else:
                text_rect = QtCore.QRect(x - (label_width // 2), 6, label_width, 12)
                align = Qt.AlignHCenter | Qt.AlignTop
            painter.drawText(text_rect, align, label)

class LevelMeterWidget(QWidget):
    """Bargraph plus numeric label with clickable unit selector."""

    unitChanged = QtCore.pyqtSignal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._unit_key = "dbm"
        self._full_scale = False
        self._relative = False
        self._minimum = -130.0
        self._maximum = -30.0
        self._menu = QMenu(self)
        self._unit_button = QToolButton(self)
        self._unit_button.setPopupMode(QToolButton.InstantPopup)
        self._unit_button.setMenu(self._menu)
        self._unit_button.setText("dBm")
        self._unit_button.setFixedWidth(56)
        self._unit_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._bar = _LevelBarWidget(self)
        self._bar.setMinimumWidth(332)
        self._bar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._scale = _LevelScaleWidget(self)
        self._value_label = QLabel("-", self)
        self._value_label.setMinimumWidth(108)
        self._value_label.setMaximumWidth(120)
        self._value_label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self._value_label.setStyleSheet("font-weight: 600;")
        self.setMinimumHeight(46)

        center_box = QWidget(self)
        center_layout = QVBoxLayout(center_box)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(0)
        center_layout.addWidget(self._bar)
        center_layout.addWidget(self._scale)

        value_box = QWidget(self)
        value_layout = QVBoxLayout(value_box)
        value_layout.setContentsMargins(-8, 8, 0, 0)
        value_layout.setSpacing(0)
        value_layout.addWidget(self._value_label)
        value_layout.addStretch(1)

        unit_box = QWidget(self)
        unit_layout = QVBoxLayout(unit_box)
        unit_layout.setContentsMargins(0, 6, 0, 0)
        unit_layout.setSpacing(0)
        unit_layout.addWidget(self._unit_button)
        unit_layout.addStretch(1)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(unit_box)
        layout.addWidget(center_box, 1)
        layout.addWidget(value_box)

        self._band_action = self._add_unit_action("dBm", "dbm")
        self._density_action = self._add_unit_action("dBm/Hz", "db_per_hz")
        self._s_meter_action = self._add_unit_action("S", "s_meter")

    def _add_unit_action(self, text: str, key: str):
        action = self._menu.addAction(text)
        action.triggered.connect(lambda _checked=False, unit_key=key: self.unitChanged.emit(unit_key))
        return action

    def set_unit(self, unit_key: str) -> None:
        normalized = str(unit_key).strip().lower()
        self._unit_key = normalized if normalized in {"dbm", "db_per_hz", "s_meter"} else "dbm"
        self._update_unit_text()
        self._update_scale_ticks(relative=self._relative)

    def set_power_reference(self, full_scale: bool) -> None:
        """Use full-scale labels and keep the calibrated S-meter off for normalized IQ."""
        if bool(full_scale) == self._full_scale:
            return
        self._full_scale = bool(full_scale)
        self._unit_button.setFixedWidth(66 if self._full_scale else 56)
        self._band_action.setText("dBFS" if self._full_scale else "dBm")
        self._density_action.setText("dBFS/Hz" if self._full_scale else "dBm/Hz")
        self._s_meter_action.setVisible(not self._full_scale)
        self.set_display(value=None, text="-", minimum=self._minimum, maximum=self._maximum, relative=self._relative)

    def _update_unit_text(self) -> None:
        if self._full_scale:
            absolute_unit = "dBFS/Hz" if self._unit_key == "db_per_hz" else "dBFS"
            self._unit_button.setText("dB" if self._relative else absolute_unit)
            return
        mapping = {
            "dbm": "dBm",
            "db_per_hz": "dBm/Hz",
            "s_meter": "S",
        }
        self._unit_button.setText(mapping[self._unit_key])

    def _update_scale_ticks(self, *, relative: bool) -> None:
        if relative:
            minimum = float(self._minimum)
            maximum = float(self._maximum)
            span = max(1e-6, maximum - minimum)
            total_span = abs(span)
            if total_span <= 1.05:
                step = 0.25
                label_step = 0.5
                precision = 1
            elif total_span <= 5.05:
                step = 0.5
                label_step = 1.0
                precision = 1
            else:
                step = 10.0
                label_step = 20.0
                precision = 0
            start = math.ceil(minimum / step) * step
            values = []
            current = start
            while current <= maximum + 1e-9:
                values.append(round(current, 6))
                current += step
            ticks = []
            for value in values:
                position = (value - minimum) / span
                is_zero = abs(value) < 1e-9
                show_label = is_zero or abs((value / label_step) - round(value / label_step)) < 1e-6
                label = f"{value:+.{precision}f}" if precision > 0 else f"{int(round(value)):+d}"
                label = label.replace("+0", "0")
                ticks.append((position, label, show_label))
        elif self._unit_key == "s_meter" and not self._full_scale:
            minimum = float(self._minimum)
            maximum = float(self._maximum)
            span = max(1e-6, maximum - minimum)
            smeter_points = [
                (-147.0, "S", True),
                (-141.0, "1", True),
                (-135.0, "2", False),
                (-129.0, "3", True),
                (-123.0, "4", False),
                (-117.0, "5", True),
                (-111.0, "6", False),
                (-105.0, "7", True),
                (-99.0, "8", False),
                (-93.0, "9", True),
                (-73.0, "+20", True),
                (-53.0, "+40", True),
                (-33.0, "+60", True),
            ]
            ticks = [
                ((value_dbm - minimum) / span, label, show_label)
                for value_dbm, label, show_label in smeter_points
                if minimum - 1e-6 <= value_dbm <= maximum + 1e-6
            ]
        else:
            minimum = float(self._minimum)
            maximum = float(self._maximum)
            start = int(10 * round(minimum / 10.0))
            stop = int(10 * round(maximum / 10.0))
            if stop <= start:
                stop = start + 10
            values = list(range(start, stop + 1, 10))
            span = max(1e-6, maximum - minimum)
            ticks = [
                ((value - minimum) / span, str(value), ((value - start) % 20) == 0)
                for value in values
            ]
        self._scale.set_ticks(ticks)

    def set_display(self, *, value: float | None, text: str, minimum: float, maximum: float, relative: bool) -> None:
        self._minimum = float(minimum)
        self._maximum = float(maximum)
        self._relative = bool(relative)
        self._value_label.setText(text)
        self._update_unit_text()
        self._update_scale_ticks(relative=relative)
        # The red/green threshold is calibrated in dBm and has no equivalent for this source.
        bar_unit = "dbm" if self._full_scale else self._unit_key
        if value is None:
            self._bar.set_measure(minimum, minimum, maximum, relative=relative, unit_key=bar_unit)
            return
        self._bar.set_measure(float(value), float(minimum), float(maximum), relative=relative, unit_key=bar_unit)
