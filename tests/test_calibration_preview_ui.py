import logging
from concurrent.futures import Future
from threading import Event
from types import SimpleNamespace

import numpy as np
from PyQt5.QtCore import QPointF
from PyQt5.QtWidgets import QApplication, QMainWindow, QTabWidget, QWidget
from skyfield.api import load

from antrack.gui import calibration_ui
from antrack.gui.calibration_ui import CalibrationUiMixin, _PreviewInputs, _PreviewResult, _PreviewSite
from antrack.gui.widgets.calibration import CalibrationPlots
from antrack.tracking.pass_trackability import PreviewLimits


def test_pass_preview_only_renders_latest_selection_and_defers_until_open():
    app = QApplication.instance() or QApplication([])
    submitted = []

    def submit_task(func, step_s, target, days, window, cancelled):
        future = Future()
        submitted.append((func, step_s, target, days, window, cancelled, future))
        return future

    class PreviewWindow(QMainWindow, CalibrationUiMixin):
        def __init__(self):
            super().__init__()
            self.logger = logging.getLogger(__name__)
            self.status_bar = self.statusBar()
            self.tabWidget = QTabWidget(self)
            self.setCentralWidget(self.tabWidget)
            self.tabWidget.addTab(QWidget(), "Target")
            self.tab_Calibration = QWidget()
            self.tabWidget.addTab(self.tab_Calibration, "Pass Preview")
            self.thread_manager = SimpleNamespace(submit_task=submit_task)
            self.ephem = SimpleNamespace()
            self.applied = []
            self._setup_calibration_tab()

        def _apply_calibration_track(self, track):
            self.applied.append(track)

    window = PreviewWindow()
    try:
        target_a = ("Artificial Satellite", "Target A")
        target_b = ("Artificial Satellite", "Target B")
        window.request_calibration_plot_refresh(target=target_a)
        assert not window._calibration_timer.isActive()
        assert not submitted

        window.tabWidget.setCurrentWidget(window.tab_Calibration)
        assert window._calibration_timer.isActive()
        window._poll_calibration_preview()
        assert submitted[0][2] == target_a
        assert submitted[0][-1].set_running_or_notify_cancel()

        window.request_calibration_plot_refresh(target=target_b)
        assert submitted[0][-2].is_set()
        window._poll_calibration_preview()
        assert len(submitted) == 1
        submitted[0][-1].set_result({"name": "Target A"})
        window._poll_calibration_preview()
        assert window.applied == []
        assert submitted[1][2] == target_b
        assert submitted[1][3] == 1

        submitted[1][-1].set_result({"name": "Target B"})
        window._poll_calibration_preview()
        assert window.applied == [{"name": "Target B"}]
        assert not window._calibration_timer.isActive()

        window.pass_range_combo.setCurrentIndex(3)
        window._poll_calibration_preview()
        assert submitted[2][2:5] == (target_b, 7, None)
        window.pass_range_combo.setCurrentIndex(4)
        window._poll_calibration_preview()
        assert submitted[3][2:5] == (target_b, 30, None)
        assert submitted[2][-1].cancelled()
        window.pass_range_combo.setCurrentIndex(5)
        window._poll_calibration_preview()
        assert submitted[4][2:5] == (target_b, 365, None)
    finally:
        window.close_calibration_preview()
        window.close()
        app.processEvents()


def test_spacecraft_preview_fetches_selected_days_once_and_reuses_forecast_for_chart():
    timescale = load.timescale(builtin=True)
    fixed_now = timescale.utc(2024, 5, 7)
    requests = []

    def ensure(name, start, end):
        assert start.utcoffset().total_seconds() == 0
        assert end.utcoffset().total_seconds() == 0
        requests.append((name, start, end))
        return False  # The cache retains partially available data.

    def spacecraft(name, times, *, forecast):
        assert name == "BepiColombo" and forecast and requests
        relative = times.tt - float(fixed_now.tt)
        elevation = np.where((relative >= 9) & (relative <= 10), 10.0, np.nan)
        return np.zeros_like(relative).tolist(), elevation.tolist()

    service = SimpleNamespace(
        observer=SimpleNamespace(timescale=SimpleNamespace(now=lambda: fixed_now, tt_jd=timescale.tt_jd)),
        ensure_spacecraft_forecast=ensure,
        cached_spacecraft_az_el=spacecraft,
    )
    window = SimpleNamespace(ephem=service)
    target = ("Spacecraft", "BepiColombo")
    build = CalibrationUiMixin._build_calibration_track
    result = build(window, 2.0, target, 30, None, Event())
    assert len(requests) == 1
    name, start, end = requests[0]
    assert name == target[1]
    assert (end - start).total_seconds() == 30 * 86400
    assert result.forecast.coverage == "partial"
    assert result.rows[0][0] == "2024-05-16"
    assert result.rows[0][1:3] == ("—", "—")
    assert set(result.track["el"]) == {10.0}
    selected = build(window, 2.0, target, 30, result.forecast.windows[0], Event())
    assert len(requests) == 1
    assert selected.forecast is None
    assert selected.track == result.track


