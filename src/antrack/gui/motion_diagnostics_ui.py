"""Read-only motion plots and pointing evidence backed by the telemetry journal."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from threading import Event, Thread
from time import monotonic

import pyqtgraph as pg
from PyQt5.QtCore import QObject, QSignalBlocker, Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QPalette
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSlider,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from antrack.core.motion_diagnostics import MotionDiagnostics, analyze_motion
from antrack.core.replay import ReplaySession
from antrack.core.telemetry import TelemetryEvent, TelemetryJournal, iter_session
from antrack.tracking.motion_pointing_model import PointingAnalysis, PointingResidual, PointingValidation, analyze_pointing


_LIVE_REFRESH_MS = 1000
_ARCHIVE_REFRESH_MS = 45
_PLAYBACK_STEPS = 10000
_CONTEXT_SECONDS = 15.0
_TABLE_ROWS = 250
_UNAVAILABLE = "—"


@dataclass(frozen=True, slots=True)
class _MotionView:
    motion: MotionDiagnostics
    archive: ReplaySession | None = None
    interval: tuple[float, float] | None = None


class _WorkerResults(QObject):
    motion = pyqtSignal(object, object, str)
    pointing = pyqtSignal(object, object, str)


def _run_local_job(key, work: Callable, cancelled: Event, emit: Callable) -> None:
    try:
        value = work(cancelled)
    except CancelledError:
        value, error = None, ""
    except Exception as exc:
        value, error = None, str(exc) or type(exc).__name__
    else:
        error = ""
    emit(key, value, error)


def _archive_interval(duration_s: float, position_s: float, window_s: float) -> tuple[float, float]:
    end_start = max(0.0, duration_s - window_s)
    start = min((position_s // window_s) * window_s, end_start)
    return start, min(duration_s, start + window_s)


def _read_archive(path: Path, archive: ReplaySession | None, position_s: float, window_s: float, cancelled: Event):
    archive = archive or ReplaySession(path, cancelled=cancelled.is_set)
    start_s, end_s = _archive_interval(archive.duration_s, position_s, window_s)
    events = archive.events_between(
        max(0.0, start_s - _CONTEXT_SECONDS),
        min(archive.duration_s, end_s + _CONTEXT_SECONDS),
        cancelled=cancelled.is_set,
    )
    motion = analyze_motion(events, origin_monotonic=archive.origin_monotonic, start_s=start_s, end_s=end_s)
    return _MotionView(motion, archive, (start_s, end_s))


def _pointing_events(
    journal: TelemetryJournal,
    live: bool,
    paths: tuple[Path, ...],
    cancelled: Event,
) -> Iterator[TelemetryEvent]:
    for path in paths:
        if path.resolve() == journal.path.resolve():
            raise ValueError("Use Live to analyze the active recording.")
        for event in iter_session(path):
            if cancelled.is_set():
                raise CancelledError()
            yield event
    if live and not cancelled.is_set():
        yield from journal.recent_events()


def _validation_events(
    paths: tuple[Path, ...], active_path: Path, cancelled: Event,
) -> Iterator[TelemetryEvent]:
    for path in paths:
        if path == active_path:
            raise ValueError("Choose a closed session for validation.")
        last = None
        for event in iter_session(path):
            if cancelled.is_set():
                raise CancelledError()
            last = event
            if event.kind in ("scan_measurement", "scan_result"):
                yield event
        if last is None or last.kind != "session" or last.payload.get("state") != "closed" or not last.valid:
            raise ValueError(f"Validation archive {path.name} is missing its closing session record.")
        yield last


def _cell(value, digits: int = 2) -> str:
    if value is None:
        return _UNAVAILABLE
    return f"{value:.{digits}f}" if isinstance(value, float) else str(value)


def _table(headers: tuple[str, ...]) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().hide()
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setAlternatingRowColors(True)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.horizontalHeader().setSectionResizeMode(table.columnCount() - 1, QHeaderView.Stretch)
    return table


def _fill_table(table: QTableWidget, rows) -> None:
    records = tuple(rows)
    if records == getattr(table, "last_records", None):
        return
    table.setUpdatesEnabled(False)
    try:
        table.clearContents()
        table.setRowCount(len(records))
        for row, values in enumerate(records):
            for column, value in enumerate(values):
                label = _cell(value)
                item = QTableWidgetItem(label)
                item.setToolTip(label)
                table.setItem(row, column, item)
        table.last_records = records
    finally:
        table.setUpdatesEnabled(True)


class MotionDiagnosticsPage(QWidget):
    """Inspect actual motion and command history in the same live and archived charts."""

    def __init__(self, *, journal: TelemetryJournal, sessions_directory: Path, parent: QWidget | None = None):
        super().__init__(parent)
        self._journal = journal
        self._sessions_directory = sessions_directory
        self._closed = False
        self._generation = 0
        self._source_path: Path | None = None
        self._archive: ReplaySession | None = None
        self._view: _MotionView | None = None
        self._source_failed = False
        self._motion_job: tuple[tuple, Event] | None = None
        self._pointing_job: tuple[int, Event] | None = None
        self._pointing_archives: tuple[Path, ...] = ()
        self._validation_archives: tuple[Path, ...] = ()
        self._command_times: tuple[float, ...] = ()
        self._cursor_s = 0.0
        self._play_epoch: tuple[float, float] | None = None
        self._follow_time_range = True

        self._results = _WorkerResults()
        self._results.motion.connect(self._motion_finished, Qt.QueuedConnection)
        self._results.pointing.connect(self._pointing_finished, Qt.QueuedConnection)
        self._live_timer = QTimer(self)
        self._live_timer.setInterval(_LIVE_REFRESH_MS)
        self._live_timer.timeout.connect(self._refresh_motion)
        self._play_timer = QTimer(self)
        self._play_timer.setInterval(_ARCHIVE_REFRESH_MS)
        self._play_timer.timeout.connect(self._advance_playback)

        self.live_button = QPushButton("Live")
        self.live_button.setCheckable(True)
        self.live_button.setChecked(True)
        self.open_button = QPushButton("Open session…")
        self.axis_combo = QComboBox()
        self.axis_combo.addItems(("AZ", "EL"))
        self.rate_mode_combo = QComboBox()
        self.rate_mode_combo.addItem("Rates (°/s)", False)
        self.rate_mode_combo.addItem("Drive setting", True)
        self.rate_mode_combo.setToolTip("Controller settings have device units. Rate traces use calibrated degrees per second.")
        self.window_combo = QComboBox()
        for label, seconds in (("30 s", 30), ("2 min", 120), ("5 min", 300), ("15 min", 900)):
            self.window_combo.addItem(label, seconds)
        self.reset_view_button = QPushButton("Reset View")
        self.reset_view_button.setToolTip("Fit the plots and resume automatic time scrolling.")
        self.source_label = QLabel("Waiting for motion telemetry")
        self.source_label.setTextFormat(Qt.PlainText)
        self.source_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.play_button = QPushButton("Play")
        self.play_slider = QSlider(Qt.Horizontal)
        self.play_slider.setRange(0, _PLAYBACK_STEPS)
        self.time_label = QLabel(_UNAVAILABLE)
        self.playback_controls = QWidget()
        playback = QHBoxLayout(self.playback_controls)
        playback.setContentsMargins(0, 0, 0, 0)
        playback.addWidget(self.play_button)
        playback.addWidget(self.play_slider, 1)
        playback.addWidget(self.time_label)
        self.playback_controls.hide()

        controls = QHBoxLayout()
        controls.addWidget(self.live_button)
        controls.addWidget(self.open_button)
        controls.addWidget(QLabel("Axis"))
        controls.addWidget(self.axis_combo)
        controls.addWidget(QLabel("Window"))
        controls.addWidget(self.window_combo)
        controls.addWidget(self.rate_mode_combo)
        controls.addWidget(self.reset_view_button)
        controls.addWidget(self.source_label, 1)
        self.pages = QTabWidget()
        self.pages.addTab(self._build_timeline(), "Timeline")
        self.pages.addTab(self._build_pointing(), "RF pointing")
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(self.playback_controls)
        layout.addWidget(self.pages, 1)

        self.live_button.clicked.connect(self.use_live)
        self.open_button.clicked.connect(self._choose_session)
        self.axis_combo.currentIndexChanged.connect(self._rescale_motion_axes)
        self.rate_mode_combo.currentIndexChanged.connect(self._rescale_motion_axes)
        self.window_combo.currentIndexChanged.connect(self._window_changed)
        self.reset_view_button.clicked.connect(self._reset_timeline_view)
        self.play_button.clicked.connect(self._toggle_playback)
        self.play_slider.valueChanged.connect(self._seek_slider)
        self.pages.currentChanged.connect(self._page_changed)

    def _build_timeline(self) -> QWidget:
        timeline = QWidget()
        background = self.palette().color(QPalette.Window)
        foreground = self.palette().color(QPalette.Text)
        accent = self.palette().color(QPalette.Link)
        self.canvas = pg.GraphicsLayoutWidget()
        self.canvas.setBackground(background)
        self.canvas.setToolTip("Scroll to zoom. Drag to pan. In Live, changing the time range holds the visible data. Reset View resumes automatic scrolling.")
        self.position_plot = self.canvas.addPlot(row=0, col=0)
        self.rate_plot = self.canvas.addPlot(row=1, col=0)
        self.error_plot = self.canvas.addPlot(row=2, col=0)
        self.command_plot = self.canvas.addPlot(row=3, col=0)
        self._plots = (self.position_plot, self.rate_plot, self.error_plot, self.command_plot)
        self._cursors = []
        for plot in self._plots:
            plot.setMenuEnabled(False)
            plot.setMouseEnabled(x=True, y=plot is not self.command_plot)
            plot.getViewBox().sigRangeChangedManually.connect(self._timeline_range_changed)
            plot.hideButtons()
            plot.showGrid(x=True, y=plot is not self.command_plot, alpha=0.2)
            plot.getAxis("left").setWidth(68)
            for axis in ("left", "bottom"):
                plot.getAxis(axis).setTextPen(foreground)
            if plot is not self.position_plot:
                plot.setXLink(self.position_plot)
            if plot is not self.command_plot:
                plot.hideAxis("bottom")
                plot.addLegend(offset=(-8, 4), colCount=2, labelTextColor=foreground)
            cursor = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen(accent))
            cursor.hide()
            plot.addItem(cursor, ignoreBounds=True)
            self._cursors.append(cursor)
        self.position_plot.setLabel("left", "Position", units="°")
        self.rate_plot.setLabel("left", "Rate", units="°/s")
        self.error_plot.setLabel("left", "Error", units="°")
        self.command_plot.setLabel("left", "Orders")
        self.command_plot.setLabel("bottom", "Elapsed", units="s")
        self.command_plot.getAxis("left").setTicks([])
        self.command_plot.getAxis("left").enableAutoSIPrefix(False)
        self.command_plot.setMinimumHeight(66)
        self.command_plot.setMaximumHeight(72)
        self.command_plot.setYRange(-0.5, 0.5, padding=0)
        actual = pg.mkPen(accent, width=1.6)
        requested = pg.mkPen(foreground, width=1.4, style=Qt.DashLine)
        self._curves = {
            "position_deg": self.position_plot.plot(pen=actual, name="Actual"),
            "setpoint_deg": self.position_plot.plot(pen=requested, name="Requested"),
            "rate_deg_s": self.rate_plot.plot(pen=actual, name="Actual"),
            "requested_rate_deg_s": self.rate_plot.plot(pen=requested, name="Requested"),
            "speed_setting": self.rate_plot.plot(pen=None, symbol="o", symbolSize=4, symbolBrush=accent),
            "error_deg": self.error_plot.plot(pen=actual, name="Command residual"),
            "target_error_deg": self.error_plot.plot(pen=requested, name="Target error"),
        }
        self._command_marks = pg.ScatterPlotItem(
            symbol="t1", size=8, brush=accent, pen=None, hoverable=True,
            tip=lambda _x, _y, detail: detail,
        )
        self.command_plot.addItem(self._command_marks)

        self.commands_table = _table(("Time (s)", "Axis", "Order", "Source", "Latency (ms)", "Drive setting", "Status"))
        self.commands_table.cellActivated.connect(self._seek_command)
        self.maneuvers_table = _table((
            "Time (s)", "Axis", "Target (°)", "Delay (s)", "Overshoot (°)", "Settling (s)",
            "Oscillations", "Final error (°)", "Evidence",
        ))
        self.repeatability_table = _table(("Axis", "Target (°)", "Approach", "Trials", "Spread (°)"))
        tables = QTabWidget()
        tables.addTab(self.commands_table, "Orders")
        tables.addTab(self.maneuvers_table, "Maneuvers")
        tables.addTab(self.repeatability_table, "Repeatability")
        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self.canvas)
        splitter.addWidget(tables)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([380, 155])
        self.motion_notes = QLabel("")
        self.motion_notes.setWordWrap(True)
        timeline_layout = QVBoxLayout(timeline)
        timeline_layout.addWidget(splitter, 1)
        timeline_layout.addWidget(self.motion_notes)
        return timeline

    def _build_pointing(self) -> QWidget:
        page = QWidget()
        self.add_pointing_button = QPushButton("Add archives…")
        self.clear_pointing_button = QPushButton("Clear archives")
        self.analyze_pointing_button = QPushButton("Analyze RF scans")
        self.pointing_status = QLabel("Analyze the current source or add archived scans for comparison.")
        self.pointing_status.setWordWrap(True)
        self.pointing_table = _table(("Finding", "Value", "Unit", "Evidence", "Required observations"))
        buttons = QHBoxLayout()
        buttons.addWidget(self.add_pointing_button)
        buttons.addWidget(self.clear_pointing_button)
        buttons.addStretch()
        buttons.addWidget(self.analyze_pointing_button)
        layout = QVBoxLayout(page)
        layout.addLayout(buttons)
        layout.addWidget(self.pointing_status)
        self.pointing_views = QTabWidget()
        self.pointing_views.addTab(self.pointing_table, "Findings")
        self.pointing_views.addTab(self._build_correction_preview(), "Correction Preview")
        self.pointing_views.addTab(self._build_independent_validation(), "Independent Validation")
        layout.addWidget(self.pointing_views, 1)
        self.add_pointing_button.clicked.connect(self._choose_pointing_archives)
        self.clear_pointing_button.clicked.connect(self._clear_pointing_archives)
        self.analyze_pointing_button.clicked.connect(self._start_pointing_job)
        self.clear_pointing_button.setEnabled(False)
        return page

    def _build_independent_validation(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        self.add_validation_button = QPushButton("Add validation archives…")
        self.clear_validation_button = QPushButton("Clear validation")
        self.run_validation_button = QPushButton("Validate model")
        controls.addWidget(self.add_validation_button)
        controls.addWidget(self.clear_validation_button)
        controls.addStretch()
        controls.addWidget(self.run_validation_button)
        layout.addLayout(controls)
        self.validation_selection = QLabel()
        self.validation_selection.setTextFormat(Qt.PlainText)
        self.validation_selection.setWordWrap(True)
        layout.addWidget(self.validation_selection)
        self.validation_summary = QLabel()
        self.validation_summary.setTextFormat(Qt.PlainText)
        self.validation_summary.setWordWrap(True)
        layout.addWidget(self.validation_summary)
        self.validation_table = _table(("UTC", "AZ (°)", "EL (°)", "Before (°)", "After (°)", "Target / scan"))
        layout.addWidget(self.validation_table, 1)
        self.add_validation_button.clicked.connect(self._choose_validation_archives)
        self.clear_validation_button.clicked.connect(self._clear_validation_archives)
        self.run_validation_button.clicked.connect(lambda: self._start_pointing_job(validate=True))
        self._update_validation_controls()
        self._show_independent_validation(None)
        return page

    def _choose_validation_archives(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(
            self, "Add closed validation sessions", str(self._sessions_directory), "Antrack sessions (*.jsonl)",
        )
        if chosen:
            paths = tuple(Path(path).resolve() for path in chosen)
            self._validation_archives = tuple(dict.fromkeys((*self._validation_archives, *paths)))
            self._update_validation_controls()
            self._show_independent_validation(None)

    def _clear_validation_archives(self) -> None:
        self._validation_archives = ()
        self._update_validation_controls()
        self._show_independent_validation(None)

    def _update_validation_controls(self) -> None:
        count = len(self._validation_archives)
        idle = self._pointing_job is None
        self.add_validation_button.setEnabled(idle)
        self.clear_validation_button.setEnabled(idle and count > 0)
        self.run_validation_button.setEnabled(idle and count > 0)
        self.validation_selection.setText(
            f"{count} validation archive{'s' if count != 1 else ''} selected."
            if count else "Choose closed sessions recorded separately from the training scans."
        )
        self.validation_selection.setToolTip("\n".join(str(path) for path in self._validation_archives))

    def _show_independent_validation(self, result: PointingValidation | None) -> None:
        if result is None:
            self.validation_summary.setText(
                "Training uses the current source and the archives added above."
                " Validation uses the closed archives selected here."
            )
            _fill_table(self.validation_table, ())
            return

        comparison = result.comparison
        if comparison is None:
            self.validation_summary.setText(" ".join(result.notes))
            _fill_table(self.validation_table, ())
            return
        rows = comparison.residuals
        sessions = f"{result.session_count} separate session{'s' if result.session_count != 1 else ''}"
        self.validation_summary.setText("\n".join((
            f"{len(rows)} of {result.scan_count} scans usable from {sessions} "
            f"at {comparison.rf_frequency_hz / 1e6:,.3f} MHz.\n"
            f"Weighted RMS error {comparison.before_rmse_deg:.3f}° before · "
            f"{comparison.after_rmse_deg:.3f}° estimated after.",
            *result.notes,
        )))
        _fill_table(self.validation_table, (
            (
                row.captured_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"), row.az_deg, row.el_deg,
                f"{row.before_deg:.3f}", f"{row.after_deg:.3f}", f"{row.target} · {row.scan_id[:12]}",
            )
            for row in rows
        ))
        for index, row in enumerate(rows):
            item = self.validation_table.item(index, self.validation_table.columnCount() - 1)
            item.setToolTip(f"Session {row.session_id}\nScan {row.scan_id}")

    def _build_correction_preview(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.correction_summary = QLabel("Analyze RF scans to preview a pointing correction.")
        self.correction_summary.setTextFormat(Qt.PlainText)
        self.correction_summary.setWordWrap(True)
        layout.addWidget(self.correction_summary)

        foreground = self.palette().color(QPalette.Text)
        accent = self.palette().color(QPalette.Link)
        self.correction_plot = pg.PlotWidget(background=self.palette().color(QPalette.Window))
        self.correction_plot.setMenuEnabled(False)
        self.correction_plot.setLabel("bottom", "Scan azimuth", units="°")
        self.correction_plot.setLabel("left", "Pointing error", units="°")
        self.correction_plot.showGrid(x=True, y=True, alpha=0.2)
        for axis in ("left", "bottom"):
            self.correction_plot.getAxis(axis).setTextPen(foreground)
            self.correction_plot.getAxis(axis).enableAutoSIPrefix(False)
        self.correction_before = pg.ScatterPlotItem(
            symbol="o", size=8, pen=pg.mkPen(foreground), brush=None,
            hoverable=True, tip=self._correction_sample_tip,
        )
        self.correction_after = pg.ScatterPlotItem(
            symbol="d", size=7, pen=None, brush=accent,
            hoverable=True, tip=self._correction_sample_tip,
        )
        self.correction_plot.addItem(self.correction_before)
        self.correction_plot.addItem(self.correction_after)

        chart = QWidget()
        chart_layout = QVBoxLayout(chart)
        chart_layout.setContentsMargins(0, 0, 0, 0)
        legend = QHBoxLayout()
        legend.addWidget(QLabel("○  Measured before"))
        estimated_key = QLabel("◆  Estimated after")
        estimated_key.setStyleSheet(f"color: {accent.name()}")
        legend.addWidget(estimated_key)
        legend.addStretch()
        chart_layout.addLayout(legend)
        chart_layout.addWidget(self.correction_plot, 1)

        self.correction_table = _table(("UTC", "AZ (°)", "EL (°)", "Before (°)", "After (°)", "Target / scan"))
        self.correction_details = QSplitter(Qt.Vertical)
        self.correction_details.addWidget(chart)
        self.correction_details.addWidget(self.correction_table)
        self.correction_details.setStretchFactor(0, 3)
        self.correction_details.setStretchFactor(1, 2)
        self.correction_details.setSizes([270, 166])
        self.correction_details.hide()
        layout.addWidget(self.correction_details, 1)
        return page

    @staticmethod
    def _correction_sample_tip(_x: float, _y: float, row: PointingResidual) -> str:
        sector = row.sector_start_deg
        return (
            f"{row.target} · {row.captured_at.astimezone(UTC):%Y-%m-%d %H:%M:%S UTC}\n"
            f"AZ {row.az_deg:.2f}° · EL {row.el_deg:.2f}°\n"
            f"Measured {row.before_deg:.3f}° · estimated {row.after_deg:.3f}°\n"
            f"Excluded azimuth sector {sector}°–{sector + 90}°\n"
            f"Scan {row.scan_id}\nSession {row.session_id}"
        )

    def _show_correction_preview(self, result: PointingAnalysis | None) -> None:
        preview = result.preview if result is not None else None
        self.correction_details.setVisible(preview is not None)
        if preview is None:
            message = "Analyze RF scans to preview a pointing correction."
            if result is not None and result.rows:
                message = f"Correction preview unavailable. {result.rows[0].detail}"
            self.correction_summary.setText(message)
            self.correction_summary.setToolTip("")
            self.correction_before.clear()
            self.correction_after.clear()
            _fill_table(self.correction_table, ())
            return

        rows = preview.residuals
        self.correction_summary.setText(
            f"Weighted RMS error {preview.before_rmse_deg:.3f}° before · "
            f"{preview.after_rmse_deg:.3f}° estimated after · "
            f"{len(rows)} scans at {preview.rf_frequency_hz / 1e6:,.3f} MHz\n"
            "Each estimate excludes the scan’s 90° azimuth sector from the fit. Read-only preview."
        )
        self.correction_summary.setToolTip(f"Pointing context {preview.pointing_context}")
        azimuth = [sample.az_deg for sample in rows]
        self.correction_before.setData(azimuth, [sample.before_deg for sample in rows], data=rows)
        self.correction_after.setData(azimuth, [sample.after_deg for sample in rows], data=rows)
        self.correction_plot.setXRange(0.0, 360.0, padding=0)
        self.correction_plot.enableAutoRange(y=True)
        _fill_table(self.correction_table, (
            (
                sample.captured_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
                sample.az_deg, sample.el_deg, f"{sample.before_deg:.3f}", f"{sample.after_deg:.3f}",
                f"{sample.target} · {sample.scan_id[:12]}",
            )
            for sample in rows
        ))
        for index, sample in enumerate(rows):
            item = self.correction_table.item(index, self.correction_table.columnCount() - 1)
            item.setToolTip(self._correction_sample_tip(0.0, 0.0, sample))

    def _choose_session(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self, "Open telemetry session", str(self._sessions_directory), "Antrack sessions (*.jsonl)",
        )
        if selected:
            self.open_session(Path(selected))

    def open_session(self, path: Path) -> None:
        """Open an archived timeline without changing the live tracking display."""
        if self._closed:
            return
        path = path.resolve()
        if path == self._journal.path.resolve():
            self.source_label.setText("Use Live for the active recording.")
            return
        self._select_source(path)

    def use_live(self) -> None:
        if not self._closed:
            self._select_source(None)

    def _select_source(self, path: Path | None) -> None:
        self._pause()
        self._generation += 1
        if self._motion_job is not None:
            self._motion_job[1].set()
        if self._pointing_job is not None:
            self._pointing_job[1].set()
        self._source_path = path
        self._archive = None
        self._view = None
        self._source_failed = False
        self._cursor_s = 0.0
        self.live_button.setChecked(path is None)
        self.source_label.setText("Waiting for motion telemetry" if path is None else f"Opening {path.name}…")
        self.source_label.setToolTip("" if path is None else str(path))
        self.playback_controls.setVisible(path is not None)
        self._set_playback_enabled(False)
        self._clear_pointing_result()
        self._reset_timeline_view()

    def _request_key(self) -> tuple:
        window_s = float(self.window_combo.currentData())
        interval = _archive_interval(self._archive.duration_s, self._cursor_s, window_s) if self._archive else None
        return self._generation, window_s, interval

    def _refresh_motion(self) -> None:
        if self._closed or self._source_failed or self._motion_job is not None or self._live_view_held():
            return
        if self.pages.currentIndex() != 0 and self._source_path is None:
            return
        key = self._request_key()
        generation, window_s, interval = key
        if self._source_path is not None:
            if self._view is not None and interval == self._view.interval:
                return
            path, archive, position = self._source_path, self._archive, self._cursor_s

            def work(cancelled: Event) -> _MotionView:
                return _read_archive(path, archive, position, window_s, cancelled)
        else:
            journal = self._journal

            def work(cancelled: Event) -> _MotionView:
                if cancelled.is_set():
                    raise CancelledError()
                events = journal.recent_events(duration_s=window_s + _CONTEXT_SECONDS)
                session = journal.latest("session")
                origin = session.received_monotonic if session is not None and session.payload.get("state") == "opened" else None
                return _MotionView(analyze_motion(events, duration_s=window_s, origin_monotonic=origin))
        cancellation = Event()
        self._motion_job = key, cancellation
        Thread(
            target=_run_local_job, args=(key, work, cancellation, self._results.motion.emit),
            name=f"MotionDiagnostics-{generation}", daemon=True,
        ).start()

    @pyqtSlot(object, object, str)
    def _motion_finished(self, key: tuple, view: _MotionView | None, error: str) -> None:
        self._motion_job = None
        if self._closed or self._live_view_held():
            return
        generation, requested_window, _ = key
        if generation == self._generation:
            if error:
                self._pause()
                self._source_failed = self._source_path is not None
                self.source_label.setText("Cannot read motion telemetry.")
                self.source_label.setToolTip(error)
                if self._source_failed:
                    self._set_playback_enabled(False)
                return
            if view is not None:
                self._archive = view.archive
                current = self._request_key()
                if requested_window == current[1] and view.interval == current[2]:
                    self._view = view
                    if self._archive is None:
                        self.source_label.setText("Live journal")
                    else:
                        self.source_label.setText(self._archive.path.name)
                        self._set_playback_enabled(self._archive.duration_s > 0.0)
                    self._draw_motion()
                    return
        self._refresh_motion()

    def _window_changed(self) -> None:
        self._view = None
        self._reset_timeline_view()

    def _page_changed(self, page: int) -> None:
        self.reset_view_button.setVisible(page == 0)
        if page == 0:
            self._refresh_motion()

    def _timeline_range_changed(self, axes: list[bool]) -> None:
        if axes[0]:
            self._follow_time_range = False
            if self._live_view_held():
                self.source_label.setText("Live journal · view held")

    def _live_view_held(self) -> bool:
        return self._source_path is None and self._view is not None and not self._follow_time_range

    def _rescale_motion_axes(self) -> None:
        for plot in (self.position_plot, self.rate_plot, self.error_plot):
            plot.getViewBox().enableAutoRange(y=True)
        self._draw_motion()

    def _reset_timeline_view(self) -> None:
        self._follow_time_range = True
        if self._source_path is None and self._view is not None:
            self.source_label.setText("Live journal")
        self._rescale_motion_axes()
        self._refresh_motion()

    def _draw_motion(self) -> None:
        data = self._view.motion if self._view is not None else None
        axis = self.axis_combo.currentText().lower()
        selected = data.axes.get(axis) if data is not None else None
        show_drive = bool(self.rate_mode_combo.currentData())
        self.rate_plot.legend.setVisible(not show_drive)
        self.rate_plot.setLabel("left", "Drive setting" if show_drive else "Rate", units=None if show_drive else "°/s")
        for name, curve in self._curves.items():
            series = getattr(selected, name, ())
            if name == "speed_setting":
                curve.setVisible(show_drive)
            elif name in ("rate_deg_s", "requested_rate_deg_s"):
                curve.setVisible(not show_drive)
            if series:
                times, values = zip(*series)
                curve.setData(times, values, connect="finite")
            else:
                curve.setData([], [])
        commands = tuple(
            item for item in (data.commands if data else ()) if item.axis in (None, axis)
        )
        self._command_marks.setData([
            {"pos": (item.time_s, 0.0), "data": f"{item.time_s:.2f} s · {item.name} · {item.source}"}
            for item in commands
        ])
        rows = commands[-_TABLE_ROWS:]
        self._command_times = tuple(item.time_s for item in rows)
        _fill_table(self.commands_table, (
            (
                item.time_s, item.axis.upper() if item.axis else "Both", item.name, item.source,
                item.latency_s * 1000 if item.latency_s is not None else None, item.speed_setting,
                "Recorded" if item.valid else "Failed",
            )
            for item in rows
        ))
        maneuvers = data.maneuvers if data is not None else ()
        _fill_table(self.maneuvers_table, (
            (
                item.command_time_s, item.axis.upper(), item.target_deg, item.delay_s, item.overshoot_deg,
                item.settling_s, item.oscillations, item.settled_error_deg, item.note,
            )
            for item in maneuvers[-_TABLE_ROWS:] if item.axis == axis
        ))
        repeatability = data.repeatability if data is not None else ()
        _fill_table(self.repeatability_table, (
            (item.axis.upper(), item.target_deg, item.direction, item.trials, item.spread_deg)
            for item in repeatability if item.axis == axis
        ))
        notes = tuple(data.notes) if data is not None else ()
        if selected is None or not (selected.position_deg or selected.setpoint_deg or selected.rate_deg_s or commands):
            notes = ("No motion samples for this axis and time window.", *notes)
        if len(commands) > _TABLE_ROWS:
            notes = (*notes, f"Orders table shows the latest {_TABLE_ROWS} records in this window.")
        self.motion_notes.setText("  •  ".join(notes))
        self.motion_notes.setToolTip("\n".join(notes))
        if data is not None and self._follow_time_range:
            interval = self._view.interval or (data.start_s, data.end_s)
            start, end = interval
            self.position_plot.setXRange(start, max(start + 0.01, end), padding=0)
        self._update_cursor()

    def _set_playback_enabled(self, enabled: bool) -> None:
        self.play_button.setEnabled(enabled)
        self.play_slider.setEnabled(enabled)
        self._update_cursor()

    def _update_cursor(self) -> None:
        for cursor in self._cursors:
            cursor.setVisible(self._archive is not None)
            cursor.setValue(self._cursor_s)
        if self._archive is None:
            self.time_label.setText(_UNAVAILABLE)
            return
        duration = self._archive.duration_s
        self.time_label.setText(f"{self._cursor_s:.1f} / {duration:.1f} s")
        steps = round(_PLAYBACK_STEPS * self._cursor_s / duration) if duration > 0.0 else 0
        with QSignalBlocker(self.play_slider):
            self.play_slider.setValue(steps)

    def _seek(self, position_s: float) -> None:
        if self._archive is None:
            return
        self._cursor_s = max(0.0, min(position_s, self._archive.duration_s))
        self._update_cursor()
        self._refresh_motion()

    def _seek_slider(self, value: int) -> None:
        if self._archive is not None:
            self._pause()
            self._seek(self._archive.duration_s * value / _PLAYBACK_STEPS)

    def _seek_command(self, row: int, _column: int) -> None:
        if self._archive is not None and 0 <= row < len(self._command_times):
            self._pause()
            self._seek(self._command_times[row])

    def _toggle_playback(self) -> None:
        if self._archive is None or self._archive.duration_s <= 0.0:
            return
        if self._play_epoch is not None:
            self._pause()
            return
        if self._cursor_s >= self._archive.duration_s:
            self._seek(0.0)
        self._play_epoch = monotonic(), self._cursor_s
        self.play_button.setText("Pause")
        self._play_timer.start()

    def _advance_playback(self) -> None:
        if self._play_epoch is not None and self._archive is not None:
            started, position = self._play_epoch
            self._seek(position + monotonic() - started)
            if self._cursor_s >= self._archive.duration_s:
                self._pause()

    def _pause(self) -> None:
        self._play_epoch = None
        self._play_timer.stop()
        self.play_button.setText("Play")

    def _clear_pointing_result(self) -> None:
        _fill_table(self.pointing_table, ())
        self._show_correction_preview(None)
        self._show_independent_validation(None)
        if self._pointing_archives:
            self.pointing_status.setText(f"{len(self._pointing_archives)} additional archive(s) selected.")
        else:
            self.pointing_status.setText("Analyze the current source or add archived scans for comparison.")
        self.pointing_status.setToolTip("")

    def _choose_pointing_archives(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(
            self, "Add scan sessions", str(self._sessions_directory), "Antrack sessions (*.jsonl)",
        )
        if chosen:
            active_path = self._journal.path.resolve()
            paths = tuple(Path(path).resolve() for path in chosen)
            self._pointing_archives = tuple(dict.fromkeys((*self._pointing_archives, *(p for p in paths if p != active_path))))
            self.clear_pointing_button.setEnabled(bool(self._pointing_archives))
            self._clear_pointing_result()
            if active_path in paths:
                self.pointing_status.setText("Use Live to include the current recording.")

    def _clear_pointing_archives(self) -> None:
        self._pointing_archives = ()
        self.clear_pointing_button.setEnabled(False)
        self._clear_pointing_result()

    def _start_pointing_job(self, *, validate: bool = False) -> None:
        if self._closed or self._pointing_job is not None:
            return
        journal, live = self._journal, self._source_path is None
        paths = self._pointing_archives
        if self._source_path is not None:
            paths = tuple(dict.fromkeys((self._source_path, *paths)))
        validation_paths = self._validation_archives if validate else ()
        generation = self._generation
        cancellation = Event()
        self._pointing_job = generation, cancellation
        self._clear_pointing_result()
        self.pointing_status.setText("Reading scan evidence…")
        self.analyze_pointing_button.setEnabled(False)
        self.add_pointing_button.setEnabled(False)
        self.clear_pointing_button.setEnabled(False)
        self._update_validation_controls()
        if validation_paths:
            self.validation_summary.setText("Reading independent scan evidence…")

        def work(cancelled: Event) -> PointingAnalysis:
            validation = (
                _validation_events(validation_paths, journal.path.resolve(), cancelled)
                if validation_paths else None
            )
            return analyze_pointing(_pointing_events(journal, live, paths, cancelled), validation_events=validation)

        Thread(
            target=_run_local_job, args=(generation, work, cancellation, self._results.pointing.emit),
            name="MotionPointingDiagnostics", daemon=True,
        ).start()

    @pyqtSlot(object, object, str)
    def _pointing_finished(self, generation: int, result: PointingAnalysis | None, error: str) -> None:
        self._pointing_job = None
        if self._closed:
            return
        self.analyze_pointing_button.setEnabled(True)
        self.add_pointing_button.setEnabled(True)
        self.clear_pointing_button.setEnabled(bool(self._pointing_archives))
        self._update_validation_controls()
        if generation != self._generation:
            return
        if result is None:
            self.pointing_status.setText("Cannot read scan evidence." if error else "No scan evidence.")
            self.pointing_status.setToolTip(error)
            if error:
                self.validation_summary.setText(error)
            return
        _fill_table(self.pointing_table, (
            (row.name, row.value, row.unit, row.status, row.detail) for row in result.rows
        ))
        self._show_correction_preview(result)
        self._show_independent_validation(result.validation)
        count = f"{result.eligible_scan_count}/{result.scan_count} scans usable"
        self.pointing_status.setText("  •  ".join((count, *result.notes)))
        self.pointing_status.setToolTip(self.pointing_status.text())

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._closed:
            self._live_timer.start()
            self._refresh_motion()

    def hideEvent(self, event) -> None:
        self._live_timer.stop()
        self._pause()
        super().hideEvent(event)

    def close_diagnostics(self) -> None:
        self._closed = True
        self._live_timer.stop()
        self._pause()
        for job in (self._motion_job, self._pointing_job):
            if job is not None:
                job[1].set()
