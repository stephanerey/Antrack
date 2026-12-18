import logging
from types import SimpleNamespace

import numpy as np
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDoubleSpinBox, QStatusBar, QWidget

from antrack.gui.scan_ui import ScanUiMixin
from antrack.tracking.scan_peak import build_raster_heatmap, estimate_grid_peak


class _ScanView(QWidget, ScanUiMixin):
    def __init__(self):
        super().__init__()
        self.tab_10 = self
        self.thread_manager = None
        self.logger = logging.getLogger(__name__)
        self.sdr_snr_average_spin = QDoubleSpinBox(self)
        self.sdr_snr_average_spin.setRange(0.0, 30.0)
        self.sdr_snr_average_spin.setValue(2.0)
        self.sdr_snr_average_spin.hide()
        self.status_bar = QStatusBar(self)
        self.status_bar.hide()
        self.setup_scan_ui()

    def _clear_layout(self, _layout):
        pass


def test_scan_duration_matches_sdr_and_freezes_for_the_active_run(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    view = _ScanView()
    assert view.scan_integration_label.text() == "2.0 s"
    active_config = view._build_scan_config()
    assert active_config["integration_s"] == 2.0

    monkeypatch.setattr(view.scan_session, "is_running", lambda: True)
    view._scan_active_config = active_config
    view._set_scan_config_controls_enabled(False)
    view.sdr_snr_average_spin.setValue(0.0)
    assert view.scan_integration_label.text() == "2.0 s"
    assert active_config["integration_s"] == 2.0

    monkeypatch.setattr(view.scan_session, "is_running", lambda: False)
    view._set_scan_config_controls_enabled(True)
    assert view.scan_integration_label.text() == "0.0 s (3 FFT windows)"
    assert view._build_scan_config()["integration_s"] == 0.0
    view.close()
    app.processEvents()


def test_scan_phase_and_outcome_are_visible_separately_from_progress(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    view = _ScanView()
    assert view.scan_phase_label.text() == "IDLE"
    assert view.scan_outcome_label.isHidden()

    for stage, label in (("move", "MOVING"), ("settle", "SETTLING"), ("measure", "ACQUISITION")):
        view._on_scan_progress_updated({"current": 1, "total": 2, "stage": stage})
        assert view.scan_phase_label.text() == label
        assert view.scan_progress_label.text() == "1/2"

    view._on_scan_state_changed("paused")
    assert view.scan_phase_label.text() == "PAUSED"
    view._on_scan_state_changed("running")
    assert view.scan_phase_label.text() == "ACQUISITION"
    view._on_scan_state_changed("stopped")
    assert view.scan_phase_label.text() == "STOPPED"
    assert view.scan_outcome_label.text() == "Scan stopped."

    view._on_scan_state_changed("completed")
    assert view.scan_phase_label.text() == "COMPLETED"
    assert view.scan_outcome_label.text() == "Scan completed."
    view.close()
    app.processEvents()


def test_interpolated_map_overlays_acquired_points_and_restores_measured_view(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    view = _ScanView()
    view.resize(1100, 850)
    view.show()
    view._scan_active_center_mode = "current_position"
    view._scan_active_config = {"strategy": "grid", "center_az_deg": 120.0, "center_el_deg": 36.0, "span_deg": 2.0}
    raster = [
        {"az": az, "el": el, "value": value, "phase": "main"}
        for az, el, value in [(119.0, 35.0, -15.0), (121.0, 35.0, -12.0), (119.0, 37.0, -9.0), (121.0, 37.0, -7.0)]
    ]
    refinement = {"az": 120.25, "el": 36.5, "value": -6.0, "phase": "grid_el"}
    grid = np.array([[-15.0, -12.0], [-9.0, -7.0]])
    view._scan_plan_points = [*raster, refinement]
    view._scan_samples = [*raster, refinement]
    view._scan_current_result = {
        "strategy": "grid",
        "heatmap": {"az_values": [119.0, 121.0], "el_values": [35.0, 37.0], "grid": grid},
        "peak_estimate": {"az": 120.25, "el": 36.5, "interpolation_used": True},
    }
    view._update_scan_interpolation()
    view._refresh_scan_path_visuals()
    app.processEvents()

    widget = view.scan_heatmap_widget
    assert view.scan_interpolate_checkbox.isEnabled()
    assert len(widget._grid_cell_items) == len(raster)
    assert len(widget.sample_cells.points()) == 1
    checkbox = view.scan_interpolate_checkbox
    indicator = QPoint(7, checkbox.height() // 2)
    QTest.mouseClick(checkbox, Qt.LeftButton, pos=indicator)
    assert widget.image.image.shape == (6, 6)
    assert widget.image.axisOrder == "row-major"
    assert len(widget._grid_cell_items) == 0
    assert len(widget.acquired_marker.points()) == 5
    assert len(widget.estimated_marker.points()) == 1
    np.testing.assert_array_equal(grid, [[-15.0, -12.0], [-9.0, -7.0]])
    assert view._scan_samples == [*raster, refinement]

    QTest.mouseClick(checkbox, Qt.LeftButton, pos=indicator)
    assert widget.image.image is None
    assert len(widget._grid_cell_items) == len(raster)
    assert len(widget.acquired_marker.points()) == 0
    view.close()


def test_grid_profiles_use_one_raster_row_and_the_measured_el_cut():
    raster = [
        {"relative_az_deg": az, "relative_el_deg": el, "value": value, "phase": "main"}
        for az, el, value in [(-1.0, -0.5, -10.0), (0.5, -0.5, -8.0), (-1.0, 0.5, -2.0), (0.5, 0.5, -7.0)]
    ]
    refinement = [
        {"relative_az_deg": -0.7, "relative_el_deg": el, "value": value, "phase": "grid_el"}
        for el, value in [(-0.25, -19.0), (0.1, -16.0), (0.25, -18.0)]
    ]
    samples = [*raster, *refinement]

    assert ScanUiMixin._project_scan_profile(samples, "az", relative=True) == ([-1.0, 0.5], [-2.0, -7.0])
    assert ScanUiMixin._project_scan_profile(samples, "el", relative=True) == ([-0.25, 0.1, 0.25], [-19.0, -16.0, -18.0])
    for incomplete_cut in (refinement[:1], [refinement[0], {**refinement[1], "value": None}, refinement[2]]):
        assert ScanUiMixin._project_scan_profile([*raster, *incomplete_cut], "el", relative=True) == (
            [-0.5, 0.5], [-10.0, -2.0],
        )


def test_repeat_wait_switches_profiles_and_error_history_with_a_lost_grid_cell(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    view = _ScanView()
    view._scan_active_center_mode = "current_position"
    view._scan_active_config = {"strategy": "grid", "center_az_deg": 120.0, "center_el_deg": 36.0, "span_deg": 2.0}
    view._scan_repeat_pending = True
    azimuths = (119.0, 119.5, 120.0, 120.5, 121.0)
    elevations = (35.0, 35.5, 36.0, 36.5, 37.0)
    raster = [
        {"az": az, "el": el, "theoretical_az": 120.0, "theoretical_el": 36.0, "phase": "main",
         "value": -30.0 - 8 * (az - 120.1) ** 2 - 7 * (el - 36.2) ** 2}
        for az in azimuths for el in elevations
    ]
    missing = {**raster[-1], "status": "lost", "value": None}
    samples = raster[:-1]
    mixed = [*samples, missing]
    view._scan_plan_points = mixed
    view._scan_samples = samples
    view._scan_lost_points = [missing]
    result = {"strategy": "grid", "samples": samples, "lost_points": [missing],
              "peak_estimate": estimate_grid_peak(mixed), "heatmap": build_raster_heatmap(mixed),
              "solar_beam": {"status": "accepted", "beam_major_deg": 0.5, "beam_minor_deg": 0.4,
                             "beam_az_deg": 0.48, "beam_el_deg": 0.42,
                             "solar_diameter_deg": 0.533, "disk_source": "ephemeris", "rmse_db": 0.01,
                             "sample_count": 24}}
    view._scan_current_result = result
    view._append_scan_error_history(*view._scan_comparison_peaks(result, samples))
    view._on_scan_state_changed("completed")
    view._on_scan_interpolate_toggled(False)
    assert view.scan_interpolate_checkbox.isEnabled()
    assert view.scan_phase_label.text() == "WAITING FOR NEXT SCAN"
    assert view.scan_az_error_curve.yData[0] == 0.0
    assert view.scan_horizontal_fit_curve.xData is None
    assert view.scan_post_peak_detected_value.text() == "AZ 120.000° · EL 36.000°"
    assert view.scan_post_interpolated_peak_value.text() == "AZ 120.100° · EL 36.200°"
    assert view.scan_post_samples_value.text() == "24 · 1 lost"
    assert view.scan_post_measured_az_width_value.text() == "1.188°"
    assert view.scan_post_measured_el_width_value.text() == "1.320°"
    assert view.scan_post_solar_value.text().splitlines() == ["AZ on sky 0.480°", "EL 0.420°", "Solar diameter 0.533°"]
    assert "0.500° × 0.400°" in view.scan_post_solar_value.toolTip()
    assert len(view.scan_heatmap_widget._lost_cell_items) == 1
    lost_cell = view.scan_heatmap_widget._lost_cell_items[0]

    view.scan_interpolate_checkbox.setChecked(True)
    assert len(view.scan_horizontal_fit_curve.xData) == 65
    assert len(view.scan_vertical_fit_curve.yData) == 65
    assert np.isclose(view.scan_az_error_curve.yData[0], 0.1)
    assert np.isclose(view.scan_el_error_curve.yData[0], 0.2)
    assert view.scan_heatmap_widget._lost_cell_items == [lost_cell]
    assert len(view.scan_heatmap_widget.estimated_marker.points()) == 1
    view.scan_interpolate_checkbox.setChecked(False)
    assert view.scan_az_error_curve.yData[0] == 0.0
    assert len(view.scan_heatmap_widget.estimated_marker.points()) == 0
    view._reset_scan_postprocess_summary()
    assert view.scan_post_measured_az_width_value.text() == "-"
    assert view.scan_post_measured_el_width_value.text() == "-"
    assert view.scan_post_solar_value.isHidden()
    view.close()
    app.processEvents()


def test_interpolation_can_be_selected_during_acquisition_and_applies_at_completion(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    view = _ScanView()
    view.axis_client = None
    view.tracker = SimpleNamespace(is_running=lambda: True)
    config = {"strategy": "grid", "center_az_deg": 120.0, "center_el_deg": 36.0,
              "center_mode": "current_position", "span_deg": 2.0, "step_deg": 0.5,
              "settle_s": 0.2, "integration_s": 1.0,
              "_scan_iq_settings": SimpleNamespace(center_frequency_hz=1296e6, band_offset_hz=0.0,
                                                   bandwidth_hz=50e3, integration_s=1.0)}
    monkeypatch.setattr(view, "_build_scan_config", lambda: config)
    monkeypatch.setattr(view, "_prepare_scan_session", lambda _config: True)
    monkeypatch.setattr(view.scan_session, "start", lambda _config: view._on_scan_state_changed("running"))
    view.scan_repeat_interval_spin.setValue(3600.0)
    checkbox = view.scan_interpolate_checkbox
    widget = view.scan_heatmap_widget
    samples = [
        {"az": az, "el": el, "theoretical_az": 120.0, "theoretical_el": 36.0, "phase": "main",
         "value": -30.0 - 8 * (az - 120.1) ** 2 - 7 * (el - 36.2) ** 2}
        for az in np.arange(119.0, 121.1, 0.5) for el in np.arange(35.0, 37.1, 0.5)
    ]

    def complete_scan():
        for sample in samples:
            view._on_scan_point_measured(sample)
        assert widget.image.image is None
        assert len(widget._grid_cell_items) == len(samples)
        assert view.scan_horizontal_fit_curve.xData is None
        assert view.scan_vertical_fit_curve.yData is None
        view._on_scan_completed({"strategy": "grid", "samples": samples, "heatmap": build_raster_heatmap(samples),
                                 "peak_estimate": estimate_grid_peak(samples)})
        view._on_scan_state_changed("completed")
        assert view._scan_repeat_pending
        assert checkbox.isChecked() and widget.image.image is not None
        assert len(view.scan_horizontal_fit_curve.xData) == 65
        assert len(view.scan_vertical_fit_curve.yData) == 65
        assert view.scan_horizontal_fit_curve.opts["pen"].color() != view.scan_horizontal_curve.opts["pen"].color()
        assert np.isclose(view.scan_az_error_curve.yData[-1], 0.1)
        assert np.isclose(view.scan_el_error_curve.yData[-1], 0.2)

    assert checkbox.isEnabled()
    view.start_scan_session()
    assert checkbox.isEnabled()
    checkbox.click()
    complete_scan()
    view._start_scan_sequence(repeating=True)
    assert checkbox.isEnabled() and checkbox.isChecked()
    assert widget.image.image is None and view.scan_horizontal_fit_curve.xData is None
    assert view.scan_az_error_curve.yData.tolist() == [0.0]
    checkbox.click()
    assert not checkbox.isChecked()
    checkbox.click()
    complete_scan()
    view._stop_scan_session()
    assert checkbox.isEnabled() and checkbox.isChecked()
    assert widget.image.image is not None
    checkbox.click()
    assert widget.image.image is None and view.scan_horizontal_fit_curve.xData is None
    assert view.scan_az_error_curve.yData.tolist() == [0.0, 0.0]
    view.close()
    app.processEvents()


def test_completed_scan_with_only_lost_points_keeps_missing_cells_and_has_no_peak(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    view = _ScanView()
    view._scan_active_center_mode = "current_position"
    view._scan_active_config = {"strategy": "grid", "center_az_deg": 120.0, "center_el_deg": 35.0, "span_deg": 1.0}
    lost = {"az": 120.0, "el": 35.0, "phase": "main", "status": "lost", "value": None}
    view._scan_plan_points = [lost]
    view._scan_lost_points = [lost]
    view.scan_interpolate_checkbox.setChecked(True)
    view._on_scan_completed({"strategy": "grid", "samples": [], "lost_points": [lost], "best_point": None,
                             "peak_estimate": None, "heatmap": build_raster_heatmap([lost])})
    view._on_scan_state_changed("completed")
    assert view.scan_post_samples_value.text() == "0 · 1 lost"
    assert view.scan_post_peak_detected_value.text() == "-"
    assert view.scan_post_interpolated_peak_value.text() == "-"
    assert len(view.scan_heatmap_widget._lost_cell_items) == 1
    assert view._scan_error_history == []
    assert view.scan_interpolate_checkbox.isEnabled() and view.scan_interpolate_checkbox.isChecked()
    assert view.scan_heatmap_widget.image.image is None
    view.close()
    app.processEvents()


def test_cross_profiles_keep_axis_samples_and_report_fit_fallback():
    samples = [
        {"az": 121.0, "el": 35.0, "value": -30.0, "phase": "cross_az"},
        {"az": 121.1, "el": 35.0, "value": -15.0, "phase": "cross_el"},
        {"az": 121.1, "el": 36.0, "value": -10.0, "phase": "cross_el"},
    ]
    assert ScanUiMixin._project_scan_profile(samples, "az", relative=False, strategy="cross") == ([121.0], [-30.0])
    assert ScanUiMixin._project_scan_profile(samples, "el", relative=False, strategy="cross") == ([35.0, 36.0], [-15.0, -10.0])
    assert ScanUiMixin._scan_fit_summary({"fit_quality": {"status": "fallback", "reason": "boundary"}}) == (
        "Measured sample · boundary", "Boundary",
    )


def test_stopped_five_by_five_grid_keeps_the_measured_el_profile_and_explains_interpolation():
    from antrack.tracking.scan_grid import generate_grid_elevation_refinement, generate_grid_points

    app = QApplication.instance() or QApplication([])
    view = _ScanView()
    try:
        raster = generate_grid_points(120.0, 36.0, 2.0, 2.0, 0.5)
        cut = generate_grid_elevation_refinement(
            120.0, 36.0, 2.0, 0.5, peak_az_offset_deg=0.0, peak_el_offset_deg=0.0,
        )
        assert (len(raster), len(cut)) == (25, 3)
        view._scan_active_config = {"strategy": "grid", "span_deg": 2.0, "step_deg": 0.5}
        view._scan_active_center_mode = "tracking_relative"
        view._scan_plan_points = [*raster, *cut]
        for point in raster:
            value = -35.0 - 12.0 * (point["relative_az_deg"] ** 2 + point["relative_el_deg"] ** 2)
            view._on_scan_point_measured(dict(point, value=value))
        view._on_scan_progress_updated({"current": 26, "total": 28, "stage": "measure", "point": cut[0]})
        view.scan_interpolate_checkbox.setChecked(True)
        view._on_scan_point_measured(dict(cut[0], value=-35.75))
        view._on_scan_progress_updated({"current": 27, "total": 28, "stage": "measure", "point": cut[1]})
        view._on_scan_state_changed("stopped")
        assert view.scan_progress_label.text() == "26/28"
        assert view.scan_eta_label.text() == "Points: 26 / 28 (25 grid + 3 EL cut)"
        assert "Interpolation requires a completed scan" in view.scan_outcome_label.text()
        assert view.scan_interpolate_checkbox.isChecked()
        assert view.scan_heatmap_widget.image.image is None
        np.testing.assert_array_equal(view.scan_vertical_curve.yData, [-1, -0.5, -0.25, 0, 0.5, 1])
        assert view.scan_post_measured_el_width_value.text() == "1.000°"
        assert len(view.scan_heatmap_widget._grid_cell_items) == 25
        samples = view.scan_heatmap_widget.sample_cells
        assert samples.toolTip() == "Measured elevation-cut samples"
        assert [point.symbol() for point in samples.points()] == ["o"]

        view._on_scan_point_measured(dict(cut[1], value=-35.0))
        view._on_scan_progress_updated({"current": 28, "total": 28, "stage": "measure", "point": cut[-1]})
        view._scan_lost_points = [dict(cut[-1], value=None, status="lost")]
        view._on_scan_state_changed("stopped")
        assert view.scan_eta_label.text() == "Points: 28 / 28 (25 grid + 3 EL cut) | Lost: 1"
    finally:
        view.close()
        app.processEvents()
