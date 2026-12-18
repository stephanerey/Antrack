"""Scan tab wiring for Antrack."""

from __future__ import annotations

import csv
import math
import re
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import numpy as np
import pyqtgraph as pg
from PyQt5.QtCore import QEvent, QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QFileDialog,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from antrack.core.instruments.scan_measurement import MIN_SCAN_FFT_WINDOWS, RECEIVE_GUARD_S
from antrack.gui.replay_ui import block_live_command_during_replay
from antrack.gui.widgets.heatmap_widget import HeatmapWidget
from antrack.tracking.axis_limits import guarded_axis_errors
from antrack.tracking.motion_constraints import (
    constrained_azimuth_error,
    constrained_elevation_error,
    parse_forbidden_ranges,
)
from antrack.tracking.scan_cross import generate_cross_points
from antrack.tracking.scan_evidence import (
    point_approach,
    pointing_context,
    scan_point_record,
    scan_result_record,
    write_solar_result,
)
from antrack.tracking.scan_grid import generate_grid_points
from antrack.tracking.scan_peak import beam_width_at_minus_db, evaluate_profile_fit, interpolate_heatmap
from antrack.tracking.scan_results import ScanEtaEstimator, make_peak_estimate, scan_result_points
from antrack.tracking.scan_session import ScanSession
from antrack.tracking.scan_spiral import generate_spiral_points
from antrack.utils.paths import get_logs_dir
from antrack.utils.settings_schema import DEFAULT_SCAN_SETTLE_TIMEOUT_MARGIN_S, scan_settle_timeout_margin_s


_POSE_POLL_S = 0.02
_MOVE_DISPATCH_TIMEOUT_S = 10.0
_TARGET_MAX_AGE_S = 1.0
_SCAN_INTEGRATION_TOLERANCE_FACTOR = 2.0
_SCAN_REFINEMENT_PHASES = {"grid_el", "fine"}
_SCAN_INTERPOLATION_TOOLTIP = (
    "Show the interpolated map and profiles when the scan finishes. Acquisition shows measured samples."
)
_SCAN_PHASE_TEXT = {
    "move": "MOVING",
    "settle": "SETTLING",
    "measure": "ACQUISITION",
    "done": "POINT MEASURED",
    "lost": "POINT LOST",
    "waiting": "WAITING FOR NEXT SCAN",
}
_SCAN_PHASE_COLOR = {
    "move": "#82d6ff",
    "settle": "#ffce82",
    "measure": "#84e0a2",
    "error": "#ff9eaa",
    "lost": "#ee9cff",
}
_SCAN_FAILURE_HINTS = {
    "pose_blocked": "Reduce the scan span or move the scan centre farther from the travel limits.",
    "pose_gap": "Check that both antenna positions are updating before restarting.",
    "pose_stale": "Check the antenna position and, if tracking, the selected target's position before restarting.",
    "pose_unstable": "Check the requested and measured antenna positions before restarting.",
    "settle_timeout": "Check the requested and measured antenna positions before restarting.",
    "timeout": "Check that the live SDR source is supplying IQ before restarting.",
}


class _ScanPoseError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _ScanMoveBridge(QObject):
    move_requested = pyqtSignal(object)


class _ScanSaveBridge(QObject):
    save_finished = pyqtSignal(str, str)


