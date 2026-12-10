"""Calibration and pass-preview UI orchestration helpers."""

from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from math import ceil, isfinite
from threading import Event
from time import monotonic

from PyQt5.QtCore import QSignalBlocker, Qt, QTimer
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QHBoxLayout, QHeaderView, QLabel, QPushButton, QSizePolicy, QSplitter, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from antrack.core.antenna.operational_status import status_stale_timeout
from antrack.gui.widgets.calibration import CalibrationPlots
from antrack.tracking.axis_limits import axis_motion_envelope, load_repositioning_setup, resolve_mechanical_azimuth
from antrack.tracking.pass_predictions import (
    FORECAST_DAYS, SECONDS_PER_DAY, PassForecast, PassWindow, build_window_track, forecast_passes,
)
from antrack.tracking.pass_trackability import PreviewLimits, TrackabilityWindow, assess_pass_track
from antrack.tracking.reacquisition import MotionEnvelope, MotionGuarantees, MotionPose, ReacquisitionPlan, plan_reacquisition


@dataclass(frozen=True, slots=True)
class _PreviewSite:
    latitude: float
    longitude: float
    elevation: float


@dataclass(frozen=True, slots=True)
class _PreviewInputs:
    service: object
    site: _PreviewSite | None
    limits: PreviewLimits
    limits_source: str = "local"


@dataclass(frozen=True, slots=True)
class _PreviewResult:
    forecast: PassForecast | None
    track: dict
    rows: tuple[tuple[str, ...], ...] = ()
    trackability: tuple[TrackabilityWindow, ...] = ()
    timescale: object | None = None
    has_horizon: bool = False
    spacecraft: bool = False
    alternate_site: bool = False
    limits_source: str = "local"


@dataclass(frozen=True, slots=True)
class _ReacquisitionSnapshot:
    az_raw: float
    el_raw: float
    measured_monotonic: float
    envelope: MotionEnvelope
    guarantees: MotionGuarantees
    source: str
    connection: tuple[int, int]

    @property
    def identity(self) -> tuple:
        return self.az_raw, self.el_raw, self.envelope, self.guarantees, self.source, self.connection


def _plan_preview(result: _PreviewResult, snapshot: _ReacquisitionSnapshot) -> ReacquisitionPlan:
    now_min = (result.timescale.now().tt - result.track["start_tt"]) * 1440.0
    elapsed_min = (monotonic() - snapshot.measured_monotonic) / 60.0
    pose = MotionPose(snapshot.az_raw, snapshot.el_raw, now_min - elapsed_min, stationary=True)
    return plan_reacquisition(
        result.track, snapshot.envelope, pose, snapshot.guarantees, now_min=now_min,
        require_occultation=result.spacecraft,
    )


