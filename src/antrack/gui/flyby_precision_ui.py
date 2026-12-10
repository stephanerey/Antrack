"""Inspect the active flyby trajectory without requesting or changing it."""

from collections.abc import Callable
from datetime import datetime

from PyQt5.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QAbstractItemView, QFormLayout, QHBoxLayout, QLabel, QPushButton, QTableView, QVBoxLayout, QWidget,
)

from antrack.tracking.horizons_precision import FlybyDiagnostics, FlybyTable


_COLUMNS = ("Time (UTC)", "Azimuth (°)", "Elevation (°)", "RA (h)", "Dec (°)", "Distance (AU)", "Radial (km/s)")
_STATE_TEXT = {
    "idle": "Waiting for target selection",
    "loading": "Loading flyby table…",
    "partial": "Loaded · Partial coverage",
    "ready": "Loaded · Full coverage",
    "unavailable": "Flyby table unavailable",
}


def _utc_text(value: datetime) -> str:
    precision = "milliseconds" if value.microsecond else "seconds"
    return value.isoformat(sep=" ", timespec=precision).removesuffix("+00:00")


def _interval_text(first: datetime, last: datetime) -> str:
    return f"{_utc_text(first)}  →  {_utc_text(last)}"


class _FlybyTableModel(QAbstractTableModel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._table: FlybyTable | None = None

    def display_table(self, table: FlybyTable | None) -> None:
        if table is self._table:
            return
        self.beginResetModel()
        self._table = table
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() or self._table is None else len(self._table.samples)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return _COLUMNS[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or self._table is None:
            return None
        column = index.column()
        if role == Qt.TextAlignmentRole and column:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role != Qt.DisplayRole:
            return None
        if column == 0:
            return _utc_text(self._table.times_utc[index.row()])
        sample = self._table.samples[index.row()]
        values = (sample.az_deg, sample.el_deg, sample.ra_hours, sample.dec_deg,
                  sample.distance_au, sample.range_rate_km_s)
        formats = (".4f", ".4f", ".6f", ".4f", ".9f", "+.6f")
        return format(values[column - 1], formats[column - 1])


class FlybyPrecisionPage(QWidget):
    configure_requested = pyqtSignal()

    def __init__(self, diagnostics: Callable[[], FlybyDiagnostics | None], parent=None) -> None:
        super().__init__(parent)
        self._diagnostics = diagnostics
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setAccessibleName("Flyby table status")
        header.addWidget(self.status, 1)
        configure = QPushButton("Configure flyby…")
        configure.clicked.connect(self.configure_requested)
        header.addWidget(configure, 0, Qt.AlignTop)
        layout.addLayout(header)

        self._details = QWidget()
        form = QFormLayout(self._details)
        form.setContentsMargins(0, 0, 0, 0)
        form.setVerticalSpacing(4)
        self.target = self._add_summary_row(form, "Spacecraft")
        self.observer = self._add_summary_row(form, "Observer")
        self.requested = self._add_summary_row(form, "Active window (UTC)")
        self.coverage = self._add_summary_row(form, "Table coverage (UTC)")
        self.statistics = self._add_summary_row(form, "Samples")
        self.source = self._add_summary_row(form, "Source")
        layout.addWidget(self._details)

        self.model = _FlybyTableModel(self)
        self.table = QTableView()
        self.table.setAccessibleName("Loaded flyby samples")
        self.table.setModel(self.model)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setDefaultSectionSize(95)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 160)
        layout.addWidget(self.table, 1)

        self._timer = QTimer(self)
        self._timer.setInterval(750)
        self._timer.timeout.connect(self._refresh)

    @staticmethod
    def _add_summary_row(form: QFormLayout, label: str) -> QLabel:
        value = QLabel("—")
        value.setTextFormat(Qt.PlainText)
        value.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow(label, value)
        return value

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh()
        self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _refresh(self) -> None:
        diagnostics = self._diagnostics()
        table = diagnostics.table if diagnostics is not None else None
        self.model.display_table(table)
        self.table.setVisible(table is not None and bool(table.samples))
        self._details.setVisible(diagnostics is not None)
        if diagnostics is None:
            self.status.setText("Flyby precision is disabled. Configure a window and restart Antrack.")
            return

        state = _STATE_TEXT[diagnostics.state]
        if diagnostics.loading and diagnostics.state != "loading":
            state += " · Refresh in progress"
        self.status.setText(f"{state}\n{diagnostics.detail}" if diagnostics.detail else state)
        window = diagnostics.window
        target_id = diagnostics.target_id
        self.target.setText(f"{window.target} ({target_id})" if target_id else window.target)
        self.requested.setText(_interval_text(window.start_utc, window.end_utc))
        site = diagnostics.site
        self.observer.setText(
            f"{site.latitude_deg:.5f}°, {site.longitude_deg:.5f}° · {site.elevation_m:g} m"
            if site else "—"
        )
        interval = f"{diagnostics.nominal_step_s} s nominal interval"
        if table is not None and table.samples:
            self.coverage.setText(_interval_text(table.times_utc[0], table.times_utc[-1]))
            largest = f" · longest interval {table.largest_interval_s:.2f} s" if table.largest_interval_s is not None else ""
            gaps = "gap" if table.gap_count == 1 else "gaps"
            self.statistics.setText(f"{len(table.samples):,} · {interval} · {table.gap_count} {gaps}{largest}")
            self.source.setText(table.source)
        else:
            self.coverage.setText("—")
            self.statistics.setText(f"0 · {interval}")
            self.source.setText("—")
