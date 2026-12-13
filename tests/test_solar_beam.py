import json
import math

import numpy as np
import pytest

from antrack.tracking.solar_beam import fit_solar_beam


def _sky_direction(sun_az, sun_el, x, y):
    """Inverse projection to build independent encoder samples."""
    azimuth, elevation = np.radians((sun_az, sun_el))
    center = np.array([np.cos(elevation) * np.cos(azimuth), np.cos(elevation) * np.sin(azimuth), np.sin(elevation)])
    along_az = np.array([-np.sin(azimuth), np.cos(azimuth), 0.0])
    along_el = np.array([-np.sin(elevation) * np.cos(azimuth), -np.sin(elevation) * np.sin(azimuth), np.cos(elevation)])
    distance_deg = math.hypot(x, y)
    if not distance_deg:
        return sun_az, sun_el
    distance = math.radians(distance_deg)
    p = center * np.cos(distance) + np.sin(distance) * (x * along_az + y * along_el) / distance_deg
    return math.degrees(math.atan2(p[1], p[0])) % 360.0, math.degrees(math.asin(p[2]))


def _simulate(*, widths=(0.85, 0.60), diameter=0.57, step=0.15, span=1.65, saved=False):
    # Uniform area samples independent of the fitter's disk quadrature.
    index = np.arange(2048)
    phase = index * (np.pi * (3.0 - np.sqrt(5.0)))
    radius = (diameter / 2.0) * np.sqrt((index + 0.5) / len(index))
    angle = np.deg2rad(34.0)
    sigma_major, sigma_minor = np.array(widths) / np.sqrt(8.0 * np.log(2.0))
    grid = np.arange(-span, span + 1e-9, step)
    rng = np.random.default_rng(23)
    samples = []
    for ix, x in enumerate(grid):
        for iy, y in enumerate(grid):
            dx = x - 0.13 - radius * np.cos(phase)
            dy = y + 0.09 - radius * np.sin(phase)
            u = dx * np.cos(angle) + dy * np.sin(angle)
            v = dy * np.cos(angle) - dx * np.sin(angle)
            response = np.mean(np.exp(-0.5 * ((u / sigma_major) ** 2 + (v / sigma_minor) ** 2)))
            power_db = -45.0 + 10.0 * np.log10(0.7 + 0.35 * response + rng.normal(0.0, 0.001))
            sun_az = (359.7 + ix * 0.035) % 360
            sun_el = 67.0 + iy * 0.02
            az, el = _sky_direction(sun_az, sun_el, x, y)
            row = {"phase": "main", "value": float(power_db)}
            if saved:
                row.update(
                    actual_az_deg=az, actual_el_deg=el, theoretical_az_deg=sun_az,
                    theoretical_el_deg=sun_el, requested_metric="band_power",
                )
            else:
                row.update(
                    # Stale command/snapshot values must not be used in the fit.
                    az=az + 30, el=el, actual_az=az + 30, actual_el=el,
                    theoretical_az_live=sun_az + 20, theoretical_el_live=sun_el,
                    iq_evidence={"last_pose": {
                        "az_deg": az, "el_deg": el,
                        "theoretical_az_deg": sun_az, "theoretical_el_deg": sun_el,
                    }},
                )
            samples.append(row)
    return samples


@pytest.mark.parametrize("saved", [False, True])
def test_recovers_rotated_solar_beam_with_background_from_measured_directions(saved):
    points = _simulate(saved=saved)
    # Refinement samples and an unrelated SNR point never enter the raster fit.
    points.extend([{**points[0], "phase": "grid_el", "value": 0}, {**points[0], "requested_metric": "snr"}])
    fit = fit_solar_beam(points, solar_diameter_deg=0.57)
    assert fit["status"] == "accepted", fit
    assert fit["sample_count"] == len(points) - 2
    assert fit["beam_major_deg"] == pytest.approx(0.85, abs=0.01)
    assert fit["beam_minor_deg"] == pytest.approx(0.60, abs=0.01)
    assert fit["center_x_deg"] == pytest.approx(0.13, abs=0.01)
    assert fit["center_y_deg"] == pytest.approx(-0.09, abs=0.01)
    assert fit["angle_deg"] == pytest.approx(34.0, abs=1.0)
    assert fit["beam_minor_deg"] < fit["beam_el_deg"] < fit["beam_az_deg"] < fit["beam_major_deg"]
    assert fit["baseline_db"] == pytest.approx(-45.0 + 10 * math.log10(0.7), abs=0.015)
    assert 0 < fit["beam_major_std_deg"] < 0.01
    assert 0 < fit["rmse_db"] < 0.02
    json.dumps(fit, allow_nan=False)


def test_circular_beam_one_width_and_no_meaningful_orientation():
    fit = fit_solar_beam(_simulate(widths=(0.78, 0.78)), solar_diameter_deg=0.57)
    assert fit["status"] == "accepted", fit
    assert fit["angle_deg"] is None
    assert fit["beam_major_deg"] == pytest.approx(0.78, abs=0.01)
    assert fit["beam_minor_deg"] == pytest.approx(0.78, abs=0.01)


def test_rejects_too_few_points_or_a_raster_truncated_near_the_peak():
    points = _simulate(step=0.10, span=0.40)
    assert fit_solar_beam(points[:12])["status"] == "unresolved"
    result = fit_solar_beam(points, solar_diameter_deg=0.57)
    assert result["status"] == "unresolved"
    assert "baseline" in result["reason"]


def test_rejects_under_sampled_beam():
    result = fit_solar_beam(_simulate(widths=(0.14, 0.12), step=0.35), solar_diameter_deg=0.57)
    assert result["status"] == "unresolved"
    assert "step" in result["reason"]


def test_invalid_diameter_and_nominal_setpoints_are_not_calibration_measurements():
    regular = [{"az": i % 5, "el": i // 5, "theoretical_az": 0, "theoretical_el": 0, "value": -40} for i in range(25)]
    assert fit_solar_beam(regular)["sample_count"] == 0
    assert "diameter" in fit_solar_beam(regular, solar_diameter_deg=float("nan"))["reason"]
