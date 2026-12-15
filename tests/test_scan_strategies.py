from itertools import count
import os
from types import SimpleNamespace

import pytest

from antrack.gui.scan_ui import ScanUiMixin, _ScanPoseError
from antrack.tracking import scan_session
from antrack.tracking.scan_cross import estimate_cross_offset, generate_cross_points
from antrack.tracking.scan_grid import generate_grid_points
from antrack.tracking.scan_peak import (
    beam_width_at_minus_db,
    estimate_four_point_divergence_peak,
    estimate_separable_parabolic_peak,
    parabolic_profile_peak,
)
from antrack.tracking.scan_results import (
    ScanEtaEstimator,
    make_peak_estimate,
    make_scan_result,
    make_scan_sample,
    scan_error_series,
)
from antrack.tracking.scan_session import ScanSession
from antrack.tracking.scan_spiral import generate_spiral_points, spiral_samples_to_grid


def test_generate_grid_points_uses_zigzag_order():
    points = generate_grid_points(10.0, 20.0, 2.0, 2.0, 1.0, order="zigzag")
    assert len(points) == 9
    first_row = points[:3]
    second_row = points[3:6]
    assert [round(point["az"], 3) for point in first_row] == [9.0, 10.0, 11.0]
    assert [round(point["az"], 3) for point in second_row] == [11.0, 10.0, 9.0]
    assert [round(point["relative_az_deg"], 3) for point in first_row] == [-1.0, 0.0, 1.0]
    assert [round(point["relative_el_deg"], 3) for point in first_row] == [-1.0, -1.0, -1.0]


def test_generate_cross_points_and_estimate_offset():
    curves = generate_cross_points(100.0, 30.0, 2.0, 1.0)
    assert [point["relative_el_deg"] for point in curves["azimuth"]] == [0.0, 0.0, 0.0]
    assert [point["relative_az_deg"] for point in curves["elevation"]] == [0.0, 0.0, 0.0]
    az_curve = [{**point, "value": value} for point, value in zip(curves["azimuth"], [1.0, 5.0, 2.0])]
    el_curve = [{**point, "value": value} for point, value in zip(curves["elevation"], [0.5, 1.0, 4.0])]
    result = estimate_cross_offset(az_curve, el_curve, 100.0, 30.0)
    assert result["az_offset_deg"] == 0.0
    assert result["el_offset_deg"] == 1.0


def test_generate_spiral_points_respect_requested_span():
    points = generate_spiral_points(0.0, 0.0, 4.0, 0.5, turns=3)
    assert points
    max_radius = max(point["radius"] for point in points)
    assert max_radius <= 2.0 + 1e-6
    assert all(abs(point["relative_az_deg"] - point["az"]) <= 1e-9 for point in points)
    assert all(abs(point["relative_el_deg"] - point["el"]) <= 1e-9 for point in points)


def test_spiral_samples_to_grid_projects_values():
    samples = [
        {"az": -0.5, "el": -0.5, "value": 1.0},
        {"az": 0.5, "el": -0.5, "value": 2.0},
        {"az": -0.5, "el": 0.5, "value": 3.0},
        {"az": 0.5, "el": 0.5, "value": 4.0},
    ]
    heatmap = spiral_samples_to_grid(samples, 1.0)
    assert heatmap["grid"].shape == (2, 2)
    assert heatmap["grid"][1, 1] == 4.0


def test_scan_sample_records_theoretical_center_and_offsets():
    sample = make_scan_sample(
        {"az": 11.0, "el": 19.5, "phase": "coarse"},
        42.0,
        theoretical_az_deg=10.0,
        theoretical_el_deg=20.0,
        timestamp=123.0,
    )

    assert sample["az"] == 11.0
    assert sample["el"] == 19.5
    assert sample["value"] == 42.0
    assert sample["timestamp"] == 123.0
    assert sample["theoretical_az"] == 10.0
    assert sample["theoretical_el"] == 20.0
    assert sample["offset_az"] == 1.0
    assert sample["offset_el"] == -0.5


