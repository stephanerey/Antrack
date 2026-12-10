import logging

import numpy as np
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QWidget

from antrack.gui.scan_ui import ScanUiMixin


class _ScanView(QWidget, ScanUiMixin):
    def __init__(self):
        super().__init__()
        self.tab_10 = self
        self.thread_manager = None
        self.logger = logging.getLogger(__name__)
        self.setup_scan_ui()

    def _clear_layout(self, _layout):
        pass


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