class ScanUiMixin:
    """Populate and manage the Scan tab."""

    def setup_scan_ui(self) -> None:
        if getattr(self, "_scan_ui_ready", False):
            return
        container = getattr(self, "tab_10", None)
        if container is None:
            return
        self._scan_ui_ready = True
        root_layout = container.layout()
        if root_layout is None:
            root_layout = QVBoxLayout(container)
        self._clear_layout(root_layout)

        config_group = QGroupBox("Scan Configuration", container)
        config_layout = QGridLayout(config_group)
        self.scan_strategy_combo = QComboBox(config_group)
        self.scan_strategy_combo.addItem("GRID", "grid")
        self.scan_strategy_combo.addItem("Cross (experimental)", "cross")
        self.scan_strategy_combo.addItem("Spiral (experimental)", "spiral")
        self.scan_strategy_combo.addItem("Adaptive (experimental)", "adaptive")
        self.scan_span_spin = QDoubleSpinBox(config_group)
        self.scan_span_spin.setRange(0.1, 20.0)
        self.scan_span_spin.setValue(2.0)
        self.scan_span_spin.setSuffix(" deg")
        self.scan_step_spin = QDoubleSpinBox(config_group)
        self.scan_step_spin.setRange(0.01, 5.0)
        self.scan_step_spin.setValue(0.5)
        self.scan_step_spin.setSuffix(" deg")
        self.scan_settle_spin = QDoubleSpinBox(config_group)
        self.scan_settle_spin.setRange(0.0, 10.0)
        self.scan_settle_spin.setValue(0.2)
        self.scan_settle_spin.setSuffix(" s")
        self.scan_integration_label = QLabel(config_group)
        self.scan_integration_label.setToolTip(
            "Set Noise avg. in the SDR tab before starting the scan. "
            "Each point averages fresh IQ after the antenna settles. The duration is fixed for the scan."
        )
        self.scan_metric_combo = QComboBox(config_group)
        self.scan_metric_combo.addItem("Band power", "band_power")
        self.scan_metric_combo.addItem("Relative SNR (experimental)", "snr_relative")
        self.scan_metric_combo.addItem("Absolute SNR (experimental)", "snr_absolute")
        self.scan_center_mode_combo = QComboBox(config_group)
        self.scan_center_mode_combo.addItem("Tracking relative", "tracking_relative")
        self.scan_center_mode_combo.addItem("Current position", "current_position")
        self.scan_peak_estimator_combo = QComboBox(config_group)
        self.scan_peak_estimator_combo.addItem("Auto fit", "auto")
        self.scan_peak_estimator_combo.addItem("Best measured sample", "best_sample")
        self.scan_peak_estimator_combo.addItem("Four-point fit (experimental)", "four_point_divergence")
        self.scan_peak_estimator_combo.setToolTip(
            "Auto fit uses an interior 2D fit on GRID or Adaptive and separate 1D fits on Cross. "
            "If the peak cannot be resolved, the best sample is retained."
        )
        self.scan_strategy_info_button = QToolButton(config_group)
        self.scan_strategy_info_button.setText("i")
        self.scan_strategy_info_button.setFixedSize(18, 18)
        self.scan_strategy_info_button.setAutoRaise(True)
        self.scan_strategy_info_button.setToolTip(self._scan_strategy_info_tooltip())
        self.scan_strategy_info_button.setToolTipDuration(30000)

        self.scan_start_button = QPushButton("Start", config_group)
        self.scan_pause_button = QPushButton("Pause", config_group)
        self.scan_resume_button = QPushButton("Resume", config_group)
        self.scan_stop_button = QPushButton("Stop", config_group)
        self.scan_save_button = QPushButton("Save scan", config_group)
        self.scan_save_button.setEnabled(False)
        self.scan_auto_export_checkbox = QCheckBox("Auto export CSV", config_group)
        self.scan_interpolate_checkbox = QCheckBox("Interpolate map", config_group)
        self.scan_interpolate_checkbox.setToolTip(_SCAN_INTERPOLATION_TOOLTIP)
        self.scan_repeat_checkbox = QCheckBox("Repeat While Tracking", config_group)
        self.scan_repeat_interval_spin = QDoubleSpinBox(config_group)
        self.scan_repeat_interval_spin.setRange(1.0, 3600.0)
        self.scan_repeat_interval_spin.setValue(60.0)
        self.scan_repeat_interval_spin.setSuffix(" s")
        self.scan_repeat_checkbox.setChecked(True)
        self.scan_progress_label = QLabel("-", config_group)
        self.scan_phase_label = QLabel(config_group)
        self._set_scan_phase_label("idle")
        progress_row = QHBoxLayout()
        progress_row.addWidget(self.scan_phase_label)
        progress_row.addWidget(self.scan_progress_label, 1)
        self.scan_timing_label = QLabel(config_group)
        if getattr(self, "sdr_client", None) is not None:
            self.sdr_client.settings_changed.connect(self._refresh_scan_timing)
            self._refresh_scan_timing(self.sdr_client.snapshot_state())
        self.scan_eta_label = QLabel("Points: 0 / 0 | Elapsed: 00:00 | Remaining: calculating... | End: --", config_group)
        self.scan_eta_label.setTextFormat(Qt.PlainText)
        self.scan_eta_label.setWordWrap(True)
        self.scan_eta_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.scan_last_measurement_label = QLabel("Last measurement —", config_group)
        self.scan_last_measurement_label.setTextFormat(Qt.PlainText)
        self.scan_outcome_label = QLabel(container)
        self.scan_outcome_label.setTextFormat(Qt.PlainText)
        self.scan_outcome_label.setWordWrap(True)
        self.scan_outcome_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.scan_outcome_label.hide()
        self.scan_orbit_scan_label = QLabel("-", config_group)
        self.scan_next_wait_label = QLabel("-", config_group)
        self.scan_next_wait_bar = QProgressBar(config_group)
        self.scan_next_wait_bar.setRange(0, 100)
        self.scan_next_wait_bar.setValue(0)
        self.scan_next_wait_bar.setTextVisible(False)
        self.scan_next_wait_bar.setMinimumWidth(150)
        repeat_row = QHBoxLayout()
        repeat_row.setContentsMargins(0, 0, 0, 0)
        repeat_row.addWidget(self.scan_repeat_checkbox)
        repeat_row.addWidget(self.scan_repeat_interval_spin)
        next_wait_row = QHBoxLayout()
        next_wait_row.setContentsMargins(0, 0, 0, 0)
        next_wait_row.setSpacing(6)
        next_wait_row.addWidget(self.scan_next_wait_label)
        next_wait_row.addWidget(self.scan_next_wait_bar, 1)
        strategy_label_row = QHBoxLayout()
        strategy_label_row.setContentsMargins(0, 0, 0, 0)
        strategy_label_row.setSpacing(4)
        strategy_label_row.addWidget(QLabel("Strategy"))
        strategy_label_row.addWidget(self.scan_strategy_info_button)
        strategy_label_row.addStretch(1)

        config_layout.addLayout(strategy_label_row, 0, 0)
        config_layout.addWidget(self.scan_strategy_combo, 0, 1)
        config_layout.addWidget(QLabel("Center Mode"), 0, 2)
        config_layout.addWidget(self.scan_center_mode_combo, 0, 3)
        config_layout.addWidget(self.scan_start_button, 0, 4)
        config_layout.addWidget(self.scan_stop_button, 0, 5)
        config_layout.addWidget(QLabel("Span (deg)"), 1, 0)
        config_layout.addWidget(self.scan_span_spin, 1, 1)
        config_layout.addWidget(QLabel("Step (deg)"), 1, 2)
        config_layout.addWidget(self.scan_step_spin, 1, 3)
        config_layout.addWidget(self.scan_pause_button, 1, 4)
        config_layout.addWidget(self.scan_resume_button, 1, 5)
        config_layout.addWidget(QLabel("Settle (s)"), 2, 0)
        config_layout.addWidget(self.scan_settle_spin, 2, 1)
        config_layout.addWidget(QLabel("Noise avg. (SDR)"), 2, 2)
        config_layout.addWidget(self.scan_integration_label, 2, 3)
        config_layout.addWidget(self.scan_save_button, 2, 4, 1, 2)
        config_layout.addWidget(QLabel("Metric"), 3, 0)
        config_layout.addWidget(self.scan_metric_combo, 3, 1)
        config_layout.addWidget(QLabel("Peak Estimator"), 3, 2)
        config_layout.addWidget(self.scan_peak_estimator_combo, 3, 3)
        config_layout.addWidget(self.scan_auto_export_checkbox, 3, 4, 1, 2)
        config_layout.addWidget(QLabel("Progress"), 4, 0)
        config_layout.addLayout(progress_row, 4, 1)
        config_layout.addWidget(QLabel("Orbit Scan"), 4, 2)
        config_layout.addWidget(self.scan_orbit_scan_label, 4, 3)
        config_layout.addWidget(QLabel("Next"), 4, 4)
        config_layout.addLayout(next_wait_row, 4, 5)
        config_layout.addLayout(repeat_row, 5, 0, 1, 3)
        config_layout.addWidget(self.scan_interpolate_checkbox, 5, 3)
        config_layout.addWidget(self.scan_timing_label, 5, 4, 1, 2)
        config_layout.addWidget(self.scan_eta_label, 6, 0, 1, 4)
        config_layout.addWidget(self.scan_last_measurement_label, 6, 4, 1, 2)
        config_layout.setColumnStretch(1, 1)
        config_layout.setColumnStretch(3, 1)

        splitter = QSplitter(Qt.Horizontal, container)
        profile_thickness = 160
        profile_spacing = 6
        visual_panel = QWidget(splitter)
        self._scan_profile_thickness = profile_thickness
        self._scan_profile_spacing = profile_spacing
        self._scan_visual_panel = visual_panel
        visual_panel.installEventFilter(self)
        self.scan_vertical_plot = pg.PlotWidget(visual_panel)
        self.scan_vertical_plot.showGrid(x=True, y=True)
        self.scan_vertical_plot.setLabel("bottom", "Metric")
        self.scan_vertical_plot.setLabel("left", "Elevation", units="deg")
        self.scan_vertical_curve = self.scan_vertical_plot.plot(
            name="Elevation", pen=pg.mkPen("c"), symbol="o", symbolSize=4, symbolBrush="c", symbolPen=None,
        )
        self.scan_vertical_theoretical_marker = pg.ScatterPlotItem(
            name="Theoretical",
            symbol="t",
            size=11,
            brush=pg.mkBrush(255, 220, 120, 220),
            pen=pg.mkPen("k"),
        )
        self.scan_vertical_real_marker = pg.ScatterPlotItem(
            name="Peak Position",
            symbol="o",
            size=11,
            brush=pg.mkBrush(255, 255, 255, 220),
            pen=pg.mkPen("k"),
        )
        self.scan_vertical_plot.addItem(self.scan_vertical_theoretical_marker)
        self.scan_vertical_plot.addItem(self.scan_vertical_real_marker)
        beam_pen = pg.mkPen(255, 190, 70, width=1, style=Qt.DashLine)
        self.scan_vertical_minus3_line = pg.InfiniteLine(angle=90, movable=False, pen=beam_pen)
        self.scan_vertical_beam_left_line = pg.InfiniteLine(angle=0, movable=False, pen=beam_pen)
        self.scan_vertical_beam_right_line = pg.InfiniteLine(angle=0, movable=False, pen=beam_pen)
        for line in (
            self.scan_vertical_minus3_line,
            self.scan_vertical_beam_left_line,
            self.scan_vertical_beam_right_line,
        ):
            line.setVisible(False)
            self.scan_vertical_plot.addItem(line, ignoreBounds=True)

        self.scan_heatmap_widget = HeatmapWidget(visual_panel)
        self.scan_heatmap_widget.setMinimumSize(1, 1)
        self.scan_heatmap_widget.plot_area_changed.connect(lambda *_args: self._sync_scan_profile_margins())

        self.scan_horizontal_plot = pg.PlotWidget(visual_panel)
        self.scan_horizontal_plot.showGrid(x=True, y=True)
        self.scan_horizontal_plot.setLabel("bottom", "Azimuth", units="deg")
        self.scan_horizontal_plot.setLabel("left", "Metric")
        self.scan_horizontal_curve = self.scan_horizontal_plot.plot(
            name="Azimuth", pen=pg.mkPen("c"), symbol="o", symbolSize=4, symbolBrush="c", symbolPen=None,
        )
        self.scan_horizontal_theoretical_marker = pg.ScatterPlotItem(
            name="Theoretical",
            symbol="t",
            size=11,
            brush=pg.mkBrush(255, 220, 120, 220),
            pen=pg.mkPen("k"),
        )
        self.scan_horizontal_real_marker = pg.ScatterPlotItem(
            name="Peak Position",
            symbol="o",
            size=11,
            brush=pg.mkBrush(255, 255, 255, 220),
            pen=pg.mkPen("k"),
        )
        self.scan_horizontal_plot.addItem(self.scan_horizontal_theoretical_marker)
        self.scan_horizontal_plot.addItem(self.scan_horizontal_real_marker)
        fit_color = (238, 125, 255)
        fit_pen = pg.mkPen(*fit_color, width=2, style=Qt.DashLine)
        self.scan_horizontal_fit_curve = self.scan_horizontal_plot.plot(pen=fit_pen)
        self.scan_vertical_fit_curve = self.scan_vertical_plot.plot(pen=fit_pen)
        self.scan_horizontal_fit_marker = pg.ScatterPlotItem(symbol="d", size=11, brush=pg.mkBrush(*fit_color), pen=pg.mkPen("k"))
        self.scan_vertical_fit_marker = pg.ScatterPlotItem(symbol="d", size=11, brush=pg.mkBrush(*fit_color), pen=pg.mkPen("k"))
        self.scan_horizontal_plot.addItem(self.scan_horizontal_fit_marker)
        self.scan_vertical_plot.addItem(self.scan_vertical_fit_marker)
        for marker in (self.scan_horizontal_fit_marker, self.scan_vertical_fit_marker):
            marker.setToolTip("Fitted peak")
        for marker in (self.scan_horizontal_real_marker, self.scan_vertical_real_marker):
            marker.setToolTip("Strongest measured sample on this profile")
        for curve in (self.scan_horizontal_curve, self.scan_vertical_curve):
            curve.setToolTip("Measured samples")
        for curve in (self.scan_horizontal_fit_curve, self.scan_vertical_fit_curve):
            curve.setToolTip("Interpolated profile through the fitted peak")
        self.scan_horizontal_minus3_line = pg.InfiniteLine(angle=0, movable=False, pen=beam_pen)
        self.scan_horizontal_beam_left_line = pg.InfiniteLine(angle=90, movable=False, pen=beam_pen)
        self.scan_horizontal_beam_right_line = pg.InfiniteLine(angle=90, movable=False, pen=beam_pen)
        for line in (
            self.scan_horizontal_minus3_line,
            self.scan_horizontal_beam_left_line,
            self.scan_horizontal_beam_right_line,
        ):
            line.setVisible(False)
            self.scan_horizontal_plot.addItem(line, ignoreBounds=True)
        self._sync_scan_profile_margins()

        self.scan_detail_tabs = QTabWidget(splitter)
        self.scan_detail_tabs.setMinimumWidth(360)

        post_process_panel = QWidget(self.scan_detail_tabs)
        post_process_layout = QGridLayout(post_process_panel)
        post_process_layout.setContentsMargins(12, 12, 12, 12)
        post_process_layout.setHorizontalSpacing(10)
        post_process_layout.setVerticalSpacing(8)
        self.scan_post_strategy_value = QLabel("-", post_process_panel)
        self.scan_post_unit_value = QLabel("-", post_process_panel)
        self.scan_post_samples_value = QLabel("-", post_process_panel)
        self.scan_post_grid_value = QLabel("-", post_process_panel)
        self.scan_post_peak_detected_value = QLabel("-", post_process_panel)
        self.scan_post_interpolated_peak_value = QLabel("-", post_process_panel)
        self.scan_post_fit_quality_value = QLabel("-", post_process_panel)
        self.scan_post_el_cut_value = QLabel("-", post_process_panel)
        self.scan_post_peak_value_value = QLabel("-", post_process_panel)
        self.scan_post_az_error_value = QLabel("-", post_process_panel)
        self.scan_post_el_error_value = QLabel("-", post_process_panel)
        self.scan_post_total_error_value = QLabel("-", post_process_panel)
        self.scan_post_min_value = QLabel("-", post_process_panel)
        self.scan_post_max_value = QLabel("-", post_process_panel)
        self.scan_post_dynamic_range_value = QLabel("-", post_process_panel)
        self.scan_post_measured_az_width_value = QLabel("-", post_process_panel)
        self.scan_post_measured_el_width_value = QLabel("-", post_process_panel)
        self.scan_post_measured_az_width_value.setToolTip(
            "Width of the measured azimuth profile in antenna azimuth degrees, including the source."
        )
        self.scan_post_measured_el_width_value.setToolTip(
            "Width of the measured elevation profile, including the source."
        )
        for label in (
            self.scan_post_strategy_value,
            self.scan_post_unit_value,
            self.scan_post_samples_value,
            self.scan_post_grid_value,
            self.scan_post_peak_detected_value,
            self.scan_post_interpolated_peak_value,
            self.scan_post_fit_quality_value,
            self.scan_post_el_cut_value,
            self.scan_post_peak_value_value,
            self.scan_post_az_error_value,
            self.scan_post_el_error_value,
            self.scan_post_total_error_value,
            self.scan_post_min_value,
            self.scan_post_max_value,
            self.scan_post_dynamic_range_value,
            self.scan_post_measured_az_width_value,
            self.scan_post_measured_el_width_value,
        ):
            label.setWordWrap(True)
        post_process_layout.addWidget(QLabel("Strategy"), 0, 0)
        post_process_layout.addWidget(self.scan_post_strategy_value, 0, 1)
        post_process_layout.addWidget(QLabel("Unit"), 1, 0)
        post_process_layout.addWidget(self.scan_post_unit_value, 1, 1)
        post_process_layout.addWidget(QLabel("Samples"), 2, 0)
        post_process_layout.addWidget(self.scan_post_samples_value, 2, 1)
        post_process_layout.addWidget(QLabel("Grid"), 3, 0)
        post_process_layout.addWidget(self.scan_post_grid_value, 3, 1)
        post_process_layout.addWidget(QLabel("Measured peak"), 4, 0)
        post_process_layout.addWidget(self.scan_post_peak_detected_value, 4, 1)
        post_process_layout.addWidget(QLabel("Interpolated peak"), 5, 0)
        post_process_layout.addWidget(self.scan_post_interpolated_peak_value, 5, 1)
        post_process_layout.addWidget(QLabel("Fit Quality"), 6, 0)
        post_process_layout.addWidget(self.scan_post_fit_quality_value, 6, 1)
        post_process_layout.addWidget(QLabel("Selected peak level"), 7, 0)
        post_process_layout.addWidget(self.scan_post_peak_value_value, 7, 1)
        post_process_layout.addWidget(QLabel("AZ error"), 8, 0)
        post_process_layout.addWidget(self.scan_post_az_error_value, 8, 1)
        post_process_layout.addWidget(QLabel("EL error"), 9, 0)
        post_process_layout.addWidget(self.scan_post_el_error_value, 9, 1)
        post_process_layout.addWidget(QLabel("Total pointing error"), 10, 0)
        post_process_layout.addWidget(self.scan_post_total_error_value, 10, 1)
        post_process_layout.addWidget(QLabel("Min Value"), 11, 0)
        post_process_layout.addWidget(self.scan_post_min_value, 11, 1)
        post_process_layout.addWidget(QLabel("Max Value"), 12, 0)
        post_process_layout.addWidget(self.scan_post_max_value, 12, 1)
        post_process_layout.addWidget(QLabel("Dynamic Range"), 13, 0)
        post_process_layout.addWidget(self.scan_post_dynamic_range_value, 13, 1)
        post_process_layout.addWidget(QLabel("EL cut at AZ"), 14, 0)
        post_process_layout.addWidget(self.scan_post_el_cut_value, 14, 1)
        post_process_layout.addWidget(QLabel("Measured AZ width (-3 dB)"), 15, 0)
        post_process_layout.addWidget(self.scan_post_measured_az_width_value, 15, 1)
        post_process_layout.addWidget(QLabel("Measured EL width (-3 dB)"), 16, 0)
        post_process_layout.addWidget(self.scan_post_measured_el_width_value, 16, 1)
        self.scan_post_solar_title = QLabel("Solar-corrected beam (-3 dB)")
        self.scan_post_solar_value = QLabel()
        self.scan_post_solar_value.setWordWrap(True)
        self.scan_post_solar_title.hide()
        self.scan_post_solar_value.hide()
        post_process_layout.addWidget(self.scan_post_solar_title, 17, 0, Qt.AlignTop)
        post_process_layout.addWidget(self.scan_post_solar_value, 17, 1)
        post_process_layout.setColumnStretch(1, 1)
        post_process_layout.setRowStretch(18, 1)
        self.scan_detail_tabs.addTab(post_process_panel, "Post Process")

        history_panel = QWidget(self.scan_detail_tabs)
        history_layout = QVBoxLayout(history_panel)
        history_layout.setContentsMargins(0, 0, 0, 0)
        history_layout.setSpacing(6)
        self.scan_error_peak_mode_label = QLabel("Measured peaks", history_panel)
        history_layout.addWidget(self.scan_error_peak_mode_label)
        self.scan_az_history_plot = pg.PlotWidget(history_panel)
        self.scan_az_history_plot.addLegend()
        self.scan_az_history_plot.showGrid(x=True, y=True)
        self.scan_az_history_plot.setMinimumHeight(210)
        self.scan_az_history_plot.setLabel("bottom", "Theoretical Azimuth", units="deg")
        self.scan_az_history_plot.setLabel("left", "AZ Error", units="deg")
        self.scan_az_history_plot.setXRange(0.0, 360.0, padding=0.0)
        self.scan_az_zero_line = pg.InfiniteLine(pos=0.0, angle=0, pen=pg.mkPen((160, 160, 160), style=Qt.DashLine))
        self.scan_az_history_plot.addItem(self.scan_az_zero_line)
        self.scan_az_error_curve = self.scan_az_history_plot.plot(
            name="AZ error",
            pen=pg.mkPen("y", width=2),
            symbol="o",
            symbolSize=6,
            symbolBrush=pg.mkBrush("y"),
        )
        self.scan_el_history_plot = pg.PlotWidget(history_panel)
        self.scan_el_history_plot.addLegend()
        self.scan_el_history_plot.showGrid(x=True, y=True)
        self.scan_el_history_plot.setMinimumHeight(210)
        self.scan_el_history_plot.setLabel("bottom", "Theoretical Elevation", units="deg")
        self.scan_el_history_plot.setLabel("left", "EL Error", units="deg")
        self.scan_el_history_plot.setXRange(0.0, 90.0, padding=0.0)
        self.scan_el_zero_line = pg.InfiniteLine(pos=0.0, angle=0, pen=pg.mkPen((160, 160, 160), style=Qt.DashLine))
        self.scan_el_history_plot.addItem(self.scan_el_zero_line)
        self.scan_el_error_curve = self.scan_el_history_plot.plot(
            name="EL error",
            pen=pg.mkPen("c", width=2),
            symbol="o",
            symbolSize=6,
            symbolBrush=pg.mkBrush("c"),
        )
        history_layout.addWidget(self.scan_az_history_plot)
        history_layout.addWidget(self.scan_el_history_plot)
        self.scan_detail_tabs.addTab(history_panel, "Theoretical Error")
        splitter.addWidget(visual_panel)
        splitter.addWidget(self.scan_detail_tabs)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([960, 480])

        root_layout.addWidget(self.scan_outcome_label)
        root_layout.addWidget(config_group)
        root_layout.addWidget(splitter, 1)

        self.scan_session = ScanSession(
            thread_manager=self.thread_manager,
            move_to=self._scan_move_to,
            measure=self._scan_measure,
            wait_for_settle=self._scan_wait_for_settle,
            center_provider=self._scan_current_theoretical_center,
            telemetry_provider=self._scan_telemetry_snapshot,
            logger=self.logger.getChild("Scan"),
        )
        self._scan_move_bridge = _ScanMoveBridge(self)
        self._scan_move_bridge.move_requested.connect(self._scan_apply_move_request)
        self._scan_save_bridge = _ScanSaveBridge(self)
        self._scan_save_bridge.save_finished.connect(self._on_scan_save_finished)
        self.scan_session.progress_updated.connect(self._on_scan_progress_updated)
        self.scan_session.point_measured.connect(self._on_scan_point_measured)
        self.scan_session.completed.connect(self._on_scan_completed)
        self.scan_session.error.connect(self._on_scan_error)
        self.scan_session.state_changed.connect(self._on_scan_state_changed)

        self._scan_samples = []
        self._scan_lost_points = []
        self._scan_current_result = None
        self._scan_last_completed_result = None
        self._scan_saving_result = None
        self._scan_last_saved_path: Path | None = None
        self._scan_interpolated_heatmap = None
        self._scan_eta = ScanEtaEstimator()
        self._scan_plan_points = []
        self._scan_current_point = None
        self._scan_current_stage = "idle"
        self._scan_paused = False
        self._scan_progress_current = 0
        self._scan_progress_total = 0
        self._scan_error_history = []
        self._scan_repeat_active = False
        self._scan_repeat_pending = False
        self._scan_orbit_scan_count = 0
        self._scan_repeat_interval_s = 0.0
        self._scan_repeat_due_monotonic = 0.0
        self._scan_auto_export_session_dir: Path | None = None
        self._scan_auto_export_samples_path: Path | None = None
        self._scan_auto_export_summary_path: Path | None = None
        self._scan_auto_export_session_id: str | None = None
        self._scan_repeat_countdown_timer = QTimer(container)
        self._scan_repeat_countdown_timer.setInterval(500)
        self._scan_repeat_countdown_timer.timeout.connect(self._update_scan_repeat_countdown)
        self._scan_active_center_mode = str(self._scan_combo_value(self.scan_center_mode_combo, "tracking_relative")).strip().lower()
        self._scan_active_config = None
        self._update_scan_profile_axes(self._scan_active_center_mode == "tracking_relative")
        self._refresh_scan_path_visuals()
        QTimer.singleShot(0, self._update_scan_visual_geometry)
        self.scan_start_button.clicked.connect(self.start_scan_session)
        self.scan_pause_button.clicked.connect(self.scan_session.pause)
        self.scan_resume_button.clicked.connect(self.scan_session.resume)
        self.scan_stop_button.clicked.connect(self._stop_scan_session)
        self.scan_save_button.clicked.connect(self._save_last_completed_scan)
        self.scan_span_spin.valueChanged.connect(lambda *_args: self._update_scan_error_plot(self._scan_error_history))
        self.scan_span_spin.valueChanged.connect(lambda *_args: self._refresh_scan_path_visuals())
        self.scan_center_mode_combo.currentIndexChanged.connect(self._on_scan_preview_controls_changed)
        self.scan_metric_combo.currentIndexChanged.connect(self._on_scan_preview_controls_changed)
        self.scan_auto_export_checkbox.toggled.connect(self._on_scan_auto_export_toggled)
        self.scan_interpolate_checkbox.toggled.connect(self._on_scan_interpolate_toggled)
        sdr_average = getattr(self, "sdr_snr_average_spin", None)
        if sdr_average is not None:
            sdr_average.valueChanged.connect(lambda _value: self._refresh_scan_integration_label())
        self._refresh_scan_integration_label()

    def _refresh_scan_timing(self, source: dict) -> None:
        mode = source.get("source_mode")
        hint = ""
        if mode == "simulation":
            text = "Simulated IQ"
        elif mode == "sdrbridge_udp" and (source.get("udp_metadata") or {}).get("replay"):
            text = "UDP replay · view only"
            hint = "Switch SDRBridge to live input before scanning."
        elif mode == "soapy" and source.get("mode") != "hardware":
            text = "Soapy · no receiver"
            hint = "Connect a radio or select Simulation."
        else:
            name = "UDP" if mode == "sdrbridge_udp" else "Soapy"
            text = f"{name} · estimated timing"
            hint = (
                f"Each point discards at least {RECEIVE_GUARD_S * 1000:g} ms of IQ after settling. "
                "Timing uses local reception. Extra buffering can delay samples."
            )
        self.scan_timing_label.setText(text)
        self.scan_timing_label.setToolTip(hint)

    def _build_scan_config(self) -> dict:
        center_mode = self._scan_combo_value(self.scan_center_mode_combo, "tracking_relative")
        center_az, center_el = (0.0, 0.0) if center_mode == "tracking_relative" else self._scan_current_antenna_center()
        sdr_settings = self._scan_current_sdr_measure_settings()
        return {
            "strategy": self._scan_combo_value(self.scan_strategy_combo, "grid"),
            "center_mode": center_mode,
            "center_az_deg": center_az,
            "center_el_deg": center_el,
            "span_deg": self.scan_span_spin.value(),
            "span_az_deg": self.scan_span_spin.value(),
            "span_el_deg": self.scan_span_spin.value(),
            "step_deg": self.scan_step_spin.value(),
            "radial_step_deg": self.scan_step_spin.value(),
            "settle_s": self.scan_settle_spin.value(),
            "settle_timeout_margin_s": scan_settle_timeout_margin_s(getattr(self, "settings", {})),
            "integration_s": self._scan_noise_average_s(),
            "bandwidth_hz": sdr_settings["bandwidth_hz"],
            "band_offset_hz": sdr_settings["band_offset_hz"],
            "metric": self._scan_combo_value(self.scan_metric_combo, "band_power"),
            "peak_estimator": self._scan_combo_value(self.scan_peak_estimator_combo, "auto"),
            "coarse_span_deg": self.scan_span_spin.value(),
            "coarse_step_deg": self.scan_step_spin.value(),
            "fine_span_deg": max(0.2, self.scan_span_spin.value() / 4.0),
            "fine_step_deg": max(0.05, self.scan_step_spin.value() / 4.0),
            "grid_step_deg": max(0.05, self.scan_step_spin.value()),
        }

    @staticmethod
    def _scan_combo_value(combo: QComboBox, default: str) -> str:
        value = combo.currentData()
        if isinstance(value, str) and value:
            return value
        text = combo.currentText().strip()
        if not text:
            return default
        return text.split(" ", 1)[0].strip() or default

    @staticmethod
    def _scan_strategy_info_tooltip() -> str:
        return """
        <div style="min-width: 520px;">
          <b>Scan strategies</b>
          <p><b>GRID</b> - Measures a full AZ/EL grid, then refines the peak with an EL cut at its AZ.
          The 2D grid is retained for the map and peak fit.</p>
          <pre style="font-family: Consolas, monospace;">
EL +1  o--o--o--o--o
   +0.5 o--o--o--o--o
    0   o--o--o--o--o
   -0.5 o--o--o--o--o
   -1   o--o--o--o--o
        -1 -.5 0 +.5 +1 AZ
          </pre>
          <p><b>Cross (experimental)</b> - Measures an AZ cut through the center, then an EL cut
          at the detected AZ. Uses two 1D fits. A peak far from the initial AZ cut may be missed.</p>
          <pre style="font-family: Consolas, monospace;">
          o
          o
    o--o--X--o--o
          o
          o
          </pre>
          <p><b>Spiral (experimental)</b> - Starts near the center and expands outward.
          The sparse map bins the acquired samples and reports the best measured sample.</p>
          <pre style="font-family: Consolas, monospace;">
        o-o-o
        |   |
        o X-o
        |
        o-o-o
          </pre>
          <p><b>Adaptive (experimental)</b> - Measures a coarse grid and then a finer 2D grid
          around the best coarse point. Measures fewer points across the overall field.</p>
          <pre style="font-family: Consolas, monospace;">
    coarse:  o-----o-----o
             |     |     |
             o-----*-----o
             |   fine    |
             o--o--o--o--o
          </pre>
        </div>
        """

    def _scan_current_antenna_center(self) -> tuple[float, float]:
        antenna_state = getattr(getattr(self, "axis_client", None), "antenna", None)
        az = getattr(antenna_state, "az", None)
        el = getattr(antenna_state, "el", None)
        if isinstance(az, (int, float)) and isinstance(el, (int, float)):
            return float(az), float(el)
        tracked_object = getattr(self, "tracked_object", None)
        az = getattr(tracked_object, "az_set", 0.0)
        el = getattr(tracked_object, "el_set", 0.0)
        return float(az) if isinstance(az, (int, float)) else 0.0, float(el) if isinstance(el, (int, float)) else 0.0

    def _scan_noise_average_s(self) -> float:
        sdr_average = getattr(self, "sdr_snr_average_spin", None)
        return sdr_average.value() if sdr_average is not None else 0.0

    def _refresh_scan_integration_label(self, *, active: bool | None = None) -> None:
        if active is None:
            active = self.scan_session.is_running()
        integration_s = self._scan_active_config["integration_s"] if active else self._scan_noise_average_s()
        text = f"{integration_s:.1f} s"
        if integration_s == 0.0:
            text += f" ({MIN_SCAN_FFT_WINDOWS} FFT windows)"
        self.scan_integration_label.setText(text)

    def _scan_current_sdr_measure_settings(self) -> dict[str, float]:
        sdr_client = getattr(self, "sdr_client", None)
        center_freq_hz = float(getattr(sdr_client, "center_freq", 0.0)) if sdr_client is not None else 0.0
        receiver_freq_hz = float(getattr(sdr_client, "receiver_freq_hz", center_freq_hz)) if sdr_client is not None else center_freq_hz
        bandwidth_hz = float(max(100.0, getattr(sdr_client, "bandwidth_hz", 25_000.0))) if sdr_client is not None else 25_000.0
        return {
            "band_offset_hz": receiver_freq_hz - center_freq_hz,
            "bandwidth_hz": bandwidth_hz,
        }

    def _scan_current_theoretical_center(self) -> tuple[float, float]:
        tracked_object = getattr(self, "tracked_object", None)
        az = getattr(tracked_object, "az_theoretical_deg", None)
        el = getattr(tracked_object, "el_theoretical_deg", None)
        if not isinstance(az, (int, float)):
            az = getattr(tracked_object, "az_set", self._scan_current_antenna_center()[0])
        if not isinstance(el, (int, float)):
            el = getattr(tracked_object, "el_set", self._scan_current_antenna_center()[1])
        return float(az), float(el)

    def start_scan_session(self) -> None:
        self._start_scan_sequence(repeating=False)

    def _start_scan_sequence(self, *, repeating: bool) -> None:
        if block_live_command_during_replay(self):
            self._scan_repeat_active = False
            self._scan_repeat_pending = False
            self._cancel_scan_repeat_countdown()
            return
        if not self.scan_start_button.isEnabled():
            return
        config = self._build_scan_config()
        if not self._prepare_scan_session(config):
            self._scan_repeat_pending = False
            self._cancel_scan_repeat_countdown()
            return
        if not repeating:
            self._reset_scan_auto_export_session()
            if self.scan_auto_export_checkbox.isChecked():
                self._begin_scan_auto_export_session()
        if not repeating:
            self._scan_error_history = []
            self._scan_repeat_active = bool(self.scan_repeat_checkbox.isChecked())
            self._scan_orbit_scan_count = 0
        self._cancel_scan_repeat_countdown()
        self.scan_outcome_label.hide()
        self.scan_last_measurement_label.setText("Last measurement —")
        self._scan_orbit_scan_count += 1
        self.scan_orbit_scan_label.setText(f"{self._scan_orbit_scan_count}")
        self._scan_repeat_pending = False
        self._scan_samples = []
        self._scan_lost_points = []
        self._scan_current_result = None
        self._scan_plan_points = self._build_scan_preview_points(config)
        self._scan_current_point = None
        self._scan_current_stage = "queued"
        self._scan_progress_current = 0
        self._scan_progress_total = len(self._scan_plan_points)
        self._scan_active_config = {key: value for key, value in config.items() if not key.startswith("_scan_")}
        self._scan_active_center_mode = str(config.get("center_mode", "fixed")).strip().lower()
        target_key = config.get("_scan_target_key")
        iq_settings = config["_scan_iq_settings"]
        self._scan_report_context = {
            "target_name": target_key[2] if target_key else None,
            "target_type": target_key[1] if target_key else None,
            "pointing_context": pointing_context(getattr(self, "observer", None), self.axis_client),
            "rf_frequency_hz": iq_settings.center_frequency_hz + iq_settings.band_offset_hz,
            "bandwidth_hz": iq_settings.bandwidth_hz,
            "integration_s": iq_settings.integration_s,
            "settle_s": config["settle_s"],
        }
        self._scan_eta.reset(started_monotonic_s=time.monotonic())
        self._update_scan_eta_label(current=0, total=self._scan_progress_total)
        self._clear_scan_visuals_for_new_scan()
        self._update_scan_error_plot(self._scan_error_history)
        self._refresh_scan_path_visuals()
        self.scan_progress_label.setText(f"0/{len(self._scan_plan_points)}")
        self._scan_telemetry_id = uuid4().hex
        self._set_scan_config_controls_enabled(False)
        self._update_scan_profile_axes(self._scan_uses_tracking_relative(config))
        self.scan_session.start(config)

    def _clear_scan_visuals_for_new_scan(self) -> None:
        self.scan_heatmap_widget.clear()
        self._scan_interpolated_heatmap = None
        self._update_scan_interpolation()
        self._update_scan_profile_axes(self._scan_uses_tracking_relative(self._scan_active_config))
        self.scan_horizontal_curve.clear()
        self.scan_vertical_curve.clear()
        self._clear_scan_profile_markers()
        self._reset_scan_profile_metric_ranges()
        self._reset_scan_postprocess_summary()
        self._update_profile_beam_items([], [], [], [])

    @staticmethod
    def _format_scan_duration(seconds: float | None) -> str:
        if seconds is None or not math.isfinite(float(seconds)):
            return "calculating..."
        total_seconds = max(0, int(round(float(seconds))))
        hours, remainder = divmod(total_seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"

    def _update_scan_eta_label(self, *, current: int, total: int, snapshot: dict | None = None) -> None:
        snapshot = snapshot or {}
        elapsed_text = self._format_scan_duration(snapshot.get("elapsed_s", 0.0))
        remaining_text = self._format_scan_duration(snapshot.get("remaining_s"))
        estimated_end = snapshot.get("estimated_end_s")
        end_text = "--" if estimated_end is None else time.strftime("%H:%M:%S", time.localtime(float(estimated_end)))
        self.scan_eta_label.setText(
            f"{self._scan_point_count_text(current, total)} | Elapsed: {elapsed_text} | "
            f"Remaining: {remaining_text} | End: {end_text}"
        )

    def _scan_point_count_text(self, current: int, total: int) -> str:
        text = f"Points: {current} / {total}"
        if self._scan_active_strategy() == "grid":
            grid = sum(point.get("phase") != "grid_el" for point in getattr(self, "_scan_plan_points", ()))
            if 0 < grid < total:
                text += f" ({grid} grid + {total - grid} EL cut)"
        lost = len(getattr(self, "_scan_lost_points", ()))
        return f"{text} | Lost: {lost}" if lost else text

    def _show_interrupted_scan_progress(self) -> None:
        current = len(self._scan_samples) + len(getattr(self, "_scan_lost_points", ()))
        total = max(current, self._scan_progress_total)
        self._scan_progress_current = current
        self.scan_progress_label.setText(f"{current}/{total}")
        self.scan_eta_label.setText(self._scan_point_count_text(current, total))

    @staticmethod
    def _scan_uses_tracking_relative(config: dict | None) -> bool:
        if not isinstance(config, dict):
            return False
        mode = str(config.get("center_mode", "fixed")).strip().lower()
        return mode in {"dynamic", "follow", "orbit", "theoretical", "tracking", "tracking_relative"}

    def _update_scan_profile_axes(self, relative: bool) -> None:
        metric_name, metric_unit = self._scan_metric_axis_metadata()
        self.scan_heatmap_widget.set_axis_mode(relative=relative)
        self.scan_horizontal_plot.setLabel(
            "bottom",
            "Offset Azimuth" if relative else "Azimuth",
            units="deg",
        )
        self.scan_horizontal_plot.setLabel("left", metric_name, units=metric_unit)
        self.scan_vertical_plot.setLabel("bottom", metric_name, units=metric_unit)
        self.scan_vertical_plot.setLabel(
            "left",
            "Offset Elevation" if relative else "Elevation",
            units="deg",
        )
        self._sync_scan_profile_margins()

    def _scan_metric_axis_metadata(self, metric: str | None = None) -> tuple[str, str]:
        if metric is None:
            config = getattr(self, "_scan_active_config", None) or {}
            metric = config.get("metric")
        if metric is None:
            metric = self._scan_combo_value(self.scan_metric_combo, "band_power") if hasattr(self, "scan_metric_combo") else "band_power"
        if metric == "band_power":
            return "Power", "dBFS"
        return "SNR", "dB"

    @staticmethod
    def _format_scan_metric_value(value: float | int | None, unit: str) -> str:
        if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return "-"
        return f"{float(value):.2f} {unit}"

    @staticmethod
    def _format_scan_width_value(value: float | None) -> str:
        if value is None or not math.isfinite(float(value)):
            return "-"
        return f"{float(value):.3f}°"

    @staticmethod
    def _estimate_profile_width(xs: list[float], ys: list[float], *, drop_db: float = 3.0) -> float | None:
        beam = beam_width_at_minus_db(xs, ys, drop_db=drop_db)
        return None if beam is None else float(beam["width_deg"])

    def _update_profile_beam_items(
        self, az_xs: list[float], az_ys: list[float], el_xs: list[float], el_ys: list[float]
    ) -> None:
        az_beam = beam_width_at_minus_db(az_xs, az_ys)
        el_beam = beam_width_at_minus_db(el_xs, el_ys)
        horizontal_lines = (
            self.scan_horizontal_minus3_line,
            self.scan_horizontal_beam_left_line,
            self.scan_horizontal_beam_right_line,
        )
        vertical_lines = (
            self.scan_vertical_minus3_line,
            self.scan_vertical_beam_left_line,
            self.scan_vertical_beam_right_line,
        )
        for line in (*horizontal_lines, *vertical_lines):
            line.setVisible(False)
        if az_beam is not None:
            self.scan_horizontal_minus3_line.setPos(float(az_beam["level_db"]))
            self.scan_horizontal_beam_left_line.setPos(float(az_beam["left_deg"]))
            self.scan_horizontal_beam_right_line.setPos(float(az_beam["right_deg"]))
            for line in horizontal_lines:
                line.setVisible(True)
        if el_beam is not None:
            # The elevation profile is intentionally rotated in this UI: metric is X, elevation is Y.
            self.scan_vertical_minus3_line.setPos(float(el_beam["level_db"]))
            self.scan_vertical_beam_left_line.setPos(float(el_beam["left_deg"]))
            self.scan_vertical_beam_right_line.setPos(float(el_beam["right_deg"]))
            for line in vertical_lines:
                line.setVisible(True)

    def _sync_scan_profile_margins(self) -> None:
        try:
            heatmap_left_axis = self.scan_heatmap_widget.plot.getAxis("left")
            horizontal_left_axis = self.scan_horizontal_plot.getAxis("left")
            width = int(max(1, round(float(heatmap_left_axis.width()))))
            horizontal_left_axis.setWidth(width)
        except Exception:
            pass

    def _update_scan_visual_geometry(self) -> None:
        visual_panel = getattr(self, "_scan_visual_panel", None)
        if visual_panel is None:
            return
        profile_thickness = int(getattr(self, "_scan_profile_thickness", 160))
        profile_spacing = int(getattr(self, "_scan_profile_spacing", 6))
        rect = visual_panel.contentsRect()
        available_width = rect.width() - profile_thickness - profile_spacing
        available_height = rect.height() - profile_thickness - profile_spacing
        side = max(1, min(int(available_width), int(available_height)))
        group_width = profile_thickness + profile_spacing + side
        group_height = side + profile_spacing + profile_thickness
        origin_x = rect.x() + max(0, (rect.width() - group_width) // 2)
        origin_y = rect.y() + max(0, (rect.height() - group_height) // 2)
        try:
            self.scan_vertical_plot.setGeometry(origin_x, origin_y, profile_thickness, side)
        except Exception:
            pass
        try:
            self.scan_heatmap_widget.setGeometry(origin_x + profile_thickness + profile_spacing, origin_y, side, side)
        except Exception:
            pass
        try:
            self.scan_horizontal_plot.setGeometry(
                origin_x + profile_thickness + profile_spacing,
                origin_y + side + profile_spacing,
                side,
                profile_thickness,
            )
        except Exception:
            pass
        self._sync_scan_profile_margins()

    def _reset_scan_profile_metric_ranges(self) -> None:
        try:
            self.scan_horizontal_plot.enableAutoRange(y=True)
        except Exception:
            pass
        try:
            self.scan_vertical_plot.enableAutoRange(x=True)
        except Exception:
            pass

    def _sync_scan_profile_metric_ranges(self, az_metrics: list[float], el_metrics: list[float]) -> None:
        values = [float(value) for value in [*az_metrics, *el_metrics] if math.isfinite(value)]
        if not values:
            self._reset_scan_profile_metric_ranges()
            return
        min_value = min(values)
        max_value = max(values)
        if math.isclose(min_value, max_value, rel_tol=0.0, abs_tol=1e-9):
            pad = max(0.5, abs(min_value) * 0.1, 0.1)
            min_value -= pad
            max_value += pad
        else:
            pad = max((max_value - min_value) * 0.05, 0.1)
            min_value -= pad
            max_value += pad
        try:
            self.scan_horizontal_plot.enableAutoRange(y=False)
            self.scan_horizontal_plot.setYRange(min_value, max_value, padding=0.0)
        except Exception:
            pass
        try:
            self.scan_vertical_plot.enableAutoRange(x=False)
            self.scan_vertical_plot.setXRange(min_value, max_value, padding=0.0)
        except Exception:
            pass

    def _on_scan_preview_controls_changed(self, *_args) -> None:
        if self._scan_plan_points:
            return
        self._scan_active_center_mode = str(self._scan_combo_value(self.scan_center_mode_combo, "tracking_relative")).strip().lower()
        self._update_scan_profile_axes(self._scan_active_center_mode == "tracking_relative")
        if self._scan_current_stage in {"idle", "queued", "completed", "stopped", "error"}:
            self._refresh_scan_path_visuals()
        QTimer.singleShot(0, self._update_scan_visual_geometry)

    def _on_scan_auto_export_toggled(self, checked: bool) -> None:
        if not checked:
            self.status_bar.showMessage("Scan auto export disabled", 3000)
            return
        if self._scan_auto_export_session_dir is None and self._scan_current_stage in {"running", "paused", "queued", "measure", "move", "settle"}:
            self._begin_scan_auto_export_session()
        target = self._scan_auto_export_session_dir or (get_logs_dir() / "scan_exports")
        self.status_bar.showMessage(f"Scan auto export enabled: {target}", 5000)

    def _reset_scan_auto_export_session(self) -> None:
        self._scan_auto_export_session_dir = None
        self._scan_auto_export_samples_path = None
        self._scan_auto_export_summary_path = None
        self._scan_auto_export_session_id = None

    def _begin_scan_auto_export_session(self) -> None:
        session_id = time.strftime("%Y%m%d_%H%M%S")
        export_root = get_logs_dir() / "scan_exports"
        session_dir = export_root / f"scan_{session_id}"
        suffix = 1
        while session_dir.exists():
            suffix += 1
            session_dir = export_root / f"scan_{session_id}_{suffix}"
        session_dir.mkdir(parents=True, exist_ok=True)
        self._scan_auto_export_session_dir = session_dir
        self._scan_auto_export_samples_path = session_dir / "scan_samples.csv"
        self._scan_auto_export_summary_path = session_dir / "scan_summary.csv"
        self._scan_auto_export_session_id = session_id
        self.status_bar.showMessage(f"Scan auto export started: {session_dir}", 5000)

    @staticmethod
    def _append_csv_row(path: Path, fieldnames: list[str], row: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        file_exists = path.exists()
        with path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            if not file_exists:
                writer.writeheader()
            writer.writerow({name: row.get(name, "") for name in fieldnames})
            handle.flush()

    @staticmethod
    def _scan_sample_csv_fieldnames() -> list[str]:
        return [
            "session_id", "scan_id", "sample_index", "strategy", "center_mode", "metric",
            "span_deg", "step_deg", "az", "el", "value", "timestamp", "phase", "axis",
            "theoretical_az", "theoretical_el", "offset_az", "offset_el",
            "relative_az_deg", "relative_el_deg", "iq_time_source",
            "status", "attempts", "failure_code", "failure_message",
        ]

    @staticmethod
    def _scan_sample_csv_row(
        sample: dict, *, config: dict, session_id: str, scan_id: int, sample_index: int
    ) -> dict:
        return {
            "session_id": session_id,
            "scan_id": scan_id,
            "sample_index": sample_index,
            "strategy": config.get("strategy", ""),
            "center_mode": config.get("center_mode", ""),
            "metric": config.get("metric", ""),
            "span_deg": config.get("span_deg", ""),
            "step_deg": config.get("step_deg", ""),
            "az": sample.get("az", ""),
            "el": sample.get("el", ""),
            "value": sample.get("value", ""),
            "timestamp": sample.get("timestamp", ""),
            "phase": sample.get("phase", ""),
            "axis": sample.get("axis", ""),
            "theoretical_az": sample.get("theoretical_az", ""),
            "theoretical_el": sample.get("theoretical_el", ""),
            "offset_az": sample.get("offset_az", ""),
            "offset_el": sample.get("offset_el", ""),
            "relative_az_deg": sample.get("relative_az_deg", ""),
            "relative_el_deg": sample.get("relative_el_deg", ""),
            "iq_time_source": (sample.get("iq_evidence") or {}).get("time_source", ""),
            "status": sample.get("status", "measured"),
            "attempts": sample.get("attempts", 1),
            "failure_code": (sample.get("failure") or {}).get("code", ""),
            "failure_message": (sample.get("failure") or {}).get("message", ""),
        }

    def _write_scan_auto_export_sample(self, sample: dict) -> None:
        if not self.scan_auto_export_checkbox.isChecked():
            return
        try:
            if self._scan_auto_export_samples_path is None:
                self._begin_scan_auto_export_session()
            path = self._scan_auto_export_samples_path
            if path is None:
                return
            config = getattr(self, "_scan_active_config", {}) or {}
            current_index = len(getattr(self, "_scan_samples", ())) + len(getattr(self, "_scan_lost_points", ()))
            fieldnames = self._scan_sample_csv_fieldnames()
            row = self._scan_sample_csv_row(
                sample,
                config=config,
                session_id=self._scan_auto_export_session_id or "",
                scan_id=self._scan_orbit_scan_count,
                sample_index=current_index,
            )
            self._append_csv_row(path, fieldnames, row)
        except OSError as exc:
            self.scan_auto_export_checkbox.setChecked(False)
            self.status_bar.showMessage(f"Scan auto export disabled: {exc}", 5000)

    def _write_scan_auto_export_summary(self, result: dict) -> None:
        if not self.scan_auto_export_checkbox.isChecked():
            return
        try:
            if self._scan_auto_export_summary_path is None:
                self._begin_scan_auto_export_session()
            path = self._scan_auto_export_summary_path
            if path is None:
                return
            peak = result.get("peak_estimate") or {}
            best = result.get("best_point") or {}
            config = getattr(self, "_scan_active_config", {}) or {}
            fieldnames = [
                "session_id",
                "scan_id",
                "completed_at",
                "strategy",
                "center_mode",
                "metric",
                "span_deg",
                "step_deg",
                "sample_count",
                "lost_count",
                "best_az",
                "best_el",
                "best_value",
                "peak_az",
                "peak_el",
                "peak_value",
                "theoretical_az",
                "theoretical_el",
                "az_error_deg",
                "el_error_deg",
                "cross_el_error_deg",
                "total_pointing_error_deg",
                "angular_error_deg",
                "method",
                "confidence",
            ]
            row = {
                "session_id": self._scan_auto_export_session_id or "",
                "scan_id": self._scan_orbit_scan_count,
                "completed_at": time.time(),
                "strategy": result.get("strategy", config.get("strategy", "")),
                "center_mode": config.get("center_mode", ""),
                "metric": config.get("metric", ""),
                "span_deg": config.get("span_deg", ""),
                "step_deg": config.get("step_deg", ""),
                "sample_count": len(result.get("samples", []) if isinstance(result, dict) else []),
                "lost_count": len(result.get("lost_points") or ()),
                "best_az": best.get("az", ""),
                "best_el": best.get("el", ""),
                "best_value": best.get("value", ""),
                "peak_az": peak.get("az", ""),
                "peak_el": peak.get("el", ""),
                "peak_value": peak.get("value", ""),
                "theoretical_az": peak.get("theoretical_az", ""),
                "theoretical_el": peak.get("theoretical_el", ""),
                "az_error_deg": peak.get("az_error_deg", ""),
                "el_error_deg": peak.get("el_error_deg", ""),
                "cross_el_error_deg": peak.get("cross_el_error_deg", ""),
                "total_pointing_error_deg": peak.get("total_pointing_error_deg", peak.get("angular_error_deg", "")),
                "angular_error_deg": peak.get("angular_error_deg", ""),
                "method": peak.get("method", ""),
                "confidence": peak.get("confidence", ""),
            }
            self._append_csv_row(path, fieldnames, row)
        except OSError as exc:
            self.scan_auto_export_checkbox.setChecked(False)
            self.status_bar.showMessage(f"Scan auto export disabled: {exc}", 5000)

    @classmethod
    def _write_completed_scan_csv(cls, result: dict, path: Path, *, scan_id: int) -> Path:
        samples = scan_result_points(result)
        if not samples:
            raise ValueError("Completed scan has no samples")
        config = dict(result.get("config", {}) or {})
        fieldnames = cls._scan_sample_csv_fieldnames()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for index, sample in enumerate(samples, start=1):
                writer.writerow(
                    cls._scan_sample_csv_row(
                        sample,
                        config=config,
                        session_id="",
                        scan_id=scan_id,
                        sample_index=index,
                    )
                )
        return path

    @staticmethod
    def _non_overwriting_scan_path(path: Path) -> Path:
        if not path.exists():
            return path
        suffix = 2
        while True:
            candidate = path.with_name(f"{path.stem}_{suffix}{path.suffix}")
            if not candidate.exists():
                return candidate
            suffix += 1

    def _save_last_completed_scan(self) -> None:
        if getattr(self, "_scan_saving_result", None) is not None:
            return
        result = getattr(self, "_scan_last_completed_result", None)
        if not isinstance(result, dict) or not (result.get("samples") or result.get("lost_points")):
            self.status_bar.showMessage("Save scan unavailable: no completed scan", 4000)
            return
        evidence = result.get("evidence") or {}
        solar = self._is_solar_scan_result(evidence)
        target = evidence.get("target_name") or getattr(self, "_selected_target_name", None) or "target"
        if target == "target" and hasattr(self, "specific_object_dropdown"):
            target = str(self.specific_object_dropdown.currentText() or target)
        target = re.sub(r'[<>:"/\\|?*]+', "_", target).strip(" ._") or "target"
        completed_at = float(result.get("completed_at", time.time()))
        filename = (
            f"{time.strftime('%Y-%m-%d_%H-%M-%S', time.localtime(completed_at))}_"
            f"{target}_scan_{max(1, int(self._scan_orbit_scan_count))}.csv"
        )
        default_path = get_logs_dir() / "scan_exports" / filename
        solar_filter = "Solar calibration result (*.json)"
        if solar:
            default_path = default_path.with_name(f"{default_path.stem}_result.json")
        selected, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Save solar calibration result" if solar else "Save completed scan",
            str(default_path),
            f"{solar_filter};;CSV files (*.csv)" if solar else "CSV files (*.csv)",
        )
        if not selected:
            return
        path = Path(selected)
        save_solar = solar and (selected_filter == solar_filter or path.suffix.lower() == ".json")
        if save_solar and path.suffix.lower() != ".json":
            path = path.with_name(f"{path.name}.json")
        path = self._non_overwriting_scan_path(path)
        self._scan_saving_result = result
        self.scan_save_button.setEnabled(False)
        result_copy = dict(result)
        for key in ("samples", "lost_points"):
            result_copy[key] = [dict(sample) for sample in result.get(key) or ()]
        scan_id = max(1, int(self._scan_orbit_scan_count))

        def worker() -> None:
            try:
                if save_solar:
                    saved = write_solar_result(path, evidence, scan_result_points(result_copy))
                else:
                    saved = self._write_completed_scan_csv(result_copy, path, scan_id=scan_id)
            except Exception as exc:
                self._scan_save_bridge.save_finished.emit("", str(exc))
            else:
                self._scan_save_bridge.save_finished.emit(str(saved), "")

        threading.Thread(target=worker, name="ScanResultSave", daemon=True).start()
        self.status_bar.showMessage(f"Saving scan: {path}", 3000)

    def _on_scan_save_finished(self, saved_path: str, error: str) -> None:
        saved_result = self._scan_saving_result
        self._scan_saving_result = None
        self.scan_save_button.setEnabled(self._scan_last_completed_result is not None)
        if error:
            self.status_bar.showMessage(f"Save scan failed: {error}", 5000)
            return
        self._scan_last_saved_path = Path(saved_path)
        if saved_result is not None:
            saved_result["saved_path"] = saved_path
        self.status_bar.showMessage(f"Scan saved: {saved_path}", 5000)

    @staticmethod
    def _is_solar_scan_result(evidence: dict) -> bool:
        return (
            evidence.get("center_mode") == "tracking_relative"
            and evidence.get("target_type") == "Solar System"
            and str(evidence.get("target_name", "")).casefold() == "sun"
        )

    def eventFilter(self, obj, event):
        if obj is getattr(self, "_scan_visual_panel", None) and event is not None and event.type() == QEvent.Resize:
            QTimer.singleShot(0, self._update_scan_visual_geometry)
        return False

    @staticmethod
    def _format_scan_point_summary(point: dict | None) -> str:
        if not isinstance(point, dict) or not point:
            return "-"
        az = float(point.get("az", 0.0))
        el = float(point.get("el", 0.0))
        value = float(point.get("value", 0.0))
        return f"AZ={az:.3f} EL={el:.3f} V={value:.2f}"

    def _scan_grid_summary_text(self, result: dict | None = None) -> str:
        result = result or {}
        if result.get("strategy", self._scan_active_strategy()) == "cross":
            return "-"
        heatmap = result.get("heatmap")
        if isinstance(heatmap, dict):
            az_values = heatmap.get("az_values", [])
            el_values = heatmap.get("el_values", [])
            if len(az_values) and len(el_values):
                return f"{len(az_values)} x {len(el_values)}"
        coords = [
            coords for point in self._scan_plan_points if point.get("phase") not in _SCAN_REFINEMENT_PHASES
            if (coords := self._scan_plot_coordinates(point)) is not None
        ]
        if not coords:
            return "-"
        az_count = len({round(coord[0], 6) for coord in coords})
        el_count = len({round(coord[1], 6) for coord in coords})
        return f"{az_count} x {el_count}"

    @staticmethod
    def _scan_fit_summary(peak: dict) -> tuple[str, str]:
        quality = peak.get("fit_quality") or {}
        status = quality.get("status")
        reason = quality.get("reason")
        detail = str(reason).replace("_", " ").capitalize() if reason else ""
        if status == "fallback":
            if reason == "measured_only":
                return "Measured sample", "Best measured sample selected."
            return f"Measured sample · {detail.lower()}" if detail else "Best measured sample", detail
        if status == "accepted":
            rmse = quality.get("rmse_db")
            label = f"Accepted · RMSE {rmse:.2f} dB" if isinstance(rmse, (int, float)) else "Accepted"
            count = quality.get("sample_count")
            return label, f"{count} measured samples used in the fit." if count else detail
        if peak.get("interpolation_used"):
            return "Experimental estimate", "Check the estimate against the measured sample positions."
        return "-", ""

    def _update_scan_postprocess_summary(self, result: dict | None = None) -> None:
        result = result if isinstance(result, dict) else {}
        samples = list(result.get("samples", self._scan_samples or []))
        measured, fitted = self._scan_comparison_peaks(result, samples)
        use_fit = fitted is not None and self._scan_shows_interpolation()
        peak = fitted if use_fit else measured

        strategy = str(result.get("strategy", self._scan_active_strategy()))
        metric = str(
            result.get(
                "metric",
                self._scan_combo_value(self.scan_metric_combo, "band_power") if hasattr(self, "scan_metric_combo") else "band_power",
            )
        )
        _, metric_unit = self._scan_metric_axis_metadata(metric)
        values = [
            float(point.get("value", 0.0))
            for point in samples
            if isinstance(point, dict) and math.isfinite(float(point.get("value", 0.0)))
        ]
        min_value = min(values) if values else None
        max_value = max(values) if values else None
        dynamic_range = (max_value - min_value) if min_value is not None and max_value is not None else None

        peak_value = peak.get("value") if peak is not None else None

        relative = str(getattr(self, "_scan_active_center_mode", "fixed")).strip().lower() == "tracking_relative"
        lost = result.get("lost_points", getattr(self, "_scan_lost_points", ()))
        profile_samples = [*samples, *lost]
        az_xs, az_ys = self._project_scan_profile(profile_samples, "az", relative=relative, strategy=strategy)
        el_xs, el_ys = self._project_scan_profile(profile_samples, "el", relative=relative, strategy=strategy)
        self.scan_horizontal_curve.setData(az_xs, az_ys)
        self.scan_vertical_curve.setData(el_ys, el_xs)
        fit_az_ys, fit_el_ys = [], []
        if result:
            fit_az_ys, fit_el_ys = self._update_profile_markers(
                az_xs, az_ys, el_xs, el_ys, measured, fitted if use_fit else None,
            )
        self._sync_scan_profile_metric_ranges(az_ys + fit_az_ys, el_ys + fit_el_ys)
        az_width = self._estimate_profile_width(az_xs, az_ys)
        el_width = self._estimate_profile_width(el_xs, el_ys)
        self._update_profile_beam_items(az_xs, az_ys, el_xs, el_ys)

        self.scan_post_strategy_value.setText(strategy or "-")
        self.scan_post_unit_value.setText(metric_unit)
        self.scan_post_samples_value.setText(f"{len(samples)} · {len(lost)} lost" if lost else str(len(samples)))
        self.scan_post_peak_detected_value.setText(self._scan_peak_coordinates(measured))
        self.scan_post_interpolated_peak_value.setText(self._scan_peak_coordinates(fitted))
        self.scan_post_grid_value.setText(self._scan_grid_summary_text(result))
        fit_label, fit_detail = self._scan_fit_summary(result.get("peak_estimate") or {})
        self.scan_post_fit_quality_value.setText(fit_label)
        self.scan_post_fit_quality_value.setToolTip(fit_detail)
        refinement_az = result.get("refinement_az_deg")
        if refinement_az is None:
            point = next((sample for sample in samples if sample.get("phase") in {"grid_el", "cross_el"}), None)
            coords = self._scan_plot_coordinates(point)
            refinement_az = coords[0] if coords is not None else None
        if isinstance(refinement_az, (int, float)):
            cut_label = f"{refinement_az:+.3f}° offset" if relative else f"{refinement_az:.3f}°"
        else:
            cut_label = "-"
        self.scan_post_el_cut_value.setText(cut_label)
        if isinstance(peak, dict) and peak:
            self.scan_post_az_error_value.setText(f"{float(peak.get('az_error_deg', 0.0)):+.3f} deg")
            self.scan_post_el_error_value.setText(f"{float(peak.get('el_error_deg', 0.0)):+.3f} deg")
            total_error = float(peak.get("total_pointing_error_deg", peak.get("angular_error_deg", 0.0)))
            self.scan_post_total_error_value.setText(f"{total_error:.3f} deg")
            cross_el_error = float(peak.get("cross_el_error_deg", peak.get("az_error_deg", 0.0)))
            self.scan_post_total_error_value.setToolTip(f"Cross-EL error: {cross_el_error:+.3f} deg")
        else:
            self.scan_post_az_error_value.setText("-")
            self.scan_post_el_error_value.setText("-")
            self.scan_post_total_error_value.setText("-")
            self.scan_post_total_error_value.setToolTip("")
        self.scan_post_peak_value_value.setText(self._format_scan_metric_value(peak_value, metric_unit))
        self.scan_post_min_value.setText(self._format_scan_metric_value(min_value, metric_unit))
        self.scan_post_max_value.setText(self._format_scan_metric_value(max_value, metric_unit))
        self.scan_post_dynamic_range_value.setText(
            f"{float(dynamic_range):.2f} dB" if dynamic_range is not None and math.isfinite(float(dynamic_range)) else "-"
        )
        self.scan_post_measured_az_width_value.setText(self._format_scan_width_value(az_width))
        self.scan_post_measured_el_width_value.setText(self._format_scan_width_value(el_width))
        self._show_solar_beam(result.get("solar_beam"))

    @staticmethod
    def _scan_comparison_peaks(result: dict, samples: list[dict]) -> tuple[dict | None, dict | None]:
        best = result.get("best_point")
        if not best and samples:
            best = max(samples, key=lambda point: point["value"])
        measured = make_peak_estimate(best) if best else None
        estimate = result.get("peak_estimate") or {}
        return measured, estimate if estimate.get("interpolation_used") else None

    def _scan_peak_coordinates(self, peak: dict | None) -> str:
        if not peak:
            return "-"
        if self._scan_active_center_mode == "tracking_relative" and "az_error_deg" in peak and "el_error_deg" in peak:
            return f"ΔAZ {peak['az_error_deg']:+.3f}° · ΔEL {peak['el_error_deg']:+.3f}°"
        return f"AZ {peak['az']:.3f}° · EL {peak['el']:.3f}°"

    def _show_solar_beam(self, fit: dict | None) -> None:
        for label in (self.scan_post_solar_title, self.scan_post_solar_value):
            label.setVisible(bool(fit))
        if not fit:
            return
        if fit["status"] == "accepted":
            self.scan_post_solar_value.setText(
                f"AZ on sky {fit['beam_az_deg']:.3f}°\n"
                f"EL {fit['beam_el_deg']:.3f}°\n"
                f"Solar diameter {fit['solar_diameter_deg']:.3f}°"
            )
            details = [
                "Beam widths on the sky with the solar disk removed. AZ is the cross-elevation direction.",
                f"Major × minor axes {fit['beam_major_deg']:.3f}° × {fit['beam_minor_deg']:.3f}°.",
                f"Uniform disk {fit['solar_diameter_deg']:.3f}° · {fit['disk_source']}.",
                f"Fit residual {fit['rmse_db']:.3f} dB over {fit['sample_count']} measured raster points.",
            ]
            if fit.get("angle_deg") is not None:
                details.append(f"Major axis tilted {fit['angle_deg']:.1f}° from cross-elevation toward elevation.")
            if fit.get("beam_major_std_deg") is not None and fit.get("beam_minor_std_deg") is not None:
                details.append(
                    f"Fit-only standard errors {fit['beam_major_std_deg']:.3f}° and {fit['beam_minor_std_deg']:.3f}°."
                )
            self.scan_post_solar_value.setToolTip("\n".join(details))
        else:
            self.scan_post_solar_value.setText("Unresolved")
            self.scan_post_solar_value.setToolTip(
                f"{fit['reason']} Use a GRID with a fine step and enough off-Sun coverage to measure the baseline."
            )

    def _reset_scan_postprocess_summary(self) -> None:
        self.scan_post_strategy_value.setText("-")
        self.scan_post_unit_value.setText("-")
        self.scan_post_samples_value.setText("-")
        self.scan_post_grid_value.setText("-")
        self.scan_post_peak_detected_value.setText("-")
        self.scan_post_interpolated_peak_value.setText("-")
        self.scan_post_fit_quality_value.setText("-")
        self.scan_post_fit_quality_value.setToolTip("")
        self.scan_post_el_cut_value.setText("-")
        self.scan_post_peak_value_value.setText("-")
        self.scan_post_az_error_value.setText("-")
        self.scan_post_el_error_value.setText("-")
        self.scan_post_total_error_value.setText("-")
        self.scan_post_total_error_value.setToolTip("")
        self.scan_post_min_value.setText("-")
        self.scan_post_max_value.setText("-")
        self.scan_post_dynamic_range_value.setText("-")
        self.scan_post_measured_az_width_value.setText("-")
        self.scan_post_measured_el_width_value.setText("-")
        self._show_solar_beam(None)
        for line in (
            self.scan_horizontal_minus3_line,
            self.scan_horizontal_beam_left_line,
            self.scan_horizontal_beam_right_line,
            self.scan_vertical_minus3_line,
            self.scan_vertical_beam_left_line,
            self.scan_vertical_beam_right_line,
        ):
            line.setVisible(False)

    def _prepare_scan_session(self, config: dict) -> bool:
        source = self.sdr_client.snapshot_state()
        if not source.get("running", False):
            QMessageBox.warning(self, "Scan", "Start the SDR before running a scan.")
            return False
        if not source.get("scan_available", source.get("precision_scan_available", False)):
            reason = source.get("scan_unavailable_reason") or "Wait for live SDR samples before scanning."
            QMessageBox.warning(self, "Scan", reason)
            return False
        if not self.has_connection():
            QMessageBox.warning(self, "Scan", "Connect the antenna before starting a scan.")
            return False
        antenna = self.settings.get("ANTENNA", self.settings.get("antenna", {})) or {}
        tracking_relative = self._scan_uses_tracking_relative(config)
        for axis in ("az", "el"):
            tolerance = antenna.get(f"{axis}_error_threshold", 0.05)
            tolerance = antenna.get(f"{axis}_tracking_error_threshold", tolerance)
            if not tracking_relative:
                tolerance = antenna.get(f"positioning_{axis}_error_threshold", tolerance)
            config[f"pose_{axis}_tolerance_deg"] = float(tolerance)
        config["pose_stable_samples"] = max(2, int(antenna.get("positioning_stable_cycles", 3)))
        config["pose_max_age_s"] = max(0.15, min(1.0, 3.0 * self.axis_client.polling_intervals[0]))
        config["_scan_axis_client"] = self.axis_client
        if config.get("center_mode") == "current_position":
            try:
                position = self._scan_fresh_antenna_position(self.telemetry.latest("antenna"), config, time.monotonic())
            except _ScanPoseError:
                QMessageBox.warning(self, "Scan", "Wait for a fresh antenna position, then start the scan again.")
                return False
            config["center_az_deg"] = position["az_deg"]
            config["center_el_deg"] = position["el_deg"]
        config["_scan_forbidden"] = (
            parse_forbidden_ranges(antenna.get("az_forbidden_ranges"), default=[(45.0, 90.0), (270.0, 300.0)]),
            parse_forbidden_ranges(antenna.get("el_forbidden_ranges"), default=[(-10.0, 0.0), (95.0, 100.0)]),
        )
        config["_scan_sdr_client"] = self.sdr_client
        try:
            config["_scan_iq_settings"] = self.sdr_client.freeze_scan_measurement(
                band_offset_hz=config["band_offset_hz"], bandwidth_hz=config["bandwidth_hz"],
                integration_s=config["integration_s"], metric=config["metric"],
            )
        except (RuntimeError, ValueError) as exc:
            QMessageBox.warning(self, "Scan", str(exc))
            return False
        if tracking_relative:
            tracker = getattr(self, "tracker", None)
            if tracker is None or not tracker.is_running():
                QMessageBox.warning(self, "Scan", "Start tracking before running a tracking-relative scan.")
                return False
            target = self.telemetry.latest("target")
            if target is None or not target.valid:
                QMessageBox.warning(self, "Scan", "A valid target position is required for a tracking-relative scan.")
                return False
            config["_scan_target_key"] = self._scan_target_key(target)
            if (config.get("strategy", "grid") == "grid" and config.get("metric", "band_power") == "band_power"
                    and config["_scan_target_key"][1] == "Solar System"
                    and str(config["_scan_target_key"][2]).casefold() == "sun"):
                distance_km = target.payload.get("dist_km")
                solar_radius_km = 695_700.0
                if isinstance(distance_km, (int, float)) and math.isfinite(distance_km) and distance_km > solar_radius_km:
                    diameter = math.degrees(2.0 * math.asin(solar_radius_km / distance_km))
                    config["_scan_solar_disk"] = (diameter, "ephemeris distance and nominal solar radius")
                else:
                    config["_scan_solar_disk"] = (0.533, "nominal diameter at 1 AU")
            if hasattr(self, "clear_scan_probe_offset"):
                self.clear_scan_probe_offset()
            self._manual_setpoint_mode = False
            return True

        if getattr(self, "tracker", None) and self.tracker.is_running():
            self._stop_tracking_loop_from_ui()
        if getattr(self, "positioner", None) and self.positioner.is_running():
            self._stop_positioning_loop_from_ui()
        try:
            self.ephem.stop_object("primary")
        except Exception:
            pass
        if hasattr(self, "clear_scan_probe_offset"):
            self.clear_scan_probe_offset()
        self._manual_setpoint_mode = True
        try:
            if hasattr(self, "label_tracked_object"):
                self.label_tracked_object.setText("Scan")
                self._apply_selected_target_header_style()
        except Exception:
            pass
        self._clear_selected_target_details()
        return True

    def _set_scan_config_controls_enabled(self, enabled: bool) -> None:
        for widget in (
            self.scan_start_button, self.scan_center_mode_combo, self.scan_strategy_combo,
            self.scan_span_spin, self.scan_step_spin, self.scan_settle_spin,
            self.scan_metric_combo, self.scan_peak_estimator_combo,
        ):
            widget.setEnabled(enabled)
        self._refresh_scan_integration_label(active=not enabled)

    def _stop_scan_session(self) -> None:
        self._scan_repeat_active = False
        self._scan_repeat_pending = False
        self._cancel_scan_repeat_countdown()
        self.scan_session.stop()
        self._reset_scan_probe_offset(stop_fixed_positioner=True)

    def _reset_scan_probe_offset(self, *, stop_fixed_positioner: bool = False) -> None:
        if hasattr(self, "clear_scan_probe_offset"):
            self.clear_scan_probe_offset()
        if stop_fixed_positioner and str(getattr(self, "_scan_active_center_mode", "fixed")).strip().lower() in {"fixed", "current_position"}:
            if getattr(self, "positioner", None) and self.positioner.is_running():
                self._stop_positioning_loop_from_ui()

    def _scan_move_to(self, point: dict, config: dict | None = None) -> None:
        if config is None:
            raise RuntimeError("Scan run configuration is unavailable.")
        self._check_scan_active(config)
        dispatch_deadline = time.monotonic() + _MOVE_DISPATCH_TIMEOUT_S
        request = {
            "point": point,
            "config": config,
            "done": threading.Event(),
            "deadline": dispatch_deadline,
            "error": None,
        }
        self._scan_move_bridge.move_requested.emit(request)
        try:
            while not request["done"].wait(timeout=_POSE_POLL_S):
                self._check_scan_active(config)
                if time.monotonic() >= dispatch_deadline:
                    raise _ScanPoseError("motion_timeout", "Timed out while dispatching scan motion command.")
            if request["error"] is not None:
                raise request["error"]
        finally:
            request["done"].set()

    def _scan_apply_move_request(self, request: dict) -> None:
        try:
            if request["done"].is_set():
                return
            point = request["point"]
            config = request["config"]
            if not self.scan_session.accepts_run(config.get("_scan_run_id")):
                raise _ScanPoseError("cancelled", "The scan motion request is no longer active.")
            if time.monotonic() >= request["deadline"]:
                raise _ScanPoseError("motion_timeout", "The scan motion request expired.")
            self._check_scan_active(config)
            journal = getattr(self, "telemetry", None)
            config["_scan_pre_move_position"] = None
            if journal is not None:
                try:
                    config["_scan_pre_move_position"] = self._scan_fresh_antenna_position(
                        journal.latest("antenna"), config, time.monotonic(),
                    )
                except _ScanPoseError:
                    pass
            az_deg = float(point.get("az", 0.0))
            el_deg = float(point.get("el", 0.0))
            if self._scan_uses_tracking_relative(config):
                self.set_scan_probe_offset(*self._scan_requested_offset(point))
            else:
                self._manual_setpoint_mode = True
                self._apply_manual_setpoints(az_deg, el_deg)
                if not self._ensure_positioner():
                    raise RuntimeError("Positioner initialization failed.")
                if not self.positioner.is_running():
                    self.positioner.start()
                    self.start_tracking_ui_timer()
            config["_scan_motion_applied_monotonic_s"] = time.monotonic()
        except Exception as exc:
            request["error"] = exc
        finally:
            request["done"].set()

    @staticmethod
    def _scan_requested_offset(point: dict) -> tuple[float, float]:
        return (
            float(point.get("relative_az_deg", point.get("offset_az", 0.0))),
            float(point.get("relative_el_deg", point.get("offset_el", 0.0))),
        )

    @staticmethod
    def _scan_target_key(event) -> tuple:
        return event.source, event.payload.get("object_type"), event.payload.get("name")

    def _check_scan_active(self, config: dict) -> None:
        if config["_scan_cancelled"]():
            raise _ScanPoseError("cancelled", "The scan was cancelled.")
        if getattr(self, "_replay_display_active", False):
            raise _ScanPoseError("cancelled", "The scan was cancelled when session replay started.")
        if (
            config["_scan_axis_client"] is not self.axis_client
            or getattr(self, "_user_requested_disconnect", False)
            or not self.has_connection()
        ):
            raise _ScanPoseError("antenna_disconnected", "The antenna disconnected during the scan.")
        if self._scan_uses_tracking_relative(config) and (self.tracker is None or not self.tracker.is_running()):
            raise _ScanPoseError("tracking_stopped", "Tracking stopped during the scan.")
        sdr_client = config["_scan_sdr_client"]
        if sdr_client is not self.sdr_client:
            raise _ScanPoseError("sdr_changed", "The SDR input changed during the scan.")
        sdr_client.validate_scan_measurement(config["_scan_iq_settings"])

    def _scan_fresh_antenna_position(self, antenna, config: dict, now: float) -> dict[str, float | int]:
        position_time = antenna.payload.get("position_sample_monotonic") if antenna is not None else None
        position_sequence = antenna.payload.get("position_sample_sequence") if antenna is not None else None
        if (
            antenna is None
            or not antenna.valid
            or getattr(self, "_journal_position_controller", None) is not config["_scan_axis_client"]
            or antenna.source != config["_scan_axis_client"].backend_name
            or not isinstance(position_time, (float, int))
            or not isinstance(position_sequence, int) or position_sequence <= 0
            or position_time != antenna.measured_monotonic
            or not 0.0 <= now - position_time <= config["pose_max_age_s"]
        ):
            raise _ScanPoseError("pose_stale", "Awaiting a fresh antenna position.")

        az = antenna.payload.get("az")
        el = antenna.payload.get("el")
        mechanical_az = antenna.payload.get("az_uncorrected", az)
        mechanical_el = antenna.payload.get("el_uncorrected", el)
        if not all(isinstance(angle, (int, float)) and math.isfinite(angle) for angle in (az, el, mechanical_az, mechanical_el)):
            raise _ScanPoseError("pose_stale", "Awaiting a complete antenna position.")
        return {
            "sample_monotonic_s": position_time,
            "sample_sequence": position_sequence,
            "az_deg": az,
            "el_deg": el,
            "mechanical_az_deg": mechanical_az,
            "mechanical_el_deg": mechanical_el,
        }

    def _scan_read_pose(self, point: dict, config: dict, *, integrating: bool = False) -> dict[str, float | int]:
        self._check_scan_active(config)
        events = self.telemetry.latest_many("antenna", "target")
        return self._scan_pose_from_events(point, config, events, time.monotonic(), integrating=integrating)

    def _scan_pose_from_events(
        self, point: dict, config: dict, events: dict, now: float, *, integrating: bool = False,
    ) -> dict:
        position = self._scan_fresh_antenna_position(events.get("antenna"), config, now)
        if position["sample_monotonic_s"] <= config["_scan_motion_applied_monotonic_s"]:
            raise _ScanPoseError("pose_stale", "Awaiting a fresh antenna position after the scan move.")
        mechanical_az = position["mechanical_az_deg"]
        mechanical_el = position["mechanical_el_deg"]
        target_az, target_el = float(point["az"]), float(point["el"])
        if self._scan_uses_tracking_relative(config):
            target = events.get("target")
            if target is None or self._scan_target_key(target) != config["_scan_target_key"]:
                raise _ScanPoseError("target_changed", "The selected target changed during the scan.")
            target_time = target.measured_monotonic
            if not target.valid or not isinstance(target_time, (float, int)) or not 0.0 <= now - target_time <= _TARGET_MAX_AGE_S:
                raise _ScanPoseError("pose_stale", "The current target position is unavailable or out of date.")
            offset_az, offset_el = self._scan_requested_offset(point)
            reference_az = float(target.payload["az"])
            reference_el = float(target.payload["el"])
            position["theoretical_az_deg"] = reference_az
            position["theoretical_el_deg"] = reference_el
            target_az = reference_az + offset_az
            target_el = reference_el + offset_el

        axis = config["_scan_axis_client"]
        _limits, envelope, source = axis.get_effective_axis_limits(self.settings)
        if envelope is None:
            raw_target_az, raw_target_el = axis.to_hardware_position(target_az, target_el)
            az_forbidden, el_forbidden = config["_scan_forbidden"]
            az_error = constrained_azimuth_error(mechanical_az, raw_target_az, az_forbidden)
            el_error = constrained_elevation_error(mechanical_el, raw_target_el, el_forbidden)
        else:
            az_error, el_error = guarded_axis_errors(
                envelope, actual_az_deg=mechanical_az, actual_el_deg=mechanical_el,
                target_az_deg=target_az, target_el_deg=target_el,
            )
        if az_error is None or el_error is None:
            limits_source = "Axis travel limits" if source == "axis" else "local or default forbidden ranges"
            raise _ScanPoseError(
                "pose_blocked",
                f"The scan point is outside the available antenna travel. "
                f"Antenna AZ {position['az_deg']:.2f}°, EL {position['el_deg']:.2f}°. "
                f"Requested AZ {target_az % 360.0:.2f}°, EL {target_el:.2f}°. "
                f"Using {limits_source}.",
            )
        tolerance_factor = _SCAN_INTEGRATION_TOLERANCE_FACTOR if integrating else 1.0
        az_tolerance = config["pose_az_tolerance_deg"] * tolerance_factor
        el_tolerance = config["pose_el_tolerance_deg"] * tolerance_factor
        if abs(az_error) > az_tolerance or abs(el_error) > el_tolerance:
            raise _ScanPoseError(
                "pose_unstable",
                f"Antenna outside scan tolerance (AZ {az_error:+.3f}° / ±{az_tolerance:.3f}°, "
                f"EL {el_error:+.3f}° / ±{el_tolerance:.3f}°).",
            )
        return {
            **position,
            "az_error_deg": az_error,
            "el_error_deg": el_error,
        }

    def _scan_wait_for_settle(self, point: dict, config: dict, settle_s: float = 0.2) -> dict:
        config["_scan_point"] = point
        timeout_s = settle_s + config.get("settle_timeout_margin_s", DEFAULT_SCAN_SETTLE_TIMEOUT_MARGIN_S)
        deadline = time.monotonic() + timeout_s
        retry_after = config.get("_scan_retry_not_before_monotonic_s")
        stable_since = None
        last_position_time = None
        last_position_sequence = None
        stable_samples = 0
        last_reason = "Awaiting fresh stable positions."
        while time.monotonic() < deadline:
            try:
                pose = self._scan_read_pose(point, config)
            except _ScanPoseError as exc:
                if exc.code not in {"pose_stale", "pose_unstable"}:
                    raise
                stable_since = None
                last_position_time = None
                last_position_sequence = None
                stable_samples = 0
                last_reason = str(exc)
            else:
                position_time = pose["sample_monotonic_s"]
                position_sequence = pose["sample_sequence"]
                if (retry_after is None or position_time > retry_after) and (
                    last_position_time is None or position_time > last_position_time
                ):
                    if (
                        last_position_time is None
                        or position_time - last_position_time > config["pose_max_age_s"]
                        or position_sequence != last_position_sequence + 1
                    ):
                        stable_since = position_time
                        stable_samples = 0
                    stable_samples += 1
                    last_position_time = position_time
                    last_position_sequence = position_sequence
                    if stable_samples >= config["pose_stable_samples"] and position_time - stable_since >= settle_s:
                        return {
                            **pose,
                            "stable_since_monotonic_s": stable_since,
                            "stable_samples": stable_samples,
                            "move_applied_monotonic_s": config["_scan_motion_applied_monotonic_s"],
                        }
            time.sleep(_POSE_POLL_S)
        raise _ScanPoseError("settle_timeout", f"Scan point did not settle within {timeout_s:g} s. {last_reason}")

    def _scan_telemetry_snapshot(self) -> dict:
        position = self.telemetry.latest("antenna")
        antenna = position.payload if position is not None and position.valid else {}
        tracked = getattr(self, "tracked_object", None)
        return {
            "actual_az": antenna.get("az"),
            "actual_el": antenna.get("el"),
            "set_az": getattr(tracked, "az_set", None),
            "set_el": getattr(tracked, "el_set", None),
            "theoretical_az_live": getattr(tracked, "az_theoretical_deg", None),
            "theoretical_el_live": getattr(tracked, "el_theoretical_deg", None),
        }

    def _build_scan_preview_points(self, config: dict) -> list[dict]:
        strategy = str(config.get("strategy", "grid")).strip().lower()
        center_az = float(config.get("center_az_deg", 0.0))
        center_el = float(config.get("center_el_deg", 0.0))
        if strategy == "cross":
            curves = generate_cross_points(
                center_az,
                center_el,
                float(config.get("span_deg", 2.0)),
                float(config.get("step_deg", 0.5)),
            )
            return list(curves["azimuth"])
        if strategy == "spiral":
            return generate_spiral_points(
                center_az,
                center_el,
                float(config.get("span_deg", 2.0)),
                float(config.get("radial_step_deg", config.get("step_deg", 0.25))),
            )
        if strategy == "adaptive":
            coarse_span = float(config.get("coarse_span_deg", config.get("span_deg", 2.0)))
            return generate_grid_points(
                center_az,
                center_el,
                coarse_span,
                coarse_span,
                float(config.get("coarse_step_deg", config.get("step_deg", 0.5))),
                order=str(config.get("order", "zigzag")),
                phase="coarse",
            )
        return generate_grid_points(
            center_az,
            center_el,
            float(config.get("span_az_deg", config.get("span_deg", 2.0))),
            float(config.get("span_el_deg", config.get("span_deg", 2.0))),
            float(config.get("step_deg", 0.5)),
            order=str(config.get("order", "zigzag")),
        )

    def _scan_plot_coordinates(self, point: dict | None) -> tuple[float, float] | None:
        if not isinstance(point, dict):
            return None
        if str(getattr(self, "_scan_active_center_mode", "fixed")).strip().lower() == "tracking_relative":
            az = point.get("relative_az_deg", point.get("offset_az", point.get("az")))
            el = point.get("relative_el_deg", point.get("offset_el", point.get("el")))
        else:
            az = point.get("az")
            el = point.get("el")
        if not isinstance(az, (int, float)) or not isinstance(el, (int, float)):
            return None
        return float(az), float(el)

    def _scan_active_strategy(self) -> str:
        config = getattr(self, "_scan_active_config", None) or {}
        strategy = config.get("strategy")
        if isinstance(strategy, str):
            return strategy
        return self._scan_combo_value(self.scan_strategy_combo, "grid") if hasattr(self, "scan_strategy_combo") else "grid"

    def _on_scan_interpolate_toggled(self, _checked: bool) -> None:
        self._update_scan_interpolation()
        if self._scan_current_result:
            self._refresh_scan_path_visuals()
            self._update_scan_postprocess_summary(self._scan_current_result)
            self._update_scan_error_plot(self._scan_error_history)

    def _scan_shows_interpolation(self) -> bool:
        return bool(getattr(self, "_scan_current_result", None)) and self.scan_interpolate_checkbox.isChecked()

    def _update_scan_interpolation(self) -> None:
        result = self._scan_current_result or {}
        tooltip = _SCAN_INTERPOLATION_TOOLTIP
        if not self._scan_shows_interpolation():
            if self._scan_current_stage == "stopped":
                tooltip = "This scan stopped before completion. Interpolation requires a completed scan."
            self.scan_interpolate_checkbox.setToolTip(tooltip)
            return
        heatmap = result.get("heatmap")
        has_grid = (
            result.get("strategy") in {"grid", "adaptive"}
            and isinstance(heatmap, dict)
            and len(heatmap.get("az_values", [])) > 1
            and len(heatmap.get("el_values", [])) > 1
        )
        if has_grid and self._scan_interpolated_heatmap is None:
            self._scan_interpolated_heatmap = interpolate_heatmap(heatmap)
        has_fit = bool((result.get("peak_estimate") or {}).get("interpolation_used"))
        if self._scan_interpolated_heatmap is None and not has_fit:
            tooltip = "The completed scan has insufficient data for interpolation. Measured samples are shown."
        self.scan_interpolate_checkbox.setToolTip(tooltip)

    def _refresh_scan_path_visuals(self) -> None:
        planned = [coords for coords in (self._scan_plot_coordinates(point) for point in self._scan_plan_points) if coords is not None]
        samples = [
            (coords, float(point["value"]), point.get("phase"))
            for point in self._scan_samples
            if (coords := self._scan_plot_coordinates(point)) is not None
        ]
        measured = [coords for coords, _value, _phase in samples]
        lost = [
            (coords, point.get("phase"))
            for point in getattr(self, "_scan_lost_points", ())
            if (coords := self._scan_plot_coordinates(point)) is not None
        ]
        lost_coords = [coords for coords, _phase in lost]
        current = self._scan_plot_coordinates(self._scan_current_point)
        self.scan_heatmap_widget.set_scan_points(planned, measured + lost_coords, current)
        x_min, x_max, y_min, y_max = self._scan_plot_bounds()
        self.scan_heatmap_widget.set_scan_bounds(x_min, x_max, y_min, y_max)
        current_result = getattr(self, "_scan_current_result", None) or {}
        strategy = current_result.get("strategy", self._scan_active_strategy())
        show_interpolation = self._scan_shows_interpolation()
        image = self._scan_interpolated_heatmap if show_interpolation else None
        if strategy == "spiral":
            image = current_result.get("heatmap")
        self.scan_heatmap_widget.set_acquired_points(measured if image is not None else [])
        peak = current_result.get("peak_estimate") or {}
        self.scan_heatmap_widget.set_estimated_peak(
            self._scan_plot_coordinates(peak) if show_interpolation and peak.get("interpolation_used") else None,
        )
        if image is not None:
            self.scan_heatmap_widget.set_heatmap(image["az_values"], image["el_values"], image["grid"])
            self.scan_heatmap_widget.set_sample_cells([], [])
        else:
            raster, dots = [], samples
            cell_width, cell_height = 1.0, 1.0
            symbol_size = 14.0
            levels = None
            if strategy in {"grid", "adaptive"}:
                raster = [(coords, value) for coords, value, phase in samples if phase not in _SCAN_REFINEMENT_PHASES]
                dots = [(coords, value, phase) for coords, value, phase in samples if phase in _SCAN_REFINEMENT_PHASES]
                cell_width, cell_height = self._scan_grid_cell_size()
                symbol_size = 9.0
                if raster and dots:
                    values = [value for _coords, value, _phase in samples]
                    levels = min(values), max(values)
            self.scan_heatmap_widget.set_grid_cells(
                [coords for coords, _value in raster], [value for _coords, value in raster],
                cell_width=cell_width, cell_height=cell_height, levels=levels,
            )
            self.scan_heatmap_widget.set_sample_cells(
                [coords for coords, _value, _phase in dots], [value for _coords, value, _phase in dots],
                size=symbol_size, levels=levels, elevation_cut=strategy == "grid",
            )
        lost_raster = [coords for coords, phase in lost if phase not in _SCAN_REFINEMENT_PHASES] if strategy in {"grid", "adaptive"} else []
        width, height = self._scan_grid_cell_size()
        self.scan_heatmap_widget.set_lost_points(lost_coords, lost_raster, cell_width=width, cell_height=height)
        try:
            self.scan_horizontal_plot.enableAutoRange(x=False)
            self.scan_horizontal_plot.setXRange(float(x_min), float(x_max), padding=0.0)
        except Exception:
            pass
        try:
            self.scan_vertical_plot.enableAutoRange(y=False)
            self.scan_vertical_plot.setYRange(float(y_min), float(y_max), padding=0.0)
        except Exception:
            pass
        self._sync_scan_profile_margins()

    def _scan_grid_cell_size(self) -> tuple[float, float]:
        coords = [
            coord for point in self._scan_plan_points if point.get("phase") not in _SCAN_REFINEMENT_PHASES
            if (coord := self._scan_plot_coordinates(point)) is not None
        ]
        if not coords:
            step = float(self.scan_step_spin.value()) if hasattr(self, "scan_step_spin") else 0.5
            return step, step
        az_unique = sorted({round(coord[0], 6) for coord in coords})
        el_unique = sorted({round(coord[1], 6) for coord in coords})
        default_step = float(self.scan_step_spin.value()) if hasattr(self, "scan_step_spin") else 0.5
        az_steps = [abs(b - a) for a, b in zip(az_unique, az_unique[1:]) if abs(b - a) > 1e-9]
        el_steps = [abs(b - a) for a, b in zip(el_unique, el_unique[1:]) if abs(b - a) > 1e-9]
        cell_width = min(az_steps) if az_steps else default_step
        cell_height = min(el_steps) if el_steps else default_step
        return float(cell_width), float(cell_height)

    def _scan_plot_bounds(self) -> tuple[float, float, float, float]:
        config = getattr(self, "_scan_active_config", None)
        if (not config or not self._scan_plan_points) and hasattr(self, "scan_span_spin"):
            try:
                config = self._build_scan_config()
            except Exception:
                config = config or {}
        relative = str(getattr(self, "_scan_active_center_mode", "fixed")).strip().lower() == "tracking_relative"
        span_az = float((config or {}).get("span_az_deg", (config or {}).get("span_deg", self.scan_span_spin.value() if hasattr(self, "scan_span_spin") else 2.0)))
        span_el = float((config or {}).get("span_el_deg", (config or {}).get("span_deg", self.scan_span_spin.value() if hasattr(self, "scan_span_spin") else 2.0)))
        center_az = float((config or {}).get("center_az_deg", 0.0))
        center_el = float((config or {}).get("center_el_deg", 0.0))
        if self._scan_plan_points:
            cell_width, cell_height = self._scan_grid_cell_size()
        else:
            step = float((config or {}).get("step_deg", self.scan_step_spin.value() if hasattr(self, "scan_step_spin") else 0.5))
            cell_width = step
            cell_height = step
        half_w = float(cell_width) / 2.0
        half_h = float(cell_height) / 2.0
        if relative:
            return (
                -(span_az / 2.0) - half_w,
                +(span_az / 2.0) + half_w,
                -(span_el / 2.0) - half_h,
                +(span_el / 2.0) + half_h,
            )
        coords = [coord for coord in (self._scan_plot_coordinates(point) for point in self._scan_plan_points) if coord is not None]
        if not coords:
            return (
                center_az - (span_az / 2.0) - half_w,
                center_az + (span_az / 2.0) + half_w,
                center_el - (span_el / 2.0) - half_h,
                center_el + (span_el / 2.0) + half_h,
            )
        xs = [coord[0] for coord in coords]
        ys = [coord[1] for coord in coords]
        center_x = (min(xs) + max(xs)) / 2.0
        center_y = (min(ys) + max(ys)) / 2.0
        return (
            center_x - (span_az / 2.0) - half_w,
            center_x + (span_az / 2.0) + half_w,
            center_y - (span_el / 2.0) - half_h,
            center_y + (span_el / 2.0) + half_h,
        )

    @staticmethod
    def _project_scan_profile(
        samples: list[dict], axis: str, *, relative: bool, strategy: str = "grid",
    ) -> tuple[list[float], list[float]]:
        axis_key = f"relative_{axis}_deg" if relative else axis
        if strategy == "cross":
            samples = [sample for sample in samples if sample.get("phase") == f"cross_{axis}"]
        elif strategy == "grid":
            perpendicular = "el" if axis == "az" else "az"
            cut_key = f"relative_{perpendicular}_deg" if relative else perpendicular
            raster = [sample for sample in samples if sample.get("phase") != "grid_el"]
            best = max((sample for sample in raster if isinstance(sample.get("value"), (int, float))
                        and math.isfinite(sample["value"])), key=lambda sample: sample["value"], default=None)
            cut = best.get(cut_key) if best is not None else None
            raster_profile = [sample for sample in raster if sample.get(cut_key) == cut] if best is not None else []
            if axis == "el":
                refinement = [sample for sample in samples if sample.get("phase") == "grid_el"]
                if refinement:
                    refinement_az = refinement[0].get(cut_key)
                    if cut is not None and refinement_az is not None and abs(refinement_az - cut) < 1e-6:
                        return ScanUiMixin._bin_scan_profile([*raster_profile, *refinement], axis_key)
                    refined_xs, refined_ys = ScanUiMixin._bin_scan_profile(refinement, axis_key)
                    # An off-grid cut needs a measured segment before it replaces the raster profile.
                    if not raster_profile or any(
                        math.isfinite(left) and math.isfinite(right) for left, right in zip(refined_ys, refined_ys[1:])
                    ):
                        return refined_xs, refined_ys
            samples = raster_profile
        return ScanUiMixin._bin_scan_profile(samples, axis_key)

    @staticmethod
    def _bin_scan_profile(samples: list[dict], axis_key: str) -> tuple[list[float], list[float]]:
        buckets: dict[float, float] = {}
        for sample in samples:
            coord = sample.get(axis_key)
            value = sample.get("value")
            if not isinstance(coord, (int, float)) or not math.isfinite(coord):
                continue
            key = round(float(coord), 6)
            if isinstance(value, (int, float)) and math.isfinite(value):
                buckets[key] = max(float(value), buckets.get(key, float("-inf")))
            else:
                buckets.setdefault(key, float("-inf"))
        xs = sorted(buckets)
        ys = [buckets[x] if math.isfinite(buckets[x]) else float("nan") for x in xs]
        return xs, ys

    @staticmethod
    def _nearest_curve_value(xs: list[float], ys: list[float], target_x: float) -> float | None:
        if not xs or not ys or len(xs) != len(ys):
            return None
        index = min((index for index, value in enumerate(ys) if math.isfinite(value)),
                    key=lambda index: abs(xs[index] - target_x), default=None)
        return float(ys[index]) if index is not None else None

    def _scan_measure(self, config: dict) -> dict:
        sdr_client = config["_scan_sdr_client"]
        settled_at = config["_scan_settled_monotonic_s"]
        point = config["_scan_point"]
        pose = config["_scan_pose_evidence"]
        pose_samples = 1

        def accept_pose(current: dict) -> None:
            nonlocal pose, pose_samples
            elapsed = current["sample_monotonic_s"] - pose["sample_monotonic_s"]
            sequence_step = current["sample_sequence"] - pose["sample_sequence"]
            if elapsed == 0.0 and sequence_step == 0:
                return
            if sequence_step != 1 or not 0.0 < elapsed <= config["pose_max_age_s"]:
                raise _ScanPoseError("pose_gap", "An antenna position was missed during scan integration.")
            pose = current
            pose_samples += 1

        def validate_pose() -> None:
            current = self._scan_read_pose(point, config, integrating=True)
            # FFT processing can span several antenna reports. Recheck each
            # intervening reading against the target known at that instant.
            history = getattr(self.telemetry, "recent_events", None)
            if (current["sample_sequence"] > pose["sample_sequence"] + 1 and history is not None
                    and current["sample_monotonic_s"] - pose["sample_monotonic_s"] <= config["pose_max_age_s"]):
                events = {}
                for event in history(duration_s=config["pose_max_age_s"] + _TARGET_MAX_AGE_S):
                    if event.kind == "target":
                        events["target"] = event
                    elif event.kind == "antenna":
                        sequence = event.payload.get("position_sample_sequence")
                        if isinstance(sequence, int) and pose["sample_sequence"] < sequence < current["sample_sequence"]:
                            events["antenna"] = event
                            accept_pose(self._scan_pose_from_events(
                                point, config, events, event.received_monotonic, integrating=True,
                            ))
            accept_pose(current)

        measurement = sdr_client.measure_scan_point(
            config["_scan_iq_settings"], not_before_monotonic=settled_at,
            cancel_requested=config["_scan_cancelled"], validate_pose=validate_pose,
        )
        deadline = time.monotonic() + config["pose_max_age_s"]
        while True:
            validate_pose()
            if pose["sample_monotonic_s"] >= measurement.ended_monotonic:
                break
            if time.monotonic() >= deadline:
                raise _ScanPoseError("pose_stale", "No antenna position confirmed the end of scan integration.")
            time.sleep(_POSE_POLL_S)

        return {
            "value": measurement.value,
            "started_monotonic": measurement.started_monotonic,
            "ended_monotonic": measurement.ended_monotonic,
            "sample_count": measurement.sample_count,
            "fft_windows": measurement.fft_windows,
            "time_source": measurement.time_source,
            "band_power_db": measurement.band_power_db,
            "snr_db": measurement.snr_db,
            "first_iq_block": asdict(measurement.first_block) if measurement.first_block is not None else None,
            "last_iq_block": asdict(measurement.last_block) if measurement.last_block is not None else None,
            "pose_samples": pose_samples,
            "last_pose": pose,
            "approach": point_approach(
                config.get("_scan_pre_move_position"), pose,
                az_tolerance=config["pose_az_tolerance_deg"], el_tolerance=config["pose_el_tolerance_deg"],
            ),
        }

    def _on_scan_point_measured(self, sample: dict) -> None:
        if sample.get("status") == "lost":
            self._scan_lost_points.append(sample)
            self.scan_last_measurement_label.setText(f"Point lost after {sample['attempts']} SDR attempts")
        else:
            self._scan_samples.append(sample)
            _, unit = self._scan_metric_axis_metadata()
            self.scan_last_measurement_label.setText(f"Last measurement {float(sample['value']):.2f} {unit}")
        current = len(self._scan_samples) + len(getattr(self, "_scan_lost_points", ()))
        total = max(self._scan_progress_total, current)
        if getattr(self, "telemetry", None) is not None:
            config = getattr(self, "_scan_active_config", {}) or {}
            metric = config.get("metric", "band_power")
            point = scan_point_record(
                sample, scan_id=getattr(self, "_scan_telemetry_id", None),
                index=current, metric=metric, unit=self._scan_metric_axis_metadata(metric)[1],
            )
            self._publish_scan_event(
                "scan_measurement", point,
                completed_epoch_s=None if point["qualified_iq"] else point["completed_at_unix_s"],
                measured_monotonic=point["integration_ended_monotonic_s"] if point["qualified_iq"] else None,
                valid=point["value"] is not None,
            )
        eta_snapshot = self._scan_eta.point_completed(current=current, total=total)
        self._update_scan_eta_label(current=current, total=total, snapshot=eta_snapshot)
        self._write_scan_auto_export_sample(sample)
        self._refresh_scan_path_visuals()
        best = max(self._scan_samples, key=lambda point: float(point["value"]), default=None)
        best_coords = self._scan_plot_coordinates(best)
        if best_coords is not None:
            cell_width, cell_height = self._scan_grid_cell_size()
            self.scan_heatmap_widget.set_best_point(best_coords[0], best_coords[1], cell_width=cell_width, cell_height=cell_height)
        self._update_scan_postprocess_summary()

    def _set_scan_phase_label(self, stage: str) -> None:
        self.scan_phase_label.setText(_SCAN_PHASE_TEXT.get(stage, stage.upper()))
        color = _SCAN_PHASE_COLOR.get(stage)
        self.scan_phase_label.setStyleSheet(f"font-weight: bold; color: {color};" if color else "font-weight: bold;")

    def _on_scan_progress_updated(self, snapshot: dict) -> None:
        current = int(snapshot.get("current", 0))
        total = int(snapshot.get("total", 0))
        point = snapshot.get("point", {})
        stage = str(snapshot.get("stage", "running")).strip().lower()
        self._scan_progress_current = current
        self._scan_progress_total = total
        self._scan_current_stage = stage
        if not self._scan_paused:
            self._set_scan_phase_label(stage)
            if stage == "measure" and snapshot.get("attempt", 1) > 1:
                self.scan_phase_label.setText(f"ACQUISITION · Attempt {snapshot['attempt']}")
        self._scan_current_point = point if stage in {"move", "settle", "measure"} else None
        planned_segment = snapshot.get("planned_segment")
        if planned_segment:
            self._scan_plan_points.extend(planned_segment)
        self._refresh_scan_path_visuals()
        coords = self._scan_plot_coordinates(point)
        if coords is None:
            self.scan_progress_label.setText(f"{current}/{total}")
            return
        axis_label = "dAZ/dEL" if str(getattr(self, "_scan_active_center_mode", "fixed")).strip().lower() == "tracking_relative" else "AZ/EL"
        phase = point.get("phase")
        cut = " | EL cut" if phase in {"grid_el", "cross_el"} else ""
        self.scan_progress_label.setText(f"{current}/{total}{cut} | {axis_label}={coords[0]:+.2f}/{coords[1]:+.2f}")

    def _show_scan_outcome(self, text: str, *, failed: bool = False) -> None:
        style = "padding: 5px; font-weight: 600;"
        if failed:
            style += " color: #ffdfdf; background-color: #57272f; border: 1px solid #a55862; border-radius: 4px;"
        self.scan_outcome_label.setStyleSheet(f"QLabel {{ {style} }}")
        self.scan_outcome_label.setText(text)
        self.scan_outcome_label.show()

    def _on_scan_error(self, message: str) -> None:
        phase = {"move": "movement", "settle": "settling", "measure": "measurement"}.get(self._scan_current_stage)
        detail = f"Scan failed during {phase}. {message}" if phase else f"Scan failed. {message}"
        failure = self.scan_session.latest_failure or {}
        hint = _SCAN_FAILURE_HINTS.get(failure.get("code"))
        self._show_scan_outcome(f"{detail} {hint}" if hint else detail, failed=True)
        self._scan_current_stage = "error"
        self._set_scan_phase_label("error")
        self._scan_current_point = None
        self._refresh_scan_path_visuals()
        self._show_interrupted_scan_progress()
        self.status_bar.showMessage(detail, 5000)

    def _on_scan_completed(self, result: dict) -> None:
        result["completed_at"] = float(result.get("completed_at", time.time()))
        result["config"] = dict(getattr(self, "_scan_active_config", {}) or {})
        metric = result["config"].get("metric", "band_power")
        evidence = scan_result_record(
            result, scan_id=getattr(self, "_scan_telemetry_id", None),
            context=getattr(self, "_scan_report_context", {}), metric=metric,
            unit=self._scan_metric_axis_metadata(metric)[1],
        )
        result["evidence"] = evidence
        self._publish_scan_event("scan_result", evidence, completed_epoch_s=result["completed_at"])
        self._scan_current_result = result
        self._scan_last_completed_result = result
        self.scan_save_button.setEnabled(getattr(self, "_scan_saving_result", None) is None)
        self.scan_save_button.setText("Save Solar Result…" if self._is_solar_scan_result(evidence) else "Save scan")
        self._write_scan_auto_export_summary(result)
        if self.scan_auto_export_checkbox.isChecked() and self._scan_auto_export_summary_path is not None:
            self._scan_last_saved_path = self._scan_auto_export_summary_path
            result["saved_path"] = str(self._scan_auto_export_summary_path)
        self._reset_scan_probe_offset()
        self._scan_current_point = None
        self._scan_current_stage = "completed"
        self._scan_progress_current = len(result.get("samples") or ()) + len(result.get("lost_points") or ())
        self._scan_progress_total = self._scan_progress_current
        best = result.get("best_point", {})
        self.scan_progress_label.setText(f"{self._scan_progress_current}/{self._scan_progress_total}")
        completed_eta = {
            "elapsed_s": max(0.0, time.monotonic() - float(self._scan_eta.started_monotonic_s or time.monotonic())),
            "remaining_s": 0.0,
            "estimated_end_s": time.time(),
        }
        self._update_scan_eta_label(
            current=self._scan_progress_current,
            total=self._scan_progress_total,
            snapshot=completed_eta,
        )
        best_coords = self._scan_plot_coordinates(best)
        if best_coords is not None:
            cell_width, cell_height = self._scan_grid_cell_size()
            self.scan_heatmap_widget.set_best_point(best_coords[0], best_coords[1], cell_width=cell_width, cell_height=cell_height)
        self._update_scan_interpolation()
        self._refresh_scan_path_visuals()
        measured, fitted = self._scan_comparison_peaks(result, result.get("samples", ()))
        self._append_scan_error_history(measured, fitted)
        self._update_scan_error_plot(self._scan_error_history)
        self._update_scan_postprocess_summary(result)
        self._schedule_next_scan_sequence()

    def _update_scan_error_plot(self, error_trace: list[dict]) -> None:
        points = self._scan_error_points(error_trace)
        self.scan_error_peak_mode_label.setText(
            "Interpolated peaks where available" if self._scan_shows_interpolation() else "Measured peaks"
        )
        y_extent = max(0.1, float(self.scan_span_spin.value()) / 2.0)
        self.scan_az_history_plot.setYRange(-y_extent, y_extent, padding=0.0)
        self.scan_el_history_plot.setYRange(-y_extent, y_extent, padding=0.0)
        if not points:
            self.scan_az_error_curve.clear()
            self.scan_el_error_curve.clear()
            return
        az_x = [float(point.get("theoretical_az", 0.0)) % 360.0 for point in points]
        az_y = [float(point.get("az_error_deg", 0.0)) for point in points]
        el_x = [float(point.get("theoretical_el", 0.0)) for point in points]
        el_y = [float(point.get("el_error_deg", 0.0)) for point in points]
        self.scan_az_history_plot.setXRange(0.0, 360.0, padding=0.0)
        self.scan_el_history_plot.setXRange(0.0, 90.0, padding=0.0)
        self.scan_az_error_curve.setData(az_x, az_y)
        self.scan_el_error_curve.setData(el_x, el_y)

    def _scan_error_points(self, error_trace: list[dict]) -> list[dict]:
        use_fit = self._scan_shows_interpolation()
        return [(point.get("_fitted_peak") or point) if use_fit else point
                for point in error_trace if isinstance(point, dict)]

    def _append_scan_error_history(self, measured: dict | None, fitted: dict | None) -> None:
        if measured:
            point = dict(measured, _fitted_peak=fitted)
            point.setdefault("timestamp", time.time())
            self._scan_error_history.append(point)

    def _schedule_next_scan_sequence(self) -> bool:
        if not (self._scan_repeat_active and getattr(self, "tracker", None) and self.tracker.is_running()):
            self._cancel_scan_repeat_countdown()
            return False
        if self._scan_repeat_pending:
            return True
        interval_s = max(1.0, float(self.scan_repeat_interval_spin.value()))
        interval_ms = int(interval_s * 1000.0)
        self._scan_repeat_pending = True
        self._scan_repeat_interval_s = interval_s
        self._scan_repeat_due_monotonic = time.monotonic() + interval_s
        self._update_scan_repeat_countdown()
        self._scan_repeat_countdown_timer.start()
        self.status_bar.showMessage(f"Next scan sequence in {interval_s:.0f}s", 3000)
        sequence_id = self._scan_telemetry_id
        pg.QtCore.QTimer.singleShot(
            interval_ms,
            lambda: self._start_scan_sequence(repeating=True)
            if self._scan_repeat_pending and self._scan_telemetry_id == sequence_id else None,
        )
        return True

    def _cancel_scan_repeat_countdown(self) -> None:
        timer = getattr(self, "_scan_repeat_countdown_timer", None)
        if timer is not None:
            timer.stop()
        self._scan_repeat_due_monotonic = 0.0
        self._scan_repeat_interval_s = 0.0
        if hasattr(self, "scan_next_wait_bar"):
            self.scan_next_wait_bar.setValue(0)
        if hasattr(self, "scan_next_wait_label"):
            self.scan_next_wait_label.setText("-")

    def _update_scan_repeat_countdown(self) -> None:
        if not self._scan_repeat_pending or self._scan_repeat_due_monotonic <= 0.0:
            self._cancel_scan_repeat_countdown()
            return
        remaining_s = max(0.0, self._scan_repeat_due_monotonic - time.monotonic())
        interval_s = max(1.0, float(self._scan_repeat_interval_s))
        percent = int(round((remaining_s / interval_s) * 100.0))
        self.scan_next_wait_bar.setValue(max(0, min(100, percent)))
        self.scan_next_wait_label.setText(f"{remaining_s:.0f}s")
        if remaining_s <= 0.0:
            self.scan_next_wait_bar.setValue(0)
            self.scan_next_wait_label.setText("0s")
            self._scan_repeat_countdown_timer.stop()

    def _update_profile_markers(
        self, az_xs: list[float], az_ys: list[float], el_xs: list[float], el_ys: list[float],
        measured: dict | None, fitted: dict | None,
    ) -> tuple[list[float], list[float]]:
        relative = str(getattr(self, "_scan_active_center_mode", "fixed")).strip().lower() == "tracking_relative"
        fit_profiles = (fitted or {}).get("profile_fits", {})
        fit_levels = []
        for axis, xs, ys, theoretical, real, curve, marker in (
            ("az", az_xs, az_ys, self.scan_horizontal_theoretical_marker, self.scan_horizontal_real_marker,
             self.scan_horizontal_fit_curve, self.scan_horizontal_fit_marker),
            ("el", el_xs, el_ys, self.scan_vertical_theoretical_marker, self.scan_vertical_real_marker,
             self.scan_vertical_fit_curve, self.scan_vertical_fit_marker),
        ):
            reverse = axis == "el"
            best_index = max((index for index, value in enumerate(ys) if math.isfinite(value)),
                             key=ys.__getitem__, default=None)
            if measured and best_index is not None:
                target = 0.0 if relative else measured[f"theoretical_{axis}"]
                target_value = self._nearest_curve_value(xs, ys, target)
                theoretical_pos, real_pos = (target, target_value), (xs[best_index], ys[best_index])
                theoretical.setData([{"pos": theoretical_pos[::-1] if reverse else theoretical_pos}])
                real.setData([{"pos": real_pos[::-1] if reverse else real_pos}])
            else:
                theoretical.clear()
                real.clear()
            model = fit_profiles.get(axis)
            if model is None or fitted is None:
                curve.clear()
                marker.clear()
                fit_levels.append([])
                continue
            fit_xs = np.linspace(*model["bounds"], 65)
            fit_ys = evaluate_profile_fit(model, fit_xs)
            fit_peak = fitted[f"{axis}_error_deg"] if relative else fitted[axis]
            fit_pos = (fit_peak, float(evaluate_profile_fit(model, fit_peak)))
            curve.setData(*((fit_ys, fit_xs) if reverse else (fit_xs, fit_ys)))
            marker.setData([{"pos": fit_pos[::-1] if reverse else fit_pos}])
            fit_levels.append(fit_ys.tolist())
        return fit_levels[0], fit_levels[1]

    def _clear_scan_profile_markers(self) -> None:
        self.scan_horizontal_theoretical_marker.setData([])
        self.scan_horizontal_real_marker.setData([])
        self.scan_vertical_theoretical_marker.setData([])
        self.scan_vertical_real_marker.setData([])
        self.scan_horizontal_fit_curve.clear()
        self.scan_vertical_fit_curve.clear()
        self.scan_horizontal_fit_marker.clear()
        self.scan_vertical_fit_marker.clear()

    def _publish_scan_event(
        self, kind: str, payload: dict, *, completed_epoch_s: float | None = None,
        measured_monotonic: float | None = None, valid: bool = True,
    ) -> None:
        telemetry = getattr(self, "telemetry", None)
        if telemetry is None:
            return
        try:
            measured_at = (
                datetime.fromtimestamp(completed_epoch_s, timezone.utc)
                if completed_epoch_s is not None
                else None
            )
            telemetry.publish(
                kind,
                "scan",
                {"scan_id": getattr(self, "_scan_telemetry_id", None), **payload},
                measured_at=measured_at,
                measured_monotonic=measured_monotonic,
                valid=valid,
            )
        except Exception:
            # A diagnostic failure must leave the scan and CSV callbacks running.
            pass

    def _on_scan_state_changed(self, state: str) -> None:
        details = {"state": state}
        failure = getattr(getattr(self, "scan_session", None), "latest_failure", None)
        if state == "error" and failure is not None:
            details["failure"] = failure
        self._publish_scan_event("scan_state", details, valid=state != "error")
        self._scan_paused = state == "paused"
        if hasattr(self, "scan_start_button"):
            if state in {"stopped", "error", "completed"}:
                self._set_scan_config_controls_enabled(True)
            if state in {"paused", "running"}:
                self._set_scan_phase_label("paused" if self._scan_paused else self._scan_current_stage)
            elif state == "completed":
                self._set_scan_phase_label("waiting" if self._scan_repeat_pending else "completed")
                lost_count = len(getattr(self, "_scan_lost_points", ()))
                if lost_count:
                    unit = "point" if lost_count == 1 else "points"
                    self._show_scan_outcome(f"Scan completed with {lost_count} lost {unit}.")
                else:
                    self._show_scan_outcome("Scan completed.")
        if state in {"stopped", "error"}:
            self._scan_repeat_active = False
            self._scan_repeat_pending = False
            self._cancel_scan_repeat_countdown()
            self._reset_scan_probe_offset(stop_fixed_positioner=True)
            self._scan_current_point = None
            self._refresh_scan_path_visuals()
        if state == "stopped" and self._scan_current_stage not in {"idle", "stopped", "completed", "error"}:
            self._scan_current_stage = "stopped"
            self._set_scan_phase_label("stopped")
            message = "Scan stopped."
            if self.scan_interpolate_checkbox.isChecked():
                message += " Interpolation requires a completed scan."
            self._show_scan_outcome(message)
            self._update_scan_interpolation()
            self._show_interrupted_scan_progress()
        elif state == "stopped" and self._scan_current_stage == "completed":
            self._set_scan_phase_label("completed")
        if state != "error" and self._scan_current_stage != "error":
            self.status_bar.showMessage(f"Scan state: {state}", 3000)

    def _export_scan_error_csv(self) -> None:
        points = self._scan_error_points(getattr(self, "_scan_error_history", []))
        if not points:
            QMessageBox.information(self, "Scan", "Aucune courbe d'erreur a exporter.")
            return
        path, _selected_filter = QFileDialog.getSaveFileName(
            self,
            "Exporter les erreurs de scan",
            "scan_error_curve.csv",
            "CSV Files (*.csv);;All Files (*)",
        )
        if not path:
            return
        fieldnames = [
            "index",
            "timestamp",
            "theoretical_az_deg",
            "measured_az_deg",
            "az_error_deg",
            "theoretical_el_deg",
            "measured_el_deg",
            "el_error_deg",
            "angular_error_deg",
            "value",
            "method",
            "confidence",
        ]
        try:
            with open(path, "w", newline="", encoding="utf-8") as csv_file:
                writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
                writer.writeheader()
                for index, point in enumerate(points, start=1):
                    writer.writerow(
                        {
                            "index": index,
                            "timestamp": point.get("timestamp", ""),
                            "theoretical_az_deg": point.get("theoretical_az", ""),
                            "measured_az_deg": point.get("az", ""),
                            "az_error_deg": point.get("az_error_deg", ""),
                            "theoretical_el_deg": point.get("theoretical_el", ""),
                            "measured_el_deg": point.get("el", ""),
                            "el_error_deg": point.get("el_error_deg", ""),
                            "angular_error_deg": point.get("angular_error_deg", ""),
                            "value": point.get("value", ""),
                            "method": point.get("method", ""),
                            "confidence": point.get("confidence", ""),
                        }
                    )
        except OSError as exc:
            QMessageBox.warning(self, "Scan", f"Export CSV impossible: {exc}")
            return
        self.status_bar.showMessage(f"Scan error CSV exported: {path}", 5000)

    def close_scan_ui(self) -> None:
        if getattr(self, "scan_session", None) is not None:
            self._stop_scan_session()
        self._cancel_scan_repeat_countdown()
        self._reset_scan_auto_export_session()