def test_scan_result_exposes_peak_estimate_and_error_trace():
    samples = [
        make_scan_sample({"az": 9.5, "el": 20.0}, 1.0, theoretical_az_deg=10.0, theoretical_el_deg=20.0),
        make_scan_sample({"az": 10.5, "el": 20.5}, 5.0, theoretical_az_deg=10.0, theoretical_el_deg=20.0),
    ]

    result = make_scan_result(strategy="grid", samples=samples, center_az_deg=10.0, center_el_deg=20.0)

    assert result["best_point"] == samples[1]
    assert result["peak_estimate"]["method"] == "best_sample"
    assert result["az_offset_deg"] == 0.5
    assert result["el_offset_deg"] == 0.5
    assert 0.68 < result["error_trace"][0]["angular_error_deg"] < 0.7
    assert result["error_trace"][0]["cross_el_error_deg"] < 0.5


def test_scan_result_offsets_follow_peak_theoretical_center():
    samples = [
        make_scan_sample({"az": 101.0, "el": 29.0}, 5.0, theoretical_az_deg=100.0, theoretical_el_deg=30.0),
    ]

    result = make_scan_result(strategy="grid", samples=samples, center_az_deg=0.0, center_el_deg=0.0)

    assert result["az_offset_deg"] == 1.0
    assert result["el_offset_deg"] == -1.0


def test_total_pointing_error_projects_azimuth_at_scan_elevation():
    peak = make_peak_estimate(
        {"az": 12.0, "el": 61.0, "value": 1.0},
        theoretical_az_deg=10.0,
        theoretical_el_deg=60.0,
    )

    assert peak["az_error_deg"] == 2.0
    assert peak["el_error_deg"] == 1.0
    assert peak["cross_el_error_deg"] == pytest.approx(1.0)
    assert peak["total_pointing_error_deg"] == pytest.approx(2.0 ** 0.5)


def test_scan_error_series_prepares_plot_values():
    series = scan_error_series(
        [
            {"az_error_deg": 1.0, "el_error_deg": -2.0, "angular_error_deg": 2.5},
            {"az_error_deg": -0.5, "el_error_deg": 0.25},
        ]
    )

    assert series["x"] == [0.0, 1.0]
    assert series["az_error_deg"] == [1.0, -0.5]
    assert series["el_error_deg"] == [-2.0, 0.25]
    assert series["angular_error_deg"][0] == 2.5
    assert series["angular_error_deg"][1] > 0.55


def test_four_point_divergence_peak_estimates_inside_best_cell():
    samples = [
        make_scan_sample({"az": 0.0, "el": 0.0}, 1.0, theoretical_az_deg=0.0, theoretical_el_deg=0.0),
        make_scan_sample({"az": 1.0, "el": 0.0}, 2.0, theoretical_az_deg=0.0, theoretical_el_deg=0.0),
        make_scan_sample({"az": 0.0, "el": 1.0}, 3.0, theoretical_az_deg=0.0, theoretical_el_deg=0.0),
        make_scan_sample({"az": 1.0, "el": 1.0}, 5.0, theoretical_az_deg=0.0, theoretical_el_deg=0.0),
    ]

    peak = estimate_four_point_divergence_peak(samples)

    assert peak is not None
    assert peak["method"] == "four_point_divergence"
    assert 0.0 < peak["az"] < 1.0
    assert 0.0 < peak["el"] < 1.0
    assert peak["confidence"] > 0.25
    assert peak["cell"]["az_min"] == 0.0


def test_scan_session_recovers_synthetic_offset():
    current = {"az": 0.0, "el": 0.0}
    true_peak = {"az": 1.0, "el": -0.5}

    def move_to(az_deg: float, el_deg: float) -> None:
        current["az"] = az_deg
        current["el"] = el_deg

    def measure(_config: dict) -> float:
        return -((current["az"] - true_peak["az"]) ** 2 + (current["el"] - true_peak["el"]) ** 2)

    session = ScanSession(thread_manager=None, move_to=move_to, measure=measure)
    session._run(
        {
            "strategy": "grid",
            "center_az_deg": 0.0,
            "center_el_deg": 0.0,
            "span_deg": 4.0,
            "step_deg": 0.5,
            "settle_s": 0.0,
            "integration_s": 0.01,
        }
    )
    result = session.latest_result
    assert result is not None
    assert abs(result["az_offset_deg"] - 1.0) <= 0.5
    assert abs(result["el_offset_deg"] + 0.5) <= 0.5
    assert result["peak_estimate"]["method"] == "quadratic_2d_el_refined"
    assert result["error_trace"]
    assert all("theoretical_az" in sample for sample in result["samples"])
    assert all("offset_az" in sample for sample in result["samples"])
    assert all("relative_az_deg" in sample for sample in result["samples"])


