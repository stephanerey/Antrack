import numpy as np
import pytest

from antrack.tracking.scan_peak import (
    build_raster_heatmap,
    estimate_cross_peak,
    estimate_cut_peak,
    estimate_grid_peak,
    evaluate_profile_fit,
    interpolate_heatmap,
)


def _beam(az, el):
    dx, dy = az - 0.21, el + 0.24
    return -90.0 - 2.0 * dx**2 - 3.0 * dy**2 + 1.2 * dx * dy


def _point(az, el, value, *, center_az=0.0, center_el=0.0):
    return {
        "az": center_az + az,
        "el": center_el + el,
        "theoretical_az": center_az,
        "theoretical_el": center_el,
        "relative_az_deg": az,
        "relative_el_deg": el,
        "value": value,
    }


def _raster(value=_beam):
    return [_point(az, el, value(az, el)) for az in (-1.0, 0.0, 1.0) for el in (-1.0, 0.0, 1.0)]


def test_twisted_2d_lobe_and_its_elevation_cut_recover_true_peak():
    raster = _raster()
    peak = estimate_grid_peak(raster)
    assert peak["method"] == "quadratic_2d"
    assert (peak["az"], peak["el"], peak["value"]) == pytest.approx((0.21, -0.24, -90.0))
    assert peak["discrete_peak"] == {"az": 0.0, "el": 0.0, "value": _beam(0.0, 0.0)}
    assert peak["fit_quality"]["rmse_db"] == pytest.approx(0.0, abs=1e-9)
    az_curve = peak["profile_fits"]["az"]
    el_curve = peak["profile_fits"]["el"]
    assert evaluate_profile_fit(az_curve, [0.0, 0.21]) == pytest.approx([_beam(0.0, -0.24), -90.0])
    assert evaluate_profile_fit(el_curve, [-0.24, 0.0]) == pytest.approx([-90.0, _beam(0.21, 0.0)])

    cut_az = peak["az"]
    cut = [_point(cut_az, el, _beam(cut_az, el)) for el in (-0.6, -0.4, -0.2, 0.0, 0.2)]
    refined = estimate_grid_peak(raster, cut)
    assert refined["method"] == "quadratic_2d_el_refined"
    assert (refined["az"], refined["el"], refined["value"]) == pytest.approx((0.21, -0.24, -90.0))
    assert refined["fit_quality"]["sample_count"] == 14


def test_moving_target_fit_and_heatmap_use_the_same_offset_frame():
    raster = [
        _point(az, el, _beam(az, el), center_az=122.0 + index / 3.0, center_el=34.0 - index / 10.0)
        for index, (az, el) in enumerate((az, el) for az in (-1.0, 0.0, 1.0) for el in (-1.0, 0.0, 1.0))
    ]
    peak = estimate_grid_peak(raster, relative=True)
    assert peak["az_error_deg"] == pytest.approx(0.21)
    assert peak["el_error_deg"] == pytest.approx(-0.24)
    assert peak["az"] - peak["theoretical_az"] == pytest.approx(0.21)
    heatmap = build_raster_heatmap(raster, relative=True)
    assert heatmap["grid"].shape == (3, 3)
    assert heatmap["az_values"] == pytest.approx([-1.0, 0.0, 1.0])
    assert heatmap["grid"][1, 1] == pytest.approx(_beam(0.0, 0.0))


@pytest.mark.parametrize(
    ("samples", "reason"),
    [
        (_raster(lambda az, el: -90.0 + az - el**2), "boundary"),
        (_raster(lambda az, el: -90.0 - 0.005 * (az**2 + el**2)), "low_contrast"),
        ([point for point in _raster() if (point["az"], point["el"]) != (-1.0, -1.0)], "incomplete_neighborhood"),
        (_raster() + [_point(2.0, 2.0, -90.34)], "competing_peak"),
    ],
)
def test_unsupported_raster_maxima_leave_the_best_measured_sample(samples, reason):
    best = max(samples, key=lambda sample: sample["value"])
    peak = estimate_grid_peak(samples)
    assert peak["method"] == "best_sample"
    assert peak["value"] == best["value"]
    assert (peak["az"], peak["el"]) == (best["az"], best["el"])
    assert peak["fit_quality"]["reason"] == reason