def test_preview_at_another_site_uses_only_its_independent_trajectory():
    timescale = load.timescale(builtin=True)
    now = timescale.utc(2024, 5, 7)
    observer = SimpleNamespace(timescale=SimpleNamespace(now=lambda: now, tt_jd=timescale.tt_jd))
    requests = []

    def separate_site(object_type, **coordinates):
        requests.append((object_type, coordinates))
        return SimpleNamespace(observer=observer, cached_spacecraft_az_el=sample)

    def sample(_name, times, *, forecast):
        assert forecast
        return np.full_like(times.tt, 20.0).tolist(), np.full_like(times.tt, 30.0).tolist()

    service = SimpleNamespace(observer=object(), for_preview_observer=separate_site)
    inputs = _PreviewInputs(service, _PreviewSite(40.0, -3.0, 650.0), PreviewLimits())
    window = SimpleNamespace(ephem=service)

    result = CalibrationUiMixin._build_calibration_track(
        window, 2.0, ("Spacecraft", "BepiColombo"), 1, None, Event(), inputs=inputs,
    )

    assert requests == [("Spacecraft", {"latitude_deg": 40.0, "longitude_deg": -3.0, "elevation_m": 650.0})]
    assert service.observer is not observer
    assert result.alternate_site and not result.has_horizon
    assert result.trackability[0].state == "Feasible"


def test_time_plot_keeps_elevation_and_pass_markers_on_the_right_scale_after_resize():
    app = QApplication.instance() or QApplication([])
    plots = CalibrationPlots()
    track = {
        "minutes": [0.0, 73.0, 177.0, 279.0],
        "az": [141.0, 165.0, 190.0, 204.0],
        "el": [7.5, 15.8, 12.0, 9.0],
        "site_horizon_el": [7.5, 3.0, 2.5, 9.0],
        "aos_idx": 0,
        "los_idx": 3,
        "max_idx": 1,
        "now_idx": 2,
    }
    try:
        plots.resize(960, 420)
        plots.show()
        app.processEvents()
        plots.update_from_track(track)

        azimuth = plots.time_plot.getViewBox()
        elevation = plots._elevation_view
        assert plots.time_plot.getAxis("right").linkedView() is elevation
        assert plots.curve_az.getViewBox() is azimuth
        for item in (plots.curve_el, plots.curve_zero, plots.curve_horizon, plots._time_horizon_fill):
            assert item.getViewBox() is elevation
        assert plots._time_horizon_fill.opts["fillLevel"] == 0.0

        markers = (
            (plots.t_aos, plots.vline_aos, 0),
            (plots.t_peak, None, 1),
            (plots.t_now, plots.vline_now, 2),
            (plots.t_los, plots.vline_los, 3),
        )
        for width, height in ((960, 420), (740, 360)):
            plots.resize(width, height)
            app.processEvents()
            assert elevation.sceneBoundingRect() == azimuth.sceneBoundingRect()
            assert elevation.viewRange()[1] == [-5.0, 95.0]
            for marker, line, index in markers:
                x, y = track["minutes"][index], track["el"][index]
                assert marker.getViewBox() is elevation
                marker_x, marker_y = marker.getData()
                assert list(marker_x) == [x]
                assert list(marker_y) == [y]
                if line is not None:
                    assert line.getViewBox() is azimuth
                    assert line.value() == x
                    marker_scene_x = elevation.mapViewToScene(QPointF(x, y)).x()
                    line_scene_x = azimuth.mapViewToScene(QPointF(x, 0.0)).x()
                    np.testing.assert_allclose(marker_scene_x, line_scene_x, rtol=0, atol=0.01)
    finally:
        plots.close()
        app.processEvents()


