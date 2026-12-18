"""Reversible horizontal gauge view for the existing Antrack main window."""

from collections.abc import Callable
from dataclasses import dataclass
from html import escape

from PyQt5.QtCore import QByteArray, QRect, QSignalBlocker, QSize, Qt, QTimer
from PyQt5.QtWidgets import (
    QAction,
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from antrack.gui.ui_styles import lightgrey_label_color, orange_label_color


_AXIS_COLUMNS = (
    ("Motion", "Motion Status"),
    ("Rate Set", "Rate Set"),
    ("Actual °/s", "Rate Actual"),
    ("Endstop", "Endstop"),
    ("Index", "Index"),
    ("Motor", "Motor"),
)
_AXIS_INDICATORS = {"Endstop", "Index", "Motor"}
_UNAVAILABLE = {"", "-", "--", "—", "unknown", "unavailable"}


class _ElidedLabel(QLabel):
    """Keep a single-line reading and expose its full text."""

    def __init__(self, alignment: Qt.Alignment) -> None:
        super().__init__()
        self._full_text = ""
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(alignment)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def set_reading(self, text: str, tooltip: str, *, description: str | None = None) -> None:
        if self._full_text != text:
            self._full_text = text
            self._update_text()
        if self.toolTip() != tooltip:
            self.setToolTip(tooltip)
        description = text if description is None else description
        if self.accessibleDescription() != description:
            self.setAccessibleDescription(description)

    def _update_text(self) -> None:
        available = max(0, self.contentsRect().width() - 2 * self.margin())
        self.setText(self.fontMetrics().elidedText(self._full_text, Qt.ElideRight, available))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_text()


@dataclass(frozen=True, slots=True)
class _GaugeSlot:
    widget: QWidget
    index: int
    stretch: int
    alignment: Qt.Alignment
    hidden: bool
    minimum_size: QSize


class CompactView:
    """Move the live gauges between views without creating a second display state."""

    def __init__(
        self,
        window: QMainWindow,
        gauge_layout: QBoxLayout,
        gauges: tuple[QWidget, QWidget],
        emergency_stop: QPushButton,
        *,
        status_labels: tuple[QLabel, ...] = (),
        axis_labels: tuple[tuple[QLabel, ...], ...] = (),
        target_label: QLabel | None = None,
        is_connected: Callable[[], bool] | None = None,
    ) -> None:
        self._window = window
        self._gauge_layout = gauge_layout
        self._gauges = gauges
        self._emergency_stop = emergency_stop
        self._target_source = target_label
        self._is_connected = is_connected
        self._normal_view = window.centralWidget()
        if self._normal_view is None or any(gauge_layout.indexOf(gauge) < 0 for gauge in gauges):
            raise ValueError("Compact view requires both gauges in the main layout")
        self._normal_geometry = QByteArray()
        self._normal_rect = QRect()
        self._normal_minimum = QSize()
        self._normal_focus: QWidget | None = None
        self._normal_bars: list[tuple[QWidget, bool]] = []
        self._gauge_slots: list[_GaugeSlot] = []
        self._active = False
        self._replay_active = False
        self._replay_target_name: str | None = None

        self.action = QAction("Compact View", window)
        self.action.setCheckable(True)
        self.action.toggled.connect(self.set_compact)

        self._page = QWidget(window)
        self._page.setObjectName("compactView")
        layout = QVBoxLayout(self._page)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)

        header = QHBoxLayout()
        self._mode = QLabel("Live")
        self._mode.setObjectName("compactMode")
        header.addWidget(self._mode)
        self._target = _ElidedLabel(Qt.AlignLeft | Qt.AlignVCenter)
        self._target.setObjectName("compactTarget")
        self._target.setAccessibleName("Selected target")
        self._target.setStyleSheet(orange_label_color)
        target_font = self._target.font()
        target_font.setBold(True)
        self._target.setFont(target_font)
        header.addWidget(self._target, 1)
        stop_button = QPushButton("Emergency Stop")
        stop_button.setObjectName("compactEmergencyStop")
        stop_font = stop_button.font()
        stop_font.setBold(True)
        stop_button.setFont(stop_font)
        stop_button.setToolTip("Stop both axes of the live antenna")
        stop_button.clicked.connect(emergency_stop.click)
        self._stop_button = stop_button
        header.addWidget(stop_button)
        return_button = QPushButton("Full View")
        return_button.setObjectName("exitCompactView")
        return_button.clicked.connect(lambda: self.action.setChecked(False))
        header.addWidget(return_button)
        layout.addLayout(header)

        self._statuses: list[tuple[QLabel, QLabel]] = []
        status_row = QHBoxLayout()
        self._live_status_caption = QLabel("Live antenna")
        self._live_status_caption.hide()
        status_row.addWidget(self._live_status_caption)
        for source in status_labels:
            status = QLabel()
            status.setTextFormat(Qt.PlainText)
            self._statuses.append((source, status))
            status_row.addWidget(status)
        self._replay_tracking = _ElidedLabel(Qt.AlignRight | Qt.AlignVCenter)
        self._replay_tracking.setAccessibleName("Recorded tracking status")
        status_row.addWidget(self._replay_tracking, 1)
        layout.addLayout(status_row)

        self._axis_readings: list[tuple[str, str, QLabel, _ElidedLabel]] = []
        if axis_labels:
            layout.addLayout(self._build_axis_readings(axis_labels))

        row = QHBoxLayout()
        self._gauge_columns: list[QVBoxLayout] = []
        for caption in ("AZ", "EL"):
            column = QVBoxLayout()
            column.setSpacing(2)
            label = QLabel(caption)
            label.setTextFormat(Qt.PlainText)
            label.setAlignment(Qt.AlignCenter)
            column.addWidget(label)
            row.addLayout(column, 1)
            self._gauge_columns.append(column)
        layout.addLayout(row, 1)
        self._page.hide()

        self._status_timer = QTimer(self._page)
        self._status_timer.setInterval(250)
        self._status_timer.timeout.connect(self._refresh_status)

    def _build_axis_readings(self, axis_labels: tuple[tuple[QLabel, ...], ...]) -> QGridLayout:
        grid = QGridLayout()
        grid.setHorizontalSpacing(4)
        grid.setVerticalSpacing(1)
        for column, (short, full) in enumerate(_AXIS_COLUMNS, start=1):
            heading = QLabel(short)
            heading.setTextFormat(Qt.PlainText)
            heading.setAlignment(Qt.AlignCenter)
            heading.setObjectName(f"compact{full.replace(' ', '')}Heading")
            detail = f"{full} (degrees per second)" if full == "Rate Actual" else full
            heading.setAccessibleName(detail)
            heading.setToolTip(detail)
            grid.addWidget(heading, 0, column)
            grid.setColumnStretch(column, 3 if column in (2, 3) else 2)
        for row, (axis, sources) in enumerate(zip(("AZ", "EL"), axis_labels), start=1):
            grid.addWidget(QLabel(axis), row, 0)
            for column, ((_, full), source) in enumerate(zip(_AXIS_COLUMNS, sources), start=1):
                reading = _ElidedLabel(Qt.AlignCenter)
                reading.setObjectName(f"compact{axis}{full.replace(' ', '')}")
                reading.setAccessibleName(f"{axis} {full}")
                self._axis_readings.append((axis, full, source, reading))
                if full in _AXIS_INDICATORS:
                    reading.setFixedSize(14, 14)
                    reading.setFrameShape(QFrame.Box)
                    reading.setLineWidth(1)
                    grid.addWidget(reading, row, column, Qt.AlignCenter)
                else:
                    grid.addWidget(reading, row, column)
        return grid

    @property
    def active(self) -> bool:
        return self._active

    def set_replay_active(
        self, active: bool, *, tracking_state: str | None = None, target_name: str | None = None,
    ) -> None:
        self._replay_active = active
        self._replay_target_name = target_name if active else None
        self._mode.setText("Replay" if active else "Live")
        recorded = f"Recorded · {tracking_state.replace('_', ' ').title()}" if active and tracking_state else ""
        self._replay_tracking.set_reading(recorded, recorded)
        self._live_status_caption.setVisible(active and bool(self._statuses or self._axis_readings))
        if self._active:
            self._refresh_status()

    def _refresh_status(self) -> None:
        if self._replay_active:
            target = self._replay_target_name
        else:
            target = self._target_source.text().strip() if self._target_source is not None else None
        target = target if target and target.casefold() not in _UNAVAILABLE else "No target"
        self._target.set_reading(target, f"<p>{escape(target)}</p>")
        for source, mirror in self._statuses:
            if mirror.text() != source.text():
                mirror.setText(source.text())
            if mirror.styleSheet() != source.styleSheet():
                mirror.setStyleSheet(source.styleSheet())
        connected = self._is_connected is None or self._is_connected()
        for axis, field, source, mirror in self._axis_readings:
            value = (source.accessibleDescription() or source.text()).strip() if connected else ""
            available = value.casefold() not in _UNAVAILABLE
            display = value if available else "—"
            if field == "Rate Actual":
                display = display.removesuffix(" °/s")
            origin = "Live antenna · " if self._replay_active else ""
            detail = f"{origin}{axis} {field} · {value if available else 'Unavailable'}"
            tooltip = source.toolTip() if connected else ""
            if tooltip:
                detail += f"\n{tooltip}"
            tooltip_html = "<br>".join(escape(line) for line in detail.splitlines())
            if field in _AXIS_INDICATORS:
                mirror.set_reading("", f"<p>{tooltip_html}</p>", description=value if available else "Unavailable")
                style = source.styleSheet() if available else lightgrey_label_color
            else:
                mirror.set_reading(display, f"<p>{tooltip_html}</p>")
                style = source.styleSheet() if available else ""
            if mirror.styleSheet() != style:
                mirror.setStyleSheet(style)
        self._stop_button.setEnabled(self._emergency_stop.isEnabled())
        if self._stop_button.styleSheet() != self._emergency_stop.styleSheet():
            self._stop_button.setStyleSheet(self._emergency_stop.styleSheet())

    def set_compact(self, active: bool) -> None:
        if active == self._active:
            return
        self._active = active
        with QSignalBlocker(self.action):
            self.action.setChecked(active)
        if active:
            self._show_compact()
        else:
            self._show_normal()

    def close(self) -> None:
        """Restore the complete view and stop refreshing the compact status."""
        self.set_compact(False)

    def _show_compact(self) -> None:
        window = self._window
        self._normal_geometry = window.saveGeometry()
        self._normal_rect = window.geometry()
        self._normal_minimum = window.minimumSize()
        self._normal_focus = self._normal_view.focusWidget()
        for bar in (window.menuWidget(), window.findChild(QStatusBar, options=Qt.FindDirectChildrenOnly)):
            if bar is not None:
                self._normal_bars.append((bar, bar.isHidden()))
                bar.hide()
        self._gauge_slots = []
        for gauge in self._gauges:
            index = self._gauge_layout.indexOf(gauge)
            item = self._gauge_layout.itemAt(index)
            self._gauge_slots.append(
                _GaugeSlot(gauge, index, self._gauge_layout.stretch(index), item.alignment(),
                           gauge.isHidden(), gauge.minimumSize())
            )
        for column, gauge in zip(self._gauge_columns, self._gauges):
            gauge.setMinimumSize(min(140, gauge.minimumWidth()), min(140, gauge.minimumHeight()))
            column.addWidget(gauge, 1)
            gauge.show()

        window.takeCentralWidget()
        self._normal_view.hide()
        self._normal_view.setParent(window)
        window.setCentralWidget(self._page)
        self._page.show()
        self._refresh_status()
        self._status_timer.start()
        window.setWindowState(window.windowState() & ~(Qt.WindowMaximized | Qt.WindowFullScreen))
        window.setMinimumSize(QSize(0, 0))
        window.resize(QSize(440, 276).expandedTo(window.minimumSizeHint()))

    def _show_normal(self) -> None:
        self._status_timer.stop()
        for slot in sorted(self._gauge_slots, key=lambda slot: slot.index):
            self._gauge_layout.insertWidget(slot.index, slot.widget, slot.stretch, slot.alignment)
            slot.widget.setMinimumSize(slot.minimum_size)
            slot.widget.setVisible(not slot.hidden)
        self._gauge_slots.clear()

        window = self._window
        window.takeCentralWidget()
        self._page.hide()
        self._page.setParent(window)
        window.setCentralWidget(self._normal_view)
        self._normal_view.show()
        for bar, hidden in self._normal_bars:
            bar.setVisible(not hidden)
        self._normal_bars.clear()
        window.setMinimumSize(self._normal_minimum)
        window.restoreGeometry(self._normal_geometry)
        if not window.windowState() & (Qt.WindowMaximized | Qt.WindowFullScreen):
            window.setGeometry(self._normal_rect)
        if self._normal_focus is not None and self._normal_focus.isVisible():
            self._normal_focus.setFocus()