def test_completed_solar_grid_fits_the_raster_without_refinement(monkeypatch):
    def beam_fit(samples, *, solar_diameter_deg):
        assert solar_diameter_deg == 0.53
        assert len(samples) == 9 and all(sample["phase"] == "main" for sample in samples)
        return {"status": "unresolved", "reason": "Fixture"}

    monkeypatch.setattr(scan_session, "fit_solar_beam", beam_fit)
    session = ScanSession(move_to=lambda _az, _el: None, measure=lambda _config: -10.0)
    session._run({
        "strategy": "grid", "center_az_deg": 130.0, "center_el_deg": 40.0,
        "span_deg": 1.0, "step_deg": 0.5, "settle_s": 0.0,
        "_scan_solar_disk": (0.53, "nominal diameter"),
    })
    assert session.latest_result["solar_beam"] == {
        "status": "unresolved", "reason": "Fixture", "disk_source": "nominal diameter",
    }
    assert session.latest_result["elevation_samples"]


def test_parabolic_peak_recovers_known_sub_step_maximum():
    peak = parabolic_profile_peak([-1.0, 0.0, 1.0], [-1.5625, -0.0625, -0.5625])

    assert peak is not None
    assert peak["interpolation_used"] is True
    assert peak["interpolated_position"] == pytest.approx(0.25)


def test_parabolic_peak_falls_back_at_grid_border():
    peak = parabolic_profile_peak([0.0, 1.0, 2.0], [3.0, 2.0, 1.0])

    assert peak is not None
    assert peak["interpolation_used"] is False
    assert peak["interpolated_position"] == 0.0


def test_separable_peak_keeps_discrete_and_interpolated_coordinates():
    samples = []
    for az in (-1.0, 0.0, 1.0):
        for el in (-1.0, 0.0, 1.0):
            samples.append({"az": az, "el": el, "value": -((az - 0.25) ** 2) - ((el + 0.4) ** 2)})

    peak = estimate_separable_parabolic_peak(samples, center_az_deg=0.0, center_el_deg=0.0)

    assert peak is not None
    assert peak["discrete_peak"] == {"az": 0.0, "el": 0.0, "value": pytest.approx(-0.2225)}
    assert peak["az"] == pytest.approx(0.25)
    assert peak["el"] == pytest.approx(-0.4)
    assert peak["interpolation_used"] is True


def test_beam_width_interpolates_both_minus_3_db_crossings():
    beam = beam_width_at_minus_db([-2.0, -1.0, 0.0, 1.0, 2.0], [-8.0, -2.0, 0.0, -2.0, -8.0])

    assert beam is not None
    assert beam["left_deg"] == pytest.approx(-7.0 / 6.0)
    assert beam["right_deg"] == pytest.approx(7.0 / 6.0)
    assert beam["width_deg"] == pytest.approx(7.0 / 3.0)


def test_beam_width_is_unavailable_when_profile_never_reaches_minus_3_db():
    assert beam_width_at_minus_db([-1.0, 0.0, 1.0], [-2.0, 0.0, -2.0]) is None


def test_scan_eta_uses_observed_point_intervals_and_resets():
    estimator = ScanEtaEstimator()
    first = estimator.point_completed(current=1, total=5, monotonic_s=10.0, wall_time_s=100.0)
    second = estimator.point_completed(current=2, total=5, monotonic_s=12.0, wall_time_s=102.0)
    third = estimator.point_completed(current=3, total=5, monotonic_s=15.0, wall_time_s=105.0)

    assert first["remaining_s"] is None
    assert second["remaining_s"] == 6.0
    assert third["point_duration_s"] == 2.5
    assert third["remaining_s"] == 5.0
    estimator.reset(started_monotonic_s=20.0)
    reset = estimator.point_completed(current=1, total=3, monotonic_s=21.0, wall_time_s=200.0)
    assert reset["remaining_s"] is None


