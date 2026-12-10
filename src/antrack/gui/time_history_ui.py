"""Display and export the time synchronization history."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Error as DatabaseError
from statistics import fmean

from PyQt5.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer
from PyQt5.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QTableView, QVBoxLayout,
)
import pyqtgraph as pg


_COLUMNS = ("Time (UTC)", "Server", "Protocol", "Result", "Offset (ms)", "RTT (ms)", "Applied (ms)", "Details")
_PERIODS = (("Last hour", 1), ("Last 24 hours", 24), ("Last 7 days", 168), ("All records", None))
_PAGE_SIZE = 250


def format_ms(value: float | None, *, signed: bool = False) -> str:
    if value is None:
        return "—"
    return f"{value * 1000:+.3f}" if signed else f"{value * 1000:.3f}"


class _HistoryModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.entries = []

    def insert_entries(self, entries):
        self.beginResetModel()
        self.entries = entries
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return _COLUMNS[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        item = self.entries[index.row()]
        if role == Qt.ToolTipRole:
            return item.detail or None
        if role != Qt.DisplayRole:
            return None
        columns = (
            item.recorded_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
            item.address,
            item.protocol,
            item.status.capitalize(),
            format_ms(item.offset_s, signed=True),
            format_ms(item.rtt_s),
            format_ms(item.applied_offset_s, signed=True),
            item.detail,
        )
        return columns[index.column()]


class TimeHistoryDialog(QDialog):
    def __init__(self, history, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Time Sync History")
        self.resize(970, 610)
        self._history = history
        self._query = None
        self._action = None
        self._page = 0

        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self._period = QComboBox()
        for text, hours in _PERIODS:
            self._period.addItem(text, hours)
        self._period.setCurrentIndex(1)
        self._period.currentIndexChanged.connect(self._refresh_period)
        controls.addWidget(self._period)
        self._newer = QPushButton("Newer")
        self._older = QPushButton("Older")
        self._newer.clicked.connect(lambda: self._change_page(-1))
        self._older.clicked.connect(lambda: self._change_page(1))
        controls.addWidget(self._newer)
        controls.addWidget(self._older)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self._refresh_period)
        controls.addWidget(refresh)
        controls.addStretch(1)
        export = QPushButton("Export CSV…")
        export.clicked.connect(self._export)
        controls.addWidget(export)
        clear = QPushButton("Clear history…")
        clear.clicked.connect(self._clear)
        controls.addWidget(clear)
        layout.addLayout(controls)

        self._status = QLabel()
        layout.addWidget(self._status)
        axis = pg.DateAxisItem(orientation="bottom", utcOffset=0)
        plot = pg.PlotWidget(axisItems={"bottom": axis})
        plot.setLabel("left", "Offset", units="ms")
        plot.setLabel("bottom", "UTC")
        plot.showGrid(x=True, y=True, alpha=0.2)
        self._series = plot.plot(pen=pg.mkPen("#69caff", width=2), symbol="o", symbolSize=4)
        layout.addWidget(plot, 2)

        self._model = _HistoryModel(self)
        table = QTableView()
        table.setModel(self._model)
        table.setAlternatingRowColors(True)
        table.verticalHeader().hide()
        table.horizontalHeader().setStretchLastSection(True)
        table.setColumnWidth(0, 145)
        layout.addWidget(table, 3)

        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._collect)
        self._timer.start()
        self._refresh_period()

    def _since(self):
        hours = self._period.currentData()
        return None if hours is None else datetime.now(UTC) - timedelta(hours=hours)

    def _refresh_period(self):
        self._page = 0
        self._change_page(0)

    def _change_page(self, delta):
        self._page = max(0, self._page + delta)
        self._query = self._history.query(since=self._since(), limit=_PAGE_SIZE + 1, offset=self._page * _PAGE_SIZE)
        self._older.setEnabled(False)
        self._newer.setEnabled(False)

    def _collect(self):
        if self._query is not None and self._query.done():
            request, self._query = self._query, None
            try:
                entries = request.result()
            except (DatabaseError, OSError, RuntimeError, ValueError) as exc:
                self._status.setText(f"History unavailable · {exc}")
            else:
                self._show_entries(entries)
        if self._action is not None and self._action.done():
            request, self._action = self._action, None
            try:
                exported = request.result()
            except (DatabaseError, OSError, RuntimeError, ValueError) as exc:
                QMessageBox.warning(self, "Time Sync History", str(exc))
            else:
                if exported is None:
                    self._refresh_period()
                else:
                    self._status.setText(f"History saved to {exported}")

    def _show_entries(self, entries):
        self._older.setEnabled(len(entries) > _PAGE_SIZE)
        self._newer.setEnabled(self._page > 0)
        shown = entries[:_PAGE_SIZE]
        self._model.insert_entries(shown)
        points = sorted(
            (entry.recorded_at.timestamp(), entry.offset_s * 1000.0)
            for entry in shown if entry.offset_s is not None
        )
        if points:
            self._series.setData(*zip(*points))
            mean = f" · mean offset {fmean(value for _, value in points):+.3f} ms"
        else:
            self._series.setData([], [])
            mean = ""
        delays = [entry.rtt_s for entry in shown if entry.rtt_s is not None]
        if delays:
            mean += f" · mean RTT {1000.0 * fmean(delays):.3f} ms"
        self._status.setText(f"Page {self._page + 1} · {len(shown)} records{mean}")

    def _export(self):
        if self._action is not None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export time sync history", "time-sync.csv", "CSV (*.csv)")
        if path:
            self._action = self._history.export_csv(Path(path), since=self._since())

    def _clear(self):
        if self._action is not None:
            return
        response = QMessageBox.question(self, "Clear time sync history", "Delete all time sync history?")
        if response == QMessageBox.Yes:
            self._action = self._history.clear()