def test_wrong_azimuth_or_cut_boundary_cannot_yield_a_combined_peak():
    raster = _raster()
    wrong_az = [_point(0.0, el, _beam(0.0, el)) for el in (-0.5, -0.25, 0.0)]
    assert estimate_grid_peak(raster, wrong_az)["fit_quality"]["reason"] == "unverified_cut_azimuth"

    boundary = [_point(0.21, el, _beam(0.21, el)) for el in (-0.22, -0.1, 0.0)]
    best = estimate_grid_peak(raster, boundary)
    assert best["method"] == "best_sample"
    assert (best["az"], best["el"]) == pytest.approx((0.21, -0.22))
    assert best["fit_quality"]["reason"] == "boundary"


def test_two_cut_fit_uses_only_1d_and_requires_the_fitted_azimuth():
    def signal(az, el):
        return -100.0 - (az - 0.3) ** 2 - (el + 0.2) ** 2

    az_cut = [_point(az, 0.0, signal(az, 0.0)) for az in (-1.0, -0.5, 0.0, 0.5, 1.0)]
    az = estimate_cut_peak(az_cut, "az")["interpolated_position"]
    el_cut = [_point(az, el, signal(az, el)) for el in (-1.0, -0.5, 0.0, 0.5, 1.0)]
    result = estimate_cross_peak(az_cut, el_cut)
    assert result["method"] == "separable_parabolic"
    assert (result["az"], result["el"], result["value"]) == pytest.approx((0.3, -0.2, -100.0))
    assert estimate_grid_peak(az_cut + el_cut)["method"] == "best_sample"


def test_profile_fit_rejects_a_point_spike_and_unresolved_far_peaks():
    samples = [_point(az, 0.0, value) for az, value in zip((-2, -1, 0, 1, 2), (-12, -12, -1, -12, -12))]
    assert estimate_cut_peak(samples, "az")["fit_quality"]["reason"] == "poor_fit"

    samples = [
        _point(az, 0.0, value)
        for az, value in zip((-3, -2, -1, 0, 1, 2, 3), (-4, -3, -1, 0, -1, -4, -0.02))
    ]
    assert estimate_cut_peak(samples, "az")["fit_quality"]["reason"] == "competing_peak"


def test_display_interpolation_preserves_samples_and_does_not_fill_missing_cells():
    grid = np.array([[0.0, 2.0, 4.0], [4.0, 6.0, np.nan], [8.0, 10.0, 12.0]])
    raw = {"az_values": [0.0, 2.0, 5.0], "el_values": [0.0, 3.0, 6.0], "grid": grid}
    rendered = interpolate_heatmap(raw, subdivisions=2)
    assert rendered["az_values"] == pytest.approx([0.0, 1.0, 2.0, 3.5, 5.0])
    assert rendered["el_values"] == pytest.approx([0.0, 1.5, 3.0, 4.5, 6.0])
    assert rendered["grid"][1, 1] == pytest.approx(3.0)
    assert np.isnan(rendered["grid"][1, 3])
    assert np.allclose(rendered["grid"][::2, ::2], grid, equal_nan=True)
    assert np.isnan(raw["grid"][1, 2])


def test_lost_row_remains_in_the_grid_and_breaks_the_peak_neighborhood():
    raster = [_point(az, el, _beam(az, el) if el != 1.0 else None)
              for az in (-1.0, 0.0, 1.0) for el in (-2.0, -1.0, 0.0, 1.0, 2.0)]
    heatmap = build_raster_heatmap(raster)
    assert np.isnan(heatmap["grid"][3]).all()
    assert np.isnan(interpolate_heatmap(heatmap, subdivisions=2)["grid"][5:8]).all()
    peak = estimate_grid_peak(raster)
    assert peak["method"] == "best_sample"
    assert peak["fit_quality"]["reason"] == "incomplete_neighborhood"