def test_manual_scan_save_uses_autosave_sample_schema_without_overwrite(tmp_path):
    result = {
        "config": {"strategy": "grid", "center_mode": "current_position", "metric": "band_power"},
        "samples": [
            {
                "az": 10.0,
                "el": -0.35,
                "value": -80.0,
                "timestamp": 123.0,
                "theoretical_az": 10.0,
                "theoretical_el": 0.0,
            }
        ],
    }
    path = tmp_path / "completed_scan.csv"

    saved = ScanUiMixin._write_completed_scan_csv(result, path, scan_id=4)

    assert saved == path
    text = path.read_text(encoding="utf-8")
    assert "session_id,scan_id,sample_index,strategy" in text
    assert ",4,1,grid,current_position,band_power" in text
    assert ",-0.35,-80.0," in text
    with pytest.raises(FileExistsError):
        ScanUiMixin._write_completed_scan_csv(result, path, scan_id=4)


def test_repeat_wait_and_pre_measure_stages_do_not_refresh_previous_heatmap():
    refresh_calls = []

    class LabelStub:
        def setText(self, text):
            self.text = text

    ui = SimpleNamespace(
        _scan_visual_reset_pending=True,
        _scan_active_center_mode="fixed",
        _scan_paused=False,
        _refresh_scan_path_visuals=lambda: refresh_calls.append(True),
        _scan_plot_coordinates=lambda _point: (10.0, 20.0),
        _set_scan_phase_label=lambda _stage: None,
        scan_progress_label=LabelStub(),
    )

    ScanUiMixin._on_scan_progress_updated(
        ui,
        {"current": 1, "total": 9, "stage": "move", "point": {"az": 10.0, "el": 20.0}},
    )

    assert refresh_calls == []
    assert ui._scan_current_stage == "move"


def test_scan_callbacks_journal_the_point_and_state_without_changing_the_export():
    events = []
    exported = []
    ui = ScanUiMixin()
    ui.telemetry = SimpleNamespace(publish=lambda *event, **timing: events.append((event, timing)))
    ui._scan_telemetry_id = "active-scan"
    ui._scan_current_stage = "queued"
    ui._scan_visual_reset_pending = False
    ui._scan_samples = []
    ui._scan_progress_total = 1
    ui._scan_active_config = {"metric": "snr_relative"}
    measurements = []
    ui.scan_last_measurement_label = SimpleNamespace(setText=measurements.append)
    ui._scan_eta = SimpleNamespace(point_completed=lambda **_kwargs: {})
    ui._update_scan_eta_label = lambda **_kwargs: None
    ui._write_scan_auto_export_sample = exported.append
    ui._refresh_scan_path_visuals = lambda: None
    ui._scan_plot_coordinates = lambda _sample: None
    ui._sync_scan_profile_metric_ranges = lambda *_args: None
    ui._update_scan_postprocess_summary = lambda: None
    ui.scan_horizontal_curve = SimpleNamespace(setData=lambda *_args: None)
    ui.scan_vertical_curve = SimpleNamespace(setData=lambda *_args: None)
    ui.status_bar = SimpleNamespace(showMessage=lambda *_args: None)

    sample = make_scan_sample(
        {"az": 10.0, "el": 20.0, "actual_az": 10.1, "actual_el": 19.9},
        -75.0,
        theoretical_az_deg=10.0,
        theoretical_el_deg=20.0,
        timestamp=1_700_000_000.0,
    )
    ui._on_scan_state_changed("running")
    ui._on_scan_point_measured(sample)
    ui._on_scan_state_changed("completed")

    assert exported == ui._scan_samples == [sample]
    assert measurements == ["Last measurement -75.00 dB"]
    assert [event[:2] for event, _ in events] == [
        ("scan_state", "scan"), ("scan_measurement", "scan"), ("scan_state", "scan"),
    ]
    assert [event[2]["scan_id"] for event, _ in events] == ["active-scan"] * 3
    measurement, timing = events[1]
    assert measurement[2]["unit"] == "dB"
    assert measurement[2]["pre_measurement_actual_az_deg"] == 10.1
    assert measurement[2]["value"] == -75.0
    assert timing["measured_at"].timestamp() == sample["timestamp"]
    assert events[2][0][2]["state"] == "completed"