def test_polar_horizon_fill_stops_at_zero_elevation():
    app = QApplication.instance() or QApplication([])
    plots = CalibrationPlots()
    azimuths = list(range(361))
    track = {"az": [170.0, 190.0], "el": [25.0, 25.0], "minutes": [0.0, 1.0]}
    try:
        plots.update_from_track({**track, "polar_horizon": (azimuths, [9.0] * 361)})
        fill = plots._polar_horizon_fill.path()
        assert fill.contains(QPointF(85.0, 0.0))
        assert not fill.contains(QPointF(75.0, 0.0))
        assert not fill.contains(QPointF(95.0, 0.0))

        elevations = -9.0 * np.sin(np.deg2rad(azimuths))
        plots.update_from_track({**track, "polar_horizon": (azimuths, elevations)})
        fill = plots._polar_horizon_fill.path()
        assert fill.contains(QPointF(-85.0, 0.0))
        assert not fill.contains(QPointF(85.0, 0.0))
        assert not fill.contains(QPointF(95.0, 0.0))
    finally:
        plots.close()
        app.processEvents()


def test_before_tracking_plans_from_read_only_axis_snapshot_and_invalidates_on_replay(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(calibration_ui, "monotonic", lambda: 100.0)
    ts = load.timescale(builtin=True)
    now = ts.utc(2026, 12, 9, 12)
    utc = SimpleNamespace(now=lambda: now, tt_jd=ts.tt_jd)
    requested = []

    def submit_task(func, *args):
        future = Future()
        requested.append((func, args, future))
        return future

    class Window(QMainWindow, CalibrationUiMixin):
        def __init__(self):
            super().__init__()
            self.logger = logging.getLogger(__name__)
            self.tabWidget = QTabWidget(self)
            self.setCentralWidget(self.tabWidget)
            self.tab_Calibration = QWidget()
            self.tabWidget.addTab(self.tab_Calibration, "Pass Preview")
            self.thread_manager = SimpleNamespace(submit_task=submit_task)
            self.ephem = SimpleNamespace(observer=SimpleNamespace(latitude=48.0, longitude=7.5, altitude=200.0))
            self.settings = {
                "ANTENNA": {"az_position_offset": 5.0, "el_position_offset": 2.0},
                "AXIS_REPOSITIONING": {
                    "limits_source": "local", "az_travel_min_deg": -20, "az_travel_max_deg": 340,
                    "az_min_rate_deg_s": 1.5, "el_min_rate_deg_s": 1.0, "settle_s": 2.0,
                },
            }
            self.axis_client = SimpleNamespace(
                current_mode=lambda: "axis_driver", backend_name="axis_driver", polling_intervals=(0.2, 1.0),
            )
            self.records = {
                "antenna_connection": SimpleNamespace(
                    valid=True, source="axis_driver", sequence=10, payload={"state": "CONNECTED"},
                ),
                "antenna": SimpleNamespace(
                    valid=True, source="axis_driver", sequence=11, measured_monotonic=99.9,
                    payload={"az_uncorrected": 350.0, "el_uncorrected": 40.0},
                ),
            }
            self.telemetry = SimpleNamespace(latest=self.records.get)
            self.has_connection = lambda: True
            self.tracking_permission = lambda: SimpleNamespace(allowed=True, reasons=())
            self._motion_controller_running = lambda: False
            self.preview_axes_stationary = lambda: True
            self._setup_calibration_tab()

    window = Window()
    try:
        window.show()
        track = {"start_tt": now.tt, "minutes": [0.0, 0.5, 1.0, 1.5], "az": [30.0] * 4, "el": [42.0] * 4}
        window._reacquisition_track = _PreviewResult(None, track, timescale=utc)
        window._pass_preview_tabs.setCurrentWidget(window._pass_assessment_panel)
        [(planner, args, future)] = requested
        assert "Calculating" in window.pass_reacquisition_status.text()
        future.set_result(planner(*args))
        window._poll_reacquisition_preview()
        text = window.pass_reacquisition_status.text()
        assert "Preview only · Reposition" in text
        assert "AZ 25.00°, EL 40.00° (CW)" in text
        assert "Estimated reacquisition 2026-12-09 12:00:30 UTC" in text
        assert "≤26 s" in text
        assert "Limits source: local" in window.pass_reacquisition_status.toolTip()

        window.pass_reacquisition_simulate.click()
        assert window.pass_simulation_panel.isVisible()
        assert "Simulation · Positioning" in window.pass_simulation_readout.text()
        assert "AZ -10.00°, EL 40.00°" in window.pass_simulation_readout.text()
        wait_index = next(index for index, frame in enumerate(window._reacquisition_frames) if frame.phase == "waiting")
        window.pass_simulation_position.setValue(wait_index)
        assert "Waiting target" in window.pass_simulation_readout.text()
        assert "AZ 25.00°, EL 40.00°" in window.pass_simulation_readout.text()
        window.pass_simulation_position.setValue(window.pass_simulation_position.maximum())
        assert "Tracking predicted pass" in window.pass_simulation_readout.text()
        window.pass_simulation_stop.click()
        assert not window.pass_simulation_panel.isVisible()
        assert window.pass_simulation_readout.text() == ""
        assert window.pass_simulation_position.maximum() == 0
        assert window.pass_reacquisition_simulate.isEnabled()

        window.pass_reacquisition_simulate.click()
        assert window.pass_simulation_panel.isVisible()
        window.pass_rehearsal_run.click()
        assert "Rehearsal · Positioning" in window.pass_simulation_readout.text()
        assert not window.pass_simulation_position.isEnabled()
        for _ in window._reacquisition_frames:
            if not window._rehearsal_timer.isActive():
                break
            window._advance_reacquisition_rehearsal()
        assert not window._rehearsal_timer.isActive()
        assert "Tracking handoff" in window.pass_simulation_readout.text()
        assert window.pass_rehearsal_run.isEnabled()

        window.pass_rehearsal_run.click()
        window.pass_rehearsal_fault.click()
        assert "Rehearsal · Hold" in window.pass_simulation_readout.text()
        assert "stale" in window.pass_simulation_readout.text()
        stopped_position = window._rehearsal_axis.position
        window._advance_reacquisition_rehearsal()
        assert window._rehearsal_axis.position == stopped_position

        window.pass_rehearsal_run.click()
        window.pass_simulation_stop.click()
        assert "Rehearsal · Stopped" in window.pass_simulation_readout.text()
        assert not window._rehearsal_timer.isActive()

        window.pass_rehearsal_run.click()
        assert window._rehearsal_timer.isActive()
        window._replay_display_active = True
        window._poll_reacquisition_preview()
        assert "Hold. Session Replay is active" in window.pass_reacquisition_status.text()
        assert not window.pass_reacquisition_refresh.isEnabled()
        assert not window.pass_reacquisition_status.toolTip()
        assert not window.pass_simulation_panel.isVisible()
        assert not window.pass_reacquisition_simulate.isEnabled()
        assert not window._rehearsal_timer.isActive()

        window._replay_display_active = False
        window._calibration_site = _PreviewSite(49.0, 7.5, 200.0)
        window._poll_reacquisition_preview()
        assert "active observing site" in window.pass_reacquisition_status.text()
        window._calibration_site = None
        window.records["antenna"].measured_monotonic = 20.0
        window._poll_reacquisition_preview()
        assert "stale" in window.pass_reacquisition_status.text()
        window.records["antenna"].measured_monotonic = 99.9
        window.preview_axes_stationary = lambda: False
        window._poll_reacquisition_preview()
        assert "stopped readback" in window.pass_reacquisition_status.text()

        window.preview_axes_stationary = lambda: True
        window.settings["AXIS_REPOSITIONING"]["az_travel_min_deg"] = -10
        window.settings["AXIS_REPOSITIONING"]["az_travel_max_deg"] = 350
        window._poll_reacquisition_preview()
        assert "unique turn" in window.pass_reacquisition_status.text()
        assert len(requested) == 1

        window.records["antenna"].payload["az_uncorrected"] = 25.0
        shifted_track = {**track, "start_tt": ts.utc(2026, 12, 9, 12, 1).tt}
        window._reacquisition_track = _PreviewResult(None, shifted_track, timescale=utc)
        window._poll_reacquisition_preview()
        planner, args, future = requested[-1]
        future.set_result(planner(*args))
        window._poll_reacquisition_preview()
        assert "Wait at current position (no move)" in window.pass_reacquisition_status.text()
    finally:
        window.close_calibration_preview()
        window.close()
        app.processEvents()
