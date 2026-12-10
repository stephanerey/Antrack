from itertools import count

import pytest

from antrack.tracking.scan_session import ScanSession


def synthetic_scan(peak_az, peak_el, *, relative=False):
    motion = []
    progress = []

    def move_to(*, point, config):
        motion.append(point)

    def measure(_config):
        point = motion[-1]
        az = point["relative_az_deg"] if relative else point["az"]
        el = point["relative_el_deg"] if relative else point["el"]
        return -((az - peak_az) ** 2 + (el - peak_el) ** 2)

    ticks = count()

    def current_center():
        tick = next(ticks)
        return 115.0 + 0.2 * tick, 35.0 + 0.05 * tick

    scan = ScanSession(move_to=move_to, measure=measure, center_provider=current_center)
    scan.progress_updated.connect(progress.append)
    return scan, motion, progress


def test_grid_retains_measured_raster_and_refines_elevation_at_peak_azimuth():
    scan, _, progress = synthetic_scan(111.0, 35.3)
    scan._run({
        "strategy": "grid", "center_az_deg": 110.0, "center_el_deg": 35.0,
        "span_deg": 2.0, "step_deg": 1.0, "settle_s": 0.0, "peak_estimator": "best_sample",
    })

    result = scan.latest_result
    raster = result["raster_samples"]
    elevation = result["elevation_samples"]
    assert result["samples"] == raster + elevation
    assert len(raster) == 9 and all(point["phase"] == "main" for point in raster)
    assert result["heatmap"]["grid"].shape == (3, 3)
    assert len(elevation) == 3 and all(point["phase"] == "grid_el" for point in elevation)
    assert [point["az"] for point in elevation] == [111.0] * 3
    assert [point["el"] for point in elevation] == [34.5, 35.0, 35.5]
    assert result["best_point"] in elevation
    assert result["refinement_az_deg"] == 111.0
    announced = [event for event in progress if "planned_segment" in event]
    assert len(announced) == 1
    assert announced[0]["stage"] == "move"
    assert announced[0]["current"] == 10
    assert len(announced[0]["planned_segment"]) == 3
    assert {event["total"] for event in progress} == {12}


def test_grid_refinement_preserves_azimuth_offset_as_target_moves():
    scan, motion, _ = synthetic_scan(0.7, -0.4, relative=True)
    scan._run({
        "strategy": "grid", "center_mode": "tracking_relative",
        "span_deg": 4.0, "step_deg": 1.0, "settle_s": 0.0,
    })

    result = scan.latest_result
    refinement = [point for point in motion if point["phase"] == "grid_el"]
    azimuths = [point["az"] for point in refinement]
    assert len(set(azimuths)) == 3
    assert [point["az"] - point["theoretical_az"] for point in refinement] == pytest.approx([0.7] * 3)
    assert result["refinement_az_deg"] == pytest.approx(0.7)
    assert result["az_offset_deg"] == pytest.approx(0.7)
    assert result["el_offset_deg"] == pytest.approx(-0.4)


def test_grid_refinement_remains_within_elevation_span_at_boundary():
    scan, _, _ = synthetic_scan(110.0, 37.0)
    scan._run({
        "strategy": "grid", "center_az_deg": 110.0, "center_el_deg": 35.0,
        "span_deg": 2.0, "step_deg": 0.5, "settle_s": 0.0,
    })

    result = scan.latest_result
    assert [point["el"] for point in result["elevation_samples"]] == pytest.approx([35.5, 35.75, 36.0])
    assert result["peak_estimate"]["method"] == "best_sample"
    assert result["peak_estimate"]["el"] == result["best_point"]["el"] == 36.0


def test_cross_measures_separate_profiles_and_pivots_elevation_to_azimuth_fit():
    scan, motion, progress = synthetic_scan(110.3, 35.45)
    scan._run({
        "strategy": "cross", "center_az_deg": 110.0, "center_el_deg": 35.0,
        "span_deg": 2.0, "step_deg": 0.5, "settle_s": 0.0,
    })

    assert [point["phase"] for point in motion] == ["cross_az"] * 5 + ["cross_el"] * 5
    assert [point["el"] for point in motion[:5]] == [35.0] * 5
    assert [point["az"] for point in motion[5:]] == pytest.approx([110.3] * 5)
    assert scan.latest_result["peak_estimate"]["az"] == pytest.approx(110.3)
    assert scan.latest_result["peak_estimate"]["el"] == pytest.approx(35.45)
    assert [event["current"] for event in progress if "planned_segment" in event] == [6]


def test_stop_after_raster_discards_refinement_motion():
    scan, motion, _ = synthetic_scan(110.3, 35.0)

    def stop_at_last_raster_point(_sample):
        if len(motion) == 9:
            scan.stop()

    scan.point_measured.connect(stop_at_last_raster_point)
    scan._run({
        "strategy": "grid", "center_az_deg": 110.0, "center_el_deg": 35.0,
        "span_deg": 2.0, "step_deg": 1.0, "settle_s": 0.0,
    })

    assert len(motion) == 9
    assert scan.latest_result is None


def test_adaptive_fine_raster_uses_offsets_of_coarse_peak_for_moving_target():
    scan, motion, _ = synthetic_scan(1.0, 0.0, relative=True)
    scan._run({
        "strategy": "adaptive", "center_mode": "tracking_relative", "span_deg": 4.0,
        "step_deg": 1.0, "fine_span_deg": 0.6, "fine_step_deg": 0.3, "settle_s": 0.0,
    })

    fine = [point for point in motion if point["phase"] == "fine"]
    assert sorted({round(point["az"] - point["theoretical_az"], 5) for point in fine}) == [0.7, 1.0, 1.3]
    assert sorted({round(point["el"] - point["theoretical_el"], 5) for point in fine}) == [-0.3, 0.0, 0.3]
    assert scan.latest_result["az_offset_deg"] == pytest.approx(1.0)


def test_spiral_reports_a_measured_peak_and_bins_in_the_tracking_frame():
    scan, _, _ = synthetic_scan(0.4, -0.2, relative=True)
    scan._run({
        "strategy": "spiral", "center_mode": "tracking_relative", "span_deg": 2.0,
        "step_deg": 0.5, "settle_s": 0.0,
    })

    result = scan.latest_result
    assert result["peak_estimate"]["method"] == "best_sample"
    assert result["peak_estimate"]["value"] == result["best_point"]["value"]
    assert max(abs(result["heatmap"]["az_values"])) <= 1.5
    assert max(abs(result["heatmap"]["el_values"])) <= 1.5