def test_scan_session_emits_progress_stages_during_point_measurement():
    progress = []

    session = ScanSession(
        thread_manager=None,
        move_to=lambda az_deg, el_deg: None,
        wait_for_settle=lambda az_deg, el_deg, settle_s: None,
        measure=lambda _config: 1.0,
    )
    session.progress_updated.connect(progress.append)

    session._measure_point(
        {"az": 1.0, "el": 2.0, "relative_az_deg": 0.1, "relative_el_deg": -0.1},
        {"center_az_deg": 1.0, "center_el_deg": 2.0, "_progress_current": 3, "_progress_total": 9},
    )

    assert [snapshot["stage"] for snapshot in progress] == ["move", "settle", "measure", "done"]
    assert all(snapshot["current"] == 3 for snapshot in progress)
    assert all(snapshot["total"] == 9 for snapshot in progress)


@pytest.mark.parametrize("strategy", ["grid", "cross"])
def test_failed_scan_keeps_reason_visible_and_does_not_start_next_countdown(strategy, monkeypatch):
    from PyQt5.QtCore import QTimer
    from PyQt5.QtWidgets import QApplication, QLabel, QProgressBar, QStatusBar

    monkeypatch.setenv("QT_QPA_PLATFORM", os.environ.get("QT_QPA_PLATFORM", "offscreen"))
    app = QApplication.instance() or QApplication([])
    ui = ScanUiMixin()
    ui._scan_current_stage = "queued"
    ui._scan_paused = False
    ui._scan_samples = []
    ui._scan_active_center_mode = "tracking_relative"
    ui._scan_visual_reset_pending = False
    ui._scan_repeat_active = True
    ui._scan_repeat_pending = False
    ui._scan_repeat_countdown_timer = QTimer()
    ui._refresh_scan_path_visuals = lambda: None
    ui._scan_plot_coordinates = lambda _point: None
    ui.has_connection = lambda: True
    ui.tracker = SimpleNamespace(is_running=lambda: True)
    ui.sdr_client = SimpleNamespace(running=True)
    ui.status_bar = QStatusBar()
    ui.scan_phase_label = QLabel()
    ui.scan_outcome_label = QLabel()
    ui.scan_progress_label = QLabel()
    ui.scan_eta_label = QLabel()
    ui.scan_next_wait_label = QLabel()
    ui.scan_next_wait_bar = QProgressBar()
    reason = "The scan point is outside the available antenna travel."
    actions = []
    ui.clear_scan_probe_offset = lambda: actions.append("clear offset")
    ui._schedule_next_scan_sequence = lambda: actions.append("next")

    def settle(**_kwargs):
        raise _ScanPoseError("pose_blocked", reason)

    ui.scan_session = ScanSession(
        wait_for_settle=settle,
        measure=lambda _config: actions.append("measure"),
    )
    ui.scan_session.progress_updated.connect(ui._on_scan_progress_updated)
    ui.scan_session.error.connect(ui._on_scan_error)
    ui.scan_session.state_changed.connect(ui._on_scan_state_changed)

    ui.scan_session._run({"strategy": strategy, "center_mode": "tracking_relative"})
    app.processEvents()

    assert actions == ["clear offset"]
    assert not ui._scan_repeat_active and not ui._scan_repeat_pending
    assert not ui._scan_repeat_countdown_timer.isActive()
    assert ui.scan_next_wait_label.text() == "-"
    assert ui.scan_phase_label.text() == "ERROR"
    detail = f"Scan failed during settling. {reason}"
    assert ui.scan_outcome_label.text().startswith(detail)
    assert "Reduce the scan span" in ui.scan_outcome_label.text()
    assert ui.status_bar.currentMessage() == detail
    assert ui.scan_session.latest_failure == {"code": "pose_blocked", "message": reason}
    ui.scan_session.stop()
    assert ui.scan_outcome_label.text().startswith(detail)


