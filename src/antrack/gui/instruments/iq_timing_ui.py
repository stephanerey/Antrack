"""Read-only view and CSV export for the SDR timing recorder."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from threading import Thread

import pyqtgraph as pg
from PyQt5.QtCore import QObject, QRegularExpression, Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QPalette, QRegularExpressionValidator
from PyQt5.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QVBoxLayout,
)

from antrack.core.instruments.iq_step import StepAnalysis, analyze_iq_step, read_iq_timing_csv, receiver_stamp_ns
from antrack.core.instruments.iq_timing import TimingRow, write_timing_csv


_EMPTY = "—"
_SOURCE_NAMES = {
    "simulation": "Simulation", "simulation_fallback": "Simulation (Soapy fallback)",
    "soapy": "Soapy direct", "sdrbridge_udp": "SDRBridge UDP",
}
_REASONS = {
    "complete": "Recording complete",
    "stopped": "Recording stopped",
    "stream_stopped": "SDR stopped",
    "row_limit": "Recording limit reached",
}
_FIELDS = (
    ("source", "Recorded source"),
    ("clock_domain", "Source clock domain"),
    ("timestamp_ns", "Raw source timestamp (ns)"),
    ("received_monotonic_ns", "Local monotonic receive time (ns)"),
    ("read_duration", "Local read duration (ms)"),
    ("hardware_timestamp", "Hardware origin flag"),
    ("driver_flags", "Driver flags"),
    ("first_sample_index", "First sample index"),
    ("sample_count", "Samples in block"),
    ("sample_rate_hz", "Sample rate"),
    ("average_power_dbfs", "Mean block power (dBFS)"),
    ("stream_state", "Stream state"),
)


def _value(value) -> str:
    return str(value) if value is not None else _EMPTY


class _StepResults(QObject):
    completed = pyqtSignal(object, object, object, str)


def _analyze_trace(
    signals: _StepResults,
    source: Path | tuple[TimingRow, ...],
    reference_ns: int | None,
) -> None:
    rows = ()
    try:
        rows = read_iq_timing_csv(source) if isinstance(source, Path) else source
        result = analyze_iq_step(rows, reference_monotonic_ns=reference_ns)
    except (OSError, ValueError) as exc:
        signals.completed.emit(rows, None, reference_ns, str(exc))
    else:
        signals.completed.emit(rows, result, reference_ns, "")


class RFStepDialog(QDialog):
    """Compare a power step in a recorded trace with a receiver-clock reference."""

    def __init__(self, current_trace: tuple[TimingRow, ...], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Analyze RF Step")
        self.resize(720, 555)
        self._current_trace = current_trace
        self._rows: tuple[TimingRow, ...] = ()
        self._source_name = ""
        self._busy = False
        self._results = _StepResults()
        self._results.completed.connect(self._analysis_finished, Qt.QueuedConnection)

        layout = QVBoxLayout(self)
        note = QLabel(
            "Find a sustained power change. An optional reference timestamp from the receiver computer’s "
            "monotonic clock lets you measure when the change reached the receiver. The result includes "
            "buffering and read delays.",
            self,
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        sources = QHBoxLayout()
        self.current_button = QPushButton("Use Current Trace")
        self.open_button = QPushButton("Open CSV…")
        self.trace_source = QLabel("Select a trace.")
        self.trace_source.setTextFormat(Qt.PlainText)
        self.trace_source.setWordWrap(True)
        sources.addWidget(self.current_button)
        sources.addWidget(self.open_button)
        sources.addWidget(self.trace_source, 1)
        layout.addLayout(sources)

        form = QFormLayout()
        reference_row = QHBoxLayout()
        self.reference = QLineEdit()
        self.reference.setPlaceholderText("Optional whole number")
        self.reference.setValidator(QRegularExpressionValidator(QRegularExpression(r"[0-9]{1,20}"), self))
        self.reference.setToolTip("Use a reference on the local monotonic clock recorded during this trace.")
        self.analyze_button = QPushButton("Analyze")
        reference_row.addWidget(self.reference, 1)
        reference_row.addWidget(self.analyze_button)
        form.addRow("Reference on receiver clock (ns)", reference_row)
        layout.addLayout(form)

        self.analysis_status = QLabel()
        self.analysis_status.setTextFormat(Qt.PlainText)
        self.analysis_status.setWordWrap(True)
        layout.addWidget(self.analysis_status)
        values = QFormLayout()
        self._values: dict[str, QLabel] = {}
        for key, title in (
            ("power", "Stable power before / after"),
            ("crossing", "Receiver crossing interval (ns)"),
            ("sample_index", "First changed sample index"),
            ("offset", "Observed arrival offset"),
            ("source_stamp", "Raw source clock"),
        ):
            value = QLabel(_EMPTY)
            value.setTextFormat(Qt.PlainText)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            value.setWordWrap(True)
            values.addRow(title, value)
            self._values[key] = value
        layout.addLayout(values)

        palette = self.palette()
        self._plot = pg.PlotWidget(background=palette.color(QPalette.Window))
        self._plot.setMinimumHeight(180)
        self._plot.setLabel("left", "Mean block power", units="dBFS")
        self._plot.setLabel("bottom", "Receiver time from first trace row", units="s")
        self._plot.showGrid(x=True, y=True, alpha=0.2)
        self._plot.setMenuEnabled(False)
        self._plot.getAxis("left").enableAutoSIPrefix(False)
        self._plot.getAxis("bottom").enableAutoSIPrefix(False)
        for axis in ("left", "bottom"):
            self._plot.getAxis(axis).setTextPen(palette.color(QPalette.WindowText))
        accent = palette.color(QPalette.Highlight)
        self._power = self._plot.plot(pen=pg.mkPen(accent, width=1.3), connect="finite")
        self._detected_line = pg.InfiniteLine(
            angle=90, pen=pg.mkPen(accent, width=2, style=Qt.DashLine),
            label="Detected", labelOpts={"position": 0.88, "color": palette.color(QPalette.WindowText)},
        )
        self._reference_line = pg.InfiniteLine(
            angle=90, pen=pg.mkPen(palette.color(QPalette.WindowText), width=1, style=Qt.DotLine),
            label="Reference", labelOpts={"position": 0.18, "color": palette.color(QPalette.WindowText)},
        )
        for line in (self._detected_line, self._reference_line):
            self._plot.addItem(line, ignoreBounds=True)
            line.hide()
        layout.addWidget(self._plot, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close, parent=self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for button in (
            self.current_button, self.open_button, self.analyze_button, buttons.button(QDialogButtonBox.Close),
        ):
            button.setAutoDefault(False)
        self.current_button.clicked.connect(self._use_current_trace)
        self.open_button.clicked.connect(self._open_csv)
        self.analyze_button.clicked.connect(self._reanalyze)
        self.reference.returnPressed.connect(self._reanalyze)
        self._update_buttons()
        if self._current_trace:
            self._use_current_trace()

    def _update_buttons(self) -> None:
        self.current_button.setEnabled(not self._busy and bool(self._current_trace))
        self.open_button.setEnabled(not self._busy)
        self.analyze_button.setEnabled(not self._busy and bool(self._rows))
        self.reference.setEnabled(not self._busy)

    def _use_current_trace(self) -> None:
        self._start_analysis(self._current_trace, "Current recording")

    def _open_csv(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(self, "Open IQ timing trace", "", "CSV (*.csv)")
        if filename:
            path = Path(filename)
            self._start_analysis(path, path.name)

    def _reanalyze(self) -> None:
        if self._rows:
            self._start_analysis(self._rows, self._source_name)

    def _start_analysis(self, source: Path | tuple[TimingRow, ...], source_name: str) -> None:
        if self._busy:
            return
        reference = self.reference.text()
        if reference and not self.reference.hasAcceptableInput():
            self.analysis_status.setText("Enter a nonnegative whole number of nanoseconds.")
            return
        reference_ns = int(reference) if reference else None
        if source is not self._rows:
            self._power.setData([], [])
        self._busy = True
        self._source_name = source_name
        self.trace_source.setText(source_name)
        self.analysis_status.setText("Analyzing trace…")
        self._update_buttons()
        for value in self._values.values():
            value.setText(_EMPTY)
        self._detected_line.hide()
        self._reference_line.hide()
        Thread(
            target=_analyze_trace, args=(self._results, source, reference_ns),
            daemon=True, name="Antrack RF step analysis",
        ).start()

    @pyqtSlot(object, object, object, str)
    def _analysis_finished(
        self, rows: tuple[TimingRow, ...], result: StepAnalysis | None, reference_ns: int | None, error: str,
    ) -> None:
        self._busy = False
        self._rows = rows
        self.trace_source.setText(f"{self._source_name} · {len(rows):,} rows" if rows else self._source_name)
        self._update_buttons()
        origin_ns = receiver_stamp_ns(rows[0]) if rows else None
        if origin_ns is None:
            self._power.setData([], [])
        else:
            self._power.setData(
                [(receiver_stamp_ns(row) - origin_ns) / 1e9 for row in rows],
                [row.average_power_dbfs if row.average_power_dbfs is not None else float("nan") for row in rows],
            )
        if result is None:
            self.analysis_status.setText(error)
            return
        if result.status != "accepted":
            self.analysis_status.setText(result.reason)
            return
        self.analysis_status.setText(f"RF step detected · {result.sample_rows:,} IQ blocks analyzed")
        self._values["power"].setText(
            f"{result.before_dbfs:.2f} / {result.after_dbfs:.2f} dBFS ({result.change_db:+.2f} dB)"
        )
        self._values["crossing"].setText(
            f"{result.before_receive_ns} – {result.after_receive_ns} ({result.receive_basis})"
        )
        self._values["sample_index"].setText(_value(result.after_sample_index))
        if result.arrival_offset_ms is not None:
            self._values["offset"].setText(f"{result.arrival_offset_ms:+.3f} ms from {reference_ns} ns")
        else:
            self._values["offset"].setText("Add a reference to measure the observed delay.")
        if result.source_timestamp_ns is not None:
            self._values["source_stamp"].setText(f"{result.source_timestamp_ns} ns · {result.source_clock_domain}")
        if origin_ns is not None:
            self._detected_line.setValue((result.after_receive_ns - origin_ns) / 1e9)
            self._detected_line.show()
            if reference_ns is not None:
                self._reference_line.setValue((reference_ns - origin_ns) / 1e9)
                self._reference_line.show()
            self._plot.enableAutoRange()


class IQTimingDialog(QDialog):
    """Capture a short block trace without changing SDR or scan settings."""

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.setWindowTitle("IQ Timing")
        self.setModal(False)
        self.resize(540, 390)
        self._client = client
        self._recorder = client.iq_timing

        layout = QVBoxLayout(self)
        note = QLabel(
            "Record a short block trace for a timed RF test. Raw source timestamps and local receive "
            "times can use different clocks. Live Soapy and UDP scans still use estimated timing.",
            self,
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self._status = QLabel(self)
        self._status.setTextFormat(Qt.PlainText)
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        fields = QFormLayout()
        self._values: dict[str, QLabel] = {}
        for key, label in _FIELDS:
            value = QLabel(_EMPTY, self)
            value.setTextFormat(Qt.PlainText)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            fields.addRow(label, value)
            self._values[key] = value
        layout.addLayout(fields)
        self._export_status = QLabel(self)
        self._export_status.setTextFormat(Qt.PlainText)
        self._export_status.setWordWrap(True)
        self._export_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._export_status.hide()
        layout.addWidget(self._export_status)
        layout.addStretch()

        buttons = QDialogButtonBox(QDialogButtonBox.Close, parent=self)
        self.record_button = QPushButton("Record 5 s", self)
        self.stop_button = QPushButton("Stop", self)
        self.export_button = QPushButton("Export CSV…", self)
        self.step_button = QPushButton("Analyze Step…", self)
        for button in (self.record_button, self.stop_button, self.export_button, self.step_button):
            buttons.addButton(button, QDialogButtonBox.ActionRole)
            button.setAutoDefault(False)
        buttons.button(QDialogButtonBox.Close).setAutoDefault(False)
        buttons.rejected.connect(self.reject)
        self.record_button.clicked.connect(self._record)
        self.stop_button.clicked.connect(self._stop)
        self.export_button.clicked.connect(self._export)
        self.step_button.clicked.connect(self._show_step_analysis)
        layout.addWidget(buttons)

        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._refresh)
        self.finished.connect(self._finish)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh()
        self._timer.start()

    def _finish(self) -> None:
        self._timer.stop()
        if self._recorder.status().active:
            self._recorder.stop()

    def _record(self) -> None:
        if not self._client.running:
            self._refresh()
            return
        self._export_status.hide()
        try:
            self._recorder.start()
        except (RuntimeError, ValueError) as exc:
            self._show_message(f"Could not record timing. {exc}")
        self._refresh()

    def _stop(self) -> None:
        self._recorder.stop()
        self._refresh()

    def _refresh(self) -> None:
        status = self._recorder.status()
        self.record_button.setEnabled(self._client.running and not status.active)
        self.stop_button.setEnabled(status.active)
        self.export_button.setEnabled(not status.active and status.rows > 0)
        self.step_button.setEnabled(not status.active)
        rows_text = f"{status.rows:,} {'row' if status.rows == 1 else 'rows'}"
        if status.active:
            text = f"Recording · {rows_text}"
        elif status.rows:
            reason = _REASONS.get(status.reason, "Recording ready")
            text = f"{reason} · {rows_text}"
        elif status.reason in _REASONS:
            text = f"{_REASONS[status.reason]} · no records"
        else:
            text = "Ready to record." if self._client.running else "Start the SDR to record a timing trace."
        self._status.setText(text)
        row = status.latest
        if row is None:
            for value in self._values.values():
                value.setText(_EMPTY)
            return
        block = row.block
        states = ["IQ block" if row.event == "iq" else row.event.replace("_", " ").capitalize()]
        if row.replay:
            states.append("Replay")
        if row.discontinuity:
            states.append("Discontinuity")
        if row.change_reason:
            states.append(row.change_reason.replace("_", " "))
        values = {
            "source": _SOURCE_NAMES.get(row.source, row.source),
            "clock_domain": block.clock_domain,
            "timestamp_ns": block.timestamp_ns,
            "received_monotonic_ns": block.received_monotonic_ns,
            "read_duration": f"{(row.read_completed_monotonic_ns - row.read_started_monotonic_ns) / 1_000_000:.3f}",
            "hardware_timestamp": {True: "Yes", False: "No"}.get(block.hardware_timestamp),
            "driver_flags": f"{block.driver_flags:#x}" if block.driver_flags is not None else None,
            "first_sample_index": block.first_sample_index,
            "sample_count": f"{block.sample_count:,}",
            "sample_rate_hz": f"{row.sample_rate_hz:,.0f} Hz",
            "average_power_dbfs": f"{row.average_power_dbfs:.2f}" if row.average_power_dbfs is not None else None,
            "stream_state": " · ".join(states),
        }
        for key, label in self._values.items():
            label.setText(_value(values[key]))

    def _export(self) -> None:
        if self._recorder.status().active or not (rows := self._recorder.rows()):
            return
        default_name = f"iq-timing-{datetime.now():%Y%m%d-%H%M%S}.csv"
        dialog = QFileDialog(self, "Export IQ timing")
        dialog.setAcceptMode(QFileDialog.AcceptSave)
        dialog.setNameFilter("CSV (*.csv)")
        dialog.setDefaultSuffix("csv")
        dialog.selectFile(default_name)
        try:
            files = dialog.selectedFiles() if dialog.exec_() == QDialog.Accepted else []
        finally:
            dialog.deleteLater()
        if not files:
            return
        path = Path(files[0])
        try:
            write_timing_csv(path, rows)
        except (OSError, ValueError) as exc:
            self._show_message(f"Could not export the timing trace. {exc}")
        else:
            self._show_message(f"Timing trace saved to {path}")

    def _show_message(self, message: str) -> None:
        self._export_status.setText(message)
        self._export_status.show()

    def _show_step_analysis(self) -> None:
        if self._recorder.status().active:
            return
        dialog = RFStepDialog(self._recorder.rows(), parent=self)
        try:
            dialog.exec_()
        finally:
            dialog.deleteLater()