def _duration_text(seconds: float) -> str:
    hours, rest = divmod(round(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _format_forecast_rows(timescale, windows: tuple[PassWindow, ...], cancelled: Event) -> tuple[tuple[str, ...], ...]:
    rows = []
    for window in windows:
        if cancelled.is_set():
            raise CancelledError()
        day = timescale.tt_jd(window.first_tt).utc_datetime().date()

        def event_time(tt):
            if tt is None:
                return "—"
            instant = timescale.tt_jd(tt).utc_datetime()
            return instant.strftime("%H:%M:%S" if instant.date() == day else "%b %d %H:%M:%S")

        duration = _duration_text(window.duration_s) if window.duration_s is not None else "—"
        rows.append((
            day.isoformat(), event_time(window.aos_tt), event_time(window.los_tt),
            f"{window.peak_elevation_deg:.1f}°" if window.peak_elevation_deg is not None else "—", duration,
        ))
    return tuple(rows)


class CalibrationUiMixin:
    """Keep calibration tab setup out of the main composition root."""

    def _find_tab_by_title(self, tab_widget, title: str):
        wanted = (title or "").strip().lower()
        for index in range(tab_widget.count()):
            if tab_widget.tabText(index).strip().lower() == wanted:
                return tab_widget.widget(index), index
        return None, -1

    def _setup_calibration_tab(self):
        """Install the charts on the main Pass Preview tab."""
        tw = getattr(self, "tabWidget", None)
        if tw is None:
            self.logger.warning("Pass Preview tab is missing")
            return

        target_container = getattr(self, "tab_Calibration", None)
        if target_container is None:
            target_container, _ = self._find_tab_by_title(tw, "Pass Preview")
        if target_container is None:
            target_container = QWidget(tw)
            target_container.setObjectName("tab_Calibration")
            tw.addTab(target_container, "Pass Preview")
        self.tab_Calibration = target_container

        layout = target_container.layout()
        if layout is None:
            layout = QVBoxLayout(target_container)
            layout.setContentsMargins(6, 6, 6, 6)
            layout.setSpacing(6)
            target_container.setLayout(layout)

        if not hasattr(self, "calib_plots") or self.calib_plots is None:
            panels = QSplitter(Qt.Vertical, target_container)
            panels.setChildrenCollapsible(False)
            self.calib_plots = CalibrationPlots(panels)
            self.calib_plots.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            panels.addWidget(self.calib_plots)

            forecast_panel = QWidget(panels)
            forecast_layout = QVBoxLayout(forecast_panel)
            forecast_layout.setContentsMargins(6, 2, 6, 4)
            controls = QHBoxLayout()
            range_label = QLabel("Forecast range")
            self.pass_range_combo = QComboBox()
            range_label.setBuddy(self.pass_range_combo)
            for days in FORECAST_DAYS:
                self.pass_range_combo.addItem(f"{days} day" if days == 1 else f"{days} days", days)
            controls.addWidget(range_label)
            controls.addWidget(self.pass_range_combo)
            controls.addStretch(1)
            self.pass_site_label = QLabel("Active site")
            self.pass_site_button = QPushButton("Other Site...")
            self.pass_site_reset = QPushButton("Use Active Site")
            self.pass_site_reset.hide()
            controls.addWidget(self.pass_site_label)
            controls.addWidget(self.pass_site_button)
            controls.addWidget(self.pass_site_reset)
            forecast_layout.addLayout(controls)
            self.pass_forecast_status = QLabel("Select a target to forecast passes.")
            self.pass_forecast_status.setWordWrap(True)
            forecast_layout.addWidget(self.pass_forecast_status)
            self.pass_horizon_restart_notice = QLabel("Site horizon saved. Restart Antrack to use it in active-site forecasts.")
            self.pass_horizon_restart_notice.setProperty("role", "warning")
            self.pass_horizon_restart_notice.setWordWrap(True)
            self.pass_horizon_restart_notice.setVisible(getattr(self, "_site_horizon_restart_pending", False))
            forecast_layout.addWidget(self.pass_horizon_restart_notice)

            tabs = QTabWidget(forecast_panel)
            self.pass_table = self._preview_table(("Date (UTC)", "AOS", "LOS", "Max EL", "Duration"))
            self.pass_table.setObjectName("passForecastTable")
            tabs.addTab(self.pass_table, "Passes")
            assessment = QWidget(tabs)
            assessment_layout = QVBoxLayout(assessment)
            assessment_layout.setContentsMargins(6, 4, 6, 4)
            self.pass_assessment_status = QLabel("Select a pass to assess its track.")
            self.pass_assessment_status.setWordWrap(True)
            assessment_layout.addWidget(self.pass_assessment_status)
            plan_row = QHBoxLayout()
            self.pass_reacquisition_status = QLabel("Preview only · Hold. Select a pass.")
            self.pass_reacquisition_status.setObjectName("passReacquisitionStatus")
            self.pass_reacquisition_status.setTextFormat(Qt.PlainText)
            self.pass_reacquisition_status.setWordWrap(True)
            plan_row.addWidget(self.pass_reacquisition_status, 1)
            self.pass_reacquisition_refresh = QPushButton("Refresh Plan")
            self.pass_reacquisition_refresh.setObjectName("refreshPassReacquisition")
            self.pass_reacquisition_refresh.setEnabled(False)
            plan_row.addWidget(self.pass_reacquisition_refresh, 0, Qt.AlignTop)
            assessment_layout.addLayout(plan_row)
            self.pass_assessment_table = self._preview_table(("Start (UTC)", "End (UTC)", "Duration", "Status", "Reason"))
            self.pass_assessment_table.setObjectName("passTrackabilityTable")
            assessment_layout.addWidget(self.pass_assessment_table, 1)
            tabs.addTab(assessment, "Before Tracking")
            self._pass_preview_tabs = tabs
            self._pass_assessment_panel = assessment
            forecast_layout.addWidget(tabs, 1)
            panels.addWidget(forecast_panel)
            panels.setStretchFactor(0, 3)
            panels.setStretchFactor(1, 2)
            panels.setSizes([350, 220])
            layout.addWidget(panels)

        if not hasattr(self, "_calibration_timer"):
            self._calibration_timer = QTimer(self)
            self._calibration_timer.setInterval(80)
            self._calibration_timer.timeout.connect(self._poll_calibration_preview)
            self._calibration_generation = 0
            self._calibration_pending = None
            self._calibration_work = None
            self._calibration_target = None
            self._calibration_site = None
            self._calibration_step_s = 2.0
            self._pass_windows = ()
            self._reacquisition_track = None
            self._reacquisition_job = None
            self._reacquisition_attempt = None
            self._reacquisition_plan = None
            self._reacquisition_timer = QTimer(self)
            self._reacquisition_timer.setInterval(500)
            self._reacquisition_timer.timeout.connect(self._poll_reacquisition_preview)
            self.pass_reacquisition_refresh.clicked.connect(lambda: self._poll_reacquisition_preview(refresh=True))
            self._pass_preview_tabs.currentChanged.connect(self._schedule_reacquisition_preview)
            self.pass_range_combo.currentIndexChanged.connect(self._queue_pass_forecast)
            self.pass_site_button.clicked.connect(self._choose_preview_site)
            self.pass_site_reset.clicked.connect(lambda: self._set_preview_site(None))
            self.pass_table.currentCellChanged.connect(self._choose_pass)
            tw.currentChanged.connect(self._schedule_calibration_preview)
            tw.currentChanged.connect(self._schedule_reacquisition_preview)

    def _show_pending_horizon(self, pending: bool) -> None:
        self._site_horizon_restart_pending = pending
        notice = getattr(self, "pass_horizon_restart_notice", None)
        if notice is not None:
            notice.setVisible(pending)

    @staticmethod
    def _preview_table(columns) -> QTableWidget:
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.verticalHeader().hide()
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        return table

    def _choose_preview_site(self) -> None:
        observer = getattr(getattr(self, "ephem", None), "observer", None)
        site = self._calibration_site or _PreviewSite(
            getattr(observer, "latitude", None) or 0.0,
            getattr(observer, "longitude", None) or 0.0,
            getattr(observer, "altitude", None) or 0.0,
        )
        dialog = QDialog(self)
        dialog.setWindowTitle("Preview Site")
        layout = QFormLayout(dialog)

        def coordinate(label, value, bounds, decimals, suffix):
            spin = QDoubleSpinBox(dialog)
            spin.setRange(*bounds)
            spin.setDecimals(decimals)
            spin.setValue(value)
            spin.setSuffix(suffix)
            layout.addRow(label, spin)
            return spin

        latitude = coordinate("Latitude", site.latitude, (-90, 90), 6, "°")
        longitude = coordinate("Longitude", site.longitude, (-180, 180), 6, "°")
        elevation = coordinate("Altitude", site.elevation, (-500, 10000), 1, " m")
        note = QLabel("Uses a 0° horizon. The active observer and antenna stay unchanged.")
        note.setWordWrap(True)
        layout.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=dialog)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec_() == QDialog.Accepted:
            self._set_preview_site(_PreviewSite(latitude.value(), longitude.value(), elevation.value()))

    def _set_preview_site(self, site: _PreviewSite | None) -> None:
        if site == self._calibration_site:
            return
        self._calibration_site = site
        self.pass_site_label.setText("Active site" if site is None else f"Other site · {site.latitude:.4f}°, {site.longitude:.4f}°")
        self.pass_site_reset.setVisible(site is not None)
        self._queue_pass_forecast()

    def refresh_calibration_plots(self, step_s: float = 2.0):
        self.request_calibration_plot_refresh(step_s)

    def request_calibration_plot_refresh(self, step_s: float = 2.0, *, target: tuple[str, str] | None = None):
        """Queue a read-only preview for the latest selected target."""
        if not getattr(self, "ephem", None) or not self._ensure_calibration_plots_ready():
            return
        if target is not None:
            self._calibration_target = target
        self._calibration_step_s = float(step_s)
        self._queue_pass_forecast()

    def _queue_pass_forecast(self) -> None:
        if self._calibration_target is None:
            return
        self._pass_windows = ()
        self.pass_table.setRowCount(0)
        self.calib_plots.title.setText("Current / Next Pass")
        self.pass_forecast_status.setText("Forecast pending")
        self._queue_pass_preview()

    def _queue_pass_preview(self, window: PassWindow | None = None) -> None:
        self._calibration_generation += 1
        self.calib_plots.clear()
        self.pass_assessment_table.setRowCount(0)
        self.pass_assessment_status.setText("Assessment pending")
        self._reset_reacquisition_preview("Waiting for the selected pass.")
        self._calibration_pending = (
            self._calibration_generation, self._calibration_step_s, self._calibration_target,
            self.pass_range_combo.currentData(), window,
        )
        self._cancel_calibration_work()
        self._schedule_calibration_preview()

    def _choose_pass(self, row: int, _column: int, previous_row: int, _previous_column: int) -> None:
        if row != previous_row and 0 <= row < len(self._pass_windows):
            self.calib_plots.title.setText("Selected Pass")
            self._queue_pass_preview(self._pass_windows[row])

    def clear_calibration_preview(self) -> None:
        if hasattr(self, "_calibration_timer"):
            self._calibration_generation += 1
            self._calibration_pending = None
            self._cancel_calibration_work()
            self._calibration_target = None
            self._pass_windows = ()
            self.pass_table.setRowCount(0)
            self.pass_assessment_table.setRowCount(0)
            self.pass_assessment_status.setText("Select a pass to assess its track.")
            self.pass_forecast_status.setText("Select a target to forecast passes.")
            self.calib_plots.title.setText("Current / Next Pass")
            self.calib_plots.clear()
            self._reset_reacquisition_preview("Select a pass.")

    def close_calibration_preview(self) -> None:
        if hasattr(self, "_calibration_timer"):
            self._calibration_timer.stop()
            self._calibration_pending = None
            self._cancel_calibration_work()
            self._calibration_work = None
            self._reacquisition_timer.stop()
            self._reset_reacquisition_preview("Preview closed.")
            self._reacquisition_job = None

    def _cancel_calibration_work(self) -> None:
        if self._calibration_work is None:
            return
        _, future, cancelled = self._calibration_work
        cancelled.set()
        if future.cancel():
            self._calibration_work = None

    def _schedule_calibration_preview(self) -> None:
        if not hasattr(self, "_calibration_timer"):
            return
        if self._calibration_visible() and (self._calibration_pending is not None or self._calibration_work is not None):
            self._calibration_timer.start()
        else:
            self._calibration_timer.stop()

    def _calibration_visible(self) -> bool:
        return self.tabWidget.currentWidget() is self.tab_Calibration and self.tab_Calibration.isVisibleTo(self)

    def _poll_calibration_preview(self) -> None:
        if not self._calibration_visible():
            self._calibration_timer.stop()
            return
        if self._calibration_work is not None:
            generation, future, _ = self._calibration_work
            if not future.done():
                return
            self._calibration_work = None
            if generation == self._calibration_generation:
                try:
                    self._apply_calibration_track(future.result())
                except CancelledError:
                    pass
                except Exception as exc:
                    self._on_calibration_track_error(str(exc))

        if self._calibration_pending is None:
            self._calibration_timer.stop()
            return
        generation, step_s, target, days, window = self._calibration_pending
        self._calibration_pending = None
        try:
            if window is None:
                self.pass_forecast_status.setText("Calculating passes…")
            cancelled = Event()
            service = getattr(self.ephem, "service", self.ephem)
            current_limits = getattr(self, "current_axis_limits", None)
            if self._calibration_site is None and current_limits is not None:
                limits, _envelope, source = current_limits()
            else:
                limits, source = PreviewLimits.from_settings(getattr(self, "settings", {})), "local"
            inputs = _PreviewInputs(service, self._calibration_site, limits, source)
            build = partial(self._build_calibration_track, inputs=inputs)
            future = self.thread_manager.submit_task(build, step_s, target, days, window, cancelled)
            self._calibration_work = (generation, future, cancelled)
        except Exception as exc:
            self._calibration_timer.stop()
            self._on_calibration_track_error(str(exc))

    def _build_calibration_track(
        self, step_s: float, target: tuple[str, str], days: int, window: PassWindow | None, cancelled: Event,
        *, inputs: _PreviewInputs | None = None,
    ) -> _PreviewResult:
        if cancelled.is_set():
            raise CancelledError()
        service = self.ephem if inputs is None else inputs.service
        site = None if inputs is None else inputs.site
        spacecraft = target[0] == "Spacecraft"
        if site is not None:
            service = service.for_preview_observer(
                target[0], longitude_deg=site.longitude, latitude_deg=site.latitude, elevation_m=site.elevation,
            )
        timescale = service.observer.timescale
        now = timescale.now()
        forecast = None
        rows = ()
        if window is None:
            if spacecraft and site is None:
                start = now.utc_datetime()
                end = start + timedelta(days=days)
                # This worker is the only preview path that requests dated ephemerides.
                service.ensure_spacecraft_forecast(target[1], start, end)
        if site is None and (freeze := getattr(service, "for_pass_preview", None)) is not None:
            service = freeze(target[0])
        if window is None:
            forecast = forecast_passes(service, target, now, days, cancelled=cancelled.is_set)
            rows = _format_forecast_rows(timescale, forecast.windows, cancelled)
            window = next(iter(forecast.windows), None)
        if cancelled.is_set():
            raise CancelledError()
        if window is not None and spacecraft and site is None:
            ensure = getattr(service, "ensure_occultation_forecast", None)
            if ensure is not None:
                start = timescale.tt_jd(window.first_tt).utc_datetime()
                stop = timescale.tt_jd(window.last_tt).utc_datetime()
                ensure(target[1], start, stop)
        if cancelled.is_set():
            raise CancelledError()
        track = build_window_track(service, target, now, window, step_s) if window is not None else {}
        horizon = getattr(service, "horizon_profile", None)
        if track and horizon is not None:
            azimuths = list(range(361))
            track["site_horizon_el"] = horizon.elevations_at(track["az"]).tolist()
            track["polar_horizon"] = (azimuths, horizon.elevations_at(azimuths).tolist())
        limits = PreviewLimits() if inputs is None else inputs.limits
        assessment = assess_pass_track(track, limits) if track else ()
        source = "local" if inputs is None else inputs.limits_source
        return _PreviewResult(forecast, track, rows, assessment, timescale, horizon is not None, spacecraft, site is not None, source)

    def _ensure_calibration_plots_ready(self) -> bool:
        if getattr(self, "calib_plots", None):
            return True
        if hasattr(self, "logger"):
            self.logger.debug("Creating pass preview charts")
        try:
            self._setup_calibration_tab()
        except Exception as exc:
            if hasattr(self, "logger"):
                self.logger.error("Pass Preview setup failed: %s", exc)
        if not getattr(self, "calib_plots", None):
            if hasattr(self, "logger"):
                self.logger.error("Pass Preview charts are unavailable")
            return False
        return True

    def _apply_calibration_track(self, result: _PreviewResult) -> None:
        if result.forecast is not None:
            self._display_forecast(result.forecast, result.rows, result.has_horizon)
        if result.track:
            self.calib_plots.update_from_track(result.track)
        else:
            self.calib_plots.clear()
        self._display_trackability(result)
        if result.track:
            self._reacquisition_track = result
            self._schedule_reacquisition_preview()
        else:
            self._reset_reacquisition_preview("No track is available for the selected pass.")

    def _display_forecast(self, forecast: PassForecast, rows: tuple[tuple[str, ...], ...], has_horizon: bool) -> None:
        self._pass_windows = forecast.windows
        self.pass_table.setUpdatesEnabled(False)
        try:
            with QSignalBlocker(self.pass_table):
                self.pass_table.setRowCount(len(rows))
                for row, values in enumerate(rows):
                    for column, value in enumerate(values):
                        self.pass_table.setItem(row, column, QTableWidgetItem(value))
                if rows:
                    self.pass_table.setCurrentCell(0, 0)
        finally:
            self.pass_table.setUpdatesEnabled(True)

        if forecast.coverage == "missing":
            status = "No ephemeris coverage in this range."
        elif forecast.coverage == "partial":
            status = f"{len(rows)} pass{'es' if len(rows) != 1 else ''} · Partial ephemeris coverage"
        elif not forecast.windows:
            status = "No passes in this range."
        elif any(window.aos_tt is None and window.los_tt is None for window in forecast.windows):
            status = "Visibility window has no horizon crossing in the available data."
        else:
            status = f"{len(forecast.windows)} pass{'es' if len(forecast.windows) != 1 else ''}"
        status += " · Artificial horizon" if has_horizon else " · 0° horizon"
        if has_horizon:
            self.pass_forecast_status.setToolTip("AOS and LOS use the higher of the site profile and 0°.")
        else:
            self.pass_forecast_status.setToolTip("")
        if forecast.coverage_start_tt is not None and forecast.coverage_end_tt is not None:
            timescale = self.ephem.observer.timescale
            start = timescale.tt_jd(forecast.coverage_start_tt).utc_datetime()
            end = timescale.tt_jd(forecast.coverage_end_tt).utc_datetime()
            status += f" · Coverage {start:%Y-%m-%d %H:%M}–{end:%Y-%m-%d %H:%M} UTC"
        if forecast.tle_extrapolation:
            status += " · Long-range TLE extrapolation is approximate"
        self.pass_forecast_status.setText(status)

    def _display_trackability(self, result: _PreviewResult) -> None:
        table = self.pass_assessment_table
        origin = result.track.get("start_tt")
        if origin is None or not result.trackability:
            table.setRowCount(0)
            status = "No pass track to assess."
            if result.spacecraft and result.alternate_site:
                status += " Spacecraft previews at other sites require a local trajectory."
            self.pass_assessment_status.setText(status)
            return

        def utc(minutes):
            return result.timescale.tt_jd(origin + 60.0 * minutes / SECONDS_PER_DAY).utc_datetime()

        first = utc(result.trackability[0].start_min)
        last = utc(result.trackability[-1].end_min)
        source_label = "Axis travel limits" if result.limits_source == "axis" else "Local travel and forbidden sectors"
        status = f"{first:%Y-%m-%d %H:%M:%S}–{last:%H:%M:%S} UTC · {source_label}"
        table.setToolTip("Estimates use the sampled track. Acquisition, live endstops and drive speed are outside this estimate.")
        if result.spacecraft:
            occulted = result.track.get("occulted")
            if occulted is None or not any(value is not None for value in occulted):
                status += " · Occultation unavailable"
            elif any(value is None for value in occulted):
                status += " · Occultation data incomplete"
        self.pass_assessment_status.setText(status)
        table.setUpdatesEnabled(False)
        try:
            table.setRowCount(len(result.trackability))
            colors = {"Feasible": "#74e5b9", "Blocked": "#ff9dad", "Unknown": "#ffcc78"}
            for row, span in enumerate(result.trackability):
                start, end = utc(span.start_min), utc(span.end_min)
                values = (
                    start.strftime("%H:%M:%S" if start.date() == first.date() else "%b %d %H:%M:%S"),
                    end.strftime("%H:%M:%S" if end.date() == first.date() else "%b %d %H:%M:%S"),
                    _duration_text(60.0 * (span.end_min - span.start_min)), span.state, span.reason,
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    if column == 3:
                        item.setForeground(QColor(colors[span.state]))
                    table.setItem(row, column, item)
        finally:
            table.setUpdatesEnabled(True)

    def _preview_reacquisition_snapshot(self) -> tuple[_ReacquisitionSnapshot | None, str]:
        if getattr(self, "_replay_display_active", False):
            return None, "Session Replay is active."
        if self._calibration_site is not None:
            return None, "Repositioning requires the active observing site."
        axis = getattr(self, "axis_client", None)
        if axis is None or not self.has_connection() or getattr(self, "_user_requested_disconnect", False):
            return None, "Antenna is disconnected."
        observer = getattr(getattr(self, "ephem", None), "observer", None)
        coordinates = tuple(getattr(observer, field, None) for field in ("latitude", "longitude", "altitude"))
        if not all(isinstance(value, (int, float)) and isfinite(value) for value in coordinates):
            return None, "The active site is unavailable."
        mode = axis.current_mode()
        position_interval = getattr(axis, "polling_intervals", (0.2, 1.0))[0]
        reader = getattr(axis, "get_axis_driver_parameters", None)
        axis_limits, axis_reason = axis_motion_envelope(self.settings, reader() if reader is not None else None)
        setup = load_repositioning_setup(
            self.settings, getattr(mode, "value", mode), max_position_age_s=status_stale_timeout(position_interval),
            axis_limits=axis_limits, axis_reason=axis_reason,
        )
        if setup.envelope is None or setup.guarantees is None:
            return None, setup.reason
        journal = getattr(self, "telemetry", None)
        connection = journal.latest("antenna_connection") if journal is not None else None
        sample = journal.latest("antenna") if journal is not None else None
        if (connection is None or not connection.valid or connection.source != axis.backend_name
                or connection.payload.get("state") != "CONNECTED" or sample is None or not sample.valid
                or sample.source != connection.source or sample.sequence <= connection.sequence):
            return None, "No measured antenna position after the current connection."
        when = sample.measured_monotonic
        max_age = setup.guarantees.max_position_age_s
        if when is None or max_age is None or not 0 <= monotonic() - when <= max_age:
            return None, "The antenna position is stale or lacks a measurement time."
        permission = self.tracking_permission()
        if not permission.allowed:
            return None, ", ".join(permission.reasons)
        active_scan = getattr(self, "_scan_current_stage", None) in {"queued", "running", "paused", "move", "settle", "measure"}
        if (self._motion_controller_running() or active_scan or getattr(self, "_scan_repeat_pending", False)
                or getattr(self, "_tracking_start_request", None) is not None
                or any(getattr(self, "_manual_jog_state", {}).values())):
            return None, "Tracking, positioning or scanning is active."
        if not getattr(self, "preview_axes_stationary", lambda: False)():
            return None, "A fresh stopped readback is required for both axes."
        raw_az = sample.payload.get("az_uncorrected")
        raw_el = sample.payload.get("el_uncorrected")
        if not all(isinstance(angle, (float, int)) and isfinite(angle) for angle in (raw_az, raw_el)):
            return None, "Mechanical AZ and EL readings are unavailable."
        az = resolve_mechanical_azimuth(raw_az, setup.envelope.az_min_deg, setup.envelope.az_max_deg)
        if az is None:
            return None, "The measured azimuth does not establish a unique turn inside the verified limits."
        return _ReacquisitionSnapshot(
            az, raw_el, when, setup.envelope, setup.guarantees, setup.source, (id(axis), connection.sequence),
        ), ""

    def _show_reacquisition_hold(self, reason: str) -> None:
        self.pass_reacquisition_status.setText(f"Preview only · Hold. {reason}")
        self.pass_reacquisition_status.setToolTip("")

    def _reset_reacquisition_preview(self, reason: str) -> None:
        self._reacquisition_timer.stop()
        self._reacquisition_track = None
        self._reacquisition_attempt = None
        self._reacquisition_plan = None
        if self._reacquisition_job is not None and self._reacquisition_job[1].cancel():
            self._reacquisition_job = None
        self.pass_reacquisition_refresh.setEnabled(False)
        self._show_reacquisition_hold(reason)

    def _schedule_reacquisition_preview(self) -> None:
        visible = self._calibration_visible() and self._pass_preview_tabs.currentWidget() is self._pass_assessment_panel
        if visible and self._reacquisition_track is not None:
            self._reacquisition_timer.start()
            self._poll_reacquisition_preview()
        else:
            self._reacquisition_timer.stop()

    def _poll_reacquisition_preview(self, *, refresh: bool = False) -> None:
        result = self._reacquisition_track
        if result is None:
            return
        try:
            snapshot, reason = self._preview_reacquisition_snapshot()
        except (AttributeError, IndexError, TypeError, ValueError):
            snapshot, reason = None, "The live mechanical source is unavailable."
        self.pass_reacquisition_refresh.setEnabled(snapshot is not None)
        key = (self._calibration_generation, snapshot.identity) if snapshot is not None else None
        job = self._reacquisition_job
        if job is not None:
            job_key, future = job
            if future.done():
                self._reacquisition_job = None
                if job_key == key:
                    try:
                        self._reacquisition_plan = (key, future.result())
                    except Exception as exc:
                        self.logger.warning("Repositioning preview failed: %s", exc)
                        self._show_reacquisition_hold("The repositioning estimate is unavailable.")
        if snapshot is None:
            self._reacquisition_attempt = None
            self._reacquisition_plan = None
            self._show_reacquisition_hold(reason)
            return
        if self._reacquisition_job is not None:
            self.pass_reacquisition_refresh.setEnabled(False)
            if self._reacquisition_job[0] != key:
                self._show_reacquisition_hold("The antenna state changed. Waiting for the previous estimate to finish.")
            return
        if refresh or self._reacquisition_attempt != key:
            self._reacquisition_plan = None
            self._reacquisition_attempt = key
            try:
                future = self.thread_manager.submit_task(_plan_preview, result, snapshot)
            except RuntimeError:
                self._show_reacquisition_hold("The repositioning worker is unavailable.")
                return
            self._reacquisition_job = (key, future)
            self.pass_reacquisition_refresh.setEnabled(False)
            self.pass_reacquisition_status.setText("Preview only · Calculating repositioning estimate…")
            self.pass_reacquisition_status.setToolTip("")
        elif self._reacquisition_plan is not None and self._reacquisition_plan[0] == key:
            self._display_reacquisition_plan(result, snapshot, self._reacquisition_plan[1])

    def _display_reacquisition_plan(
        self, result: _PreviewResult, snapshot: _ReacquisitionSnapshot, plan: ReacquisitionPlan,
    ) -> None:
        if plan.status == "hold":
            self._show_reacquisition_hold(plan.reason)
            return
        origin = result.track["start_tt"]
        now_min = (result.timescale.now().tt - origin) * 1440.0
        deadline = plan.latest_start_min
        if not isfinite(now_min) or deadline is None or now_min > deadline:
            self._show_reacquisition_hold("The estimate has expired. Refresh the plan.")
            return

        def utc(value):
            if value is None:
                return "—"
            return f"{result.timescale.tt_jd(origin + value / 1440.0).utc_datetime():%Y-%m-%d %H:%M:%S} UTC"

        point = plan.waypoints[-1] if plan.waypoints else None
        wait_point = ""
        if point is not None:
            direction = "/".join(filter(None, (point.az_direction, point.el_direction))) or "stationary"
            wait_point = f"Wait at mechanical AZ {point.az_raw_deg:.2f}°, EL {point.el_raw_deg:.2f}° ({direction}).\n"
        label = "Reposition" if plan.status == "reposition" else "Wait at current position (no move)"
        timing = f"Estimated reacquisition {utc(plan.acquisition_min)}."
        if plan.status == "reposition":
            timing += f" Move and settle ≤{ceil(plan.move_time_upper_s)} s."
        self.pass_reacquisition_status.setText(f"Preview only · {label}.\n{wait_point}{timing}")
        self.pass_reacquisition_status.setToolTip(
            f"{plan.reason}\nLimits source: {snapshot.source}\nLatest start {utc(plan.latest_start_min)}."
            f"\nFeasible through {utc(plan.feasible_until_min)}."
        )

    def _on_calibration_track_error(self, message: str):
        self.logger.error("Pass preview failed: %s", message)
        self.pass_forecast_status.setText("Pass forecast unavailable.")
        self.pass_assessment_status.setText("Pass assessment unavailable.")
        self._reset_reacquisition_preview("The selected pass is unavailable.")