def test_scan_session_includes_telemetry_snapshot_in_sample():
    session = ScanSession(
        thread_manager=None,
        move_to=lambda az_deg, el_deg: None,
        wait_for_settle=lambda az_deg, el_deg, settle_s: None,
        telemetry_provider=lambda: {"actual_az": 12.5, "actual_el": 34.5, "set_az": 13.0, "set_el": 35.0},
        measure=lambda _config: 7.0,
    )

    sample = session._measure_point(
        {"az": 13.0, "el": 35.0, "relative_az_deg": 1.0, "relative_el_deg": 2.0},
        {"center_az_deg": 12.0, "center_el_deg": 33.0, "_progress_current": 1, "_progress_total": 4},
    )

    assert sample["actual_az"] == 12.5
    assert sample["actual_el"] == 34.5
    assert sample["set_az"] == 13.0
    assert sample["set_el"] == 35.0
    assert sample["requested_offset_az"] == 1.0
    assert sample["requested_offset_el"] == 2.0
    assert sample["actual_offset_az"] == 0.5
    assert sample["actual_offset_el"] == 1.5
    assert sample["offset_error_az"] == -0.5
    assert sample["offset_error_el"] == -0.5


def test_scan_session_can_use_four_point_peak_estimator():
    current = {"az": 0.0, "el": 0.0}

    def move_to(az_deg: float, el_deg: float) -> None:
        current["az"] = az_deg
        current["el"] = el_deg

    def measure(_config: dict) -> float:
        return current["az"] + current["el"]

    session = ScanSession(thread_manager=None, move_to=move_to, measure=measure)
    session._run(
        {
            "strategy": "grid",
            "peak_estimator": "four_point_divergence",
            "center_az_deg": 0.0,
            "center_el_deg": 0.0,
            "span_deg": 2.0,
            "step_deg": 2.0,
            "settle_s": 0.0,
            "integration_s": 0.01,
        }
    )

    result = session.latest_result
    assert result is not None
    assert result["peak_estimate"]["method"] == "four_point_divergence"
    assert -1.0 < result["az_offset_deg"] < 1.0
    assert -1.0 < result["el_offset_deg"] < 1.0


def test_scan_session_can_materialize_points_around_dynamic_center():
    updates = count()
    moves = []

    def center_provider():
        index = next(updates)
        return 100.0 + 0.5 * index, 30.0 + 0.25 * index

    def move_to(az_deg: float, el_deg: float) -> None:
        moves.append((az_deg, el_deg))

    session = ScanSession(
        thread_manager=None,
        center_provider=center_provider,
        move_to=move_to,
        measure=lambda _config: 1.0,
    )
    session._run(
        {
            "strategy": "grid",
            "center_mode": "tracking_relative",
            "center_az_deg": 0.0,
            "center_el_deg": 0.0,
            "span_deg": 2.0,
            "step_deg": 2.0,
            "settle_s": 0.0,
            "integration_s": 0.01,
        }
    )

    result = session.latest_result
    assert result is not None
    assert len(moves) == len(result["raster_samples"]) + len(result["elevation_samples"])
    assert moves[0] == (99.0, 29.0)
    assert result["samples"][0]["theoretical_az"] == 100.0
    assert result["samples"][0]["theoretical_el"] == 30.0
    assert result["samples"][0]["offset_az"] == -1.0
    assert result["samples"][1]["theoretical_az"] == 100.5


def test_scan_session_prefers_enriched_move_callback_signature():
    calls = []

    def move_to(*, point: dict, config: dict) -> None:
        calls.append((point["az"], point["el"], config["center_mode"]))

    session = ScanSession(
        thread_manager=None,
        move_to=move_to,
        measure=lambda _config: 1.0,
    )
    session._run(
        {
            "strategy": "grid",
            "center_mode": "tracking_relative",
            "center_az_deg": 10.0,
            "center_el_deg": 20.0,
            "span_deg": 0.0,
            "step_deg": 1.0,
            "settle_s": 0.0,
            "integration_s": 0.01,
        }
    )

    assert calls
    assert all(call == (10.0, 20.0, "tracking_relative") for call in calls)
