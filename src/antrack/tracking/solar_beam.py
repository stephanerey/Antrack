"""Estimate a Gaussian antenna beam from a two-dimensional solar power scan."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import math

import numpy as np


DEFAULT_SOLAR_DIAMETER_DEG = 0.53
_FWHM = math.sqrt(8.0 * math.log(2.0))
_MIN_POINTS = 25
_MAX_FIT_POINTS = 2048


def _number(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _read_point(sample: Mapping) -> tuple[float, float, float] | None:
    if sample.get("phase") not in (None, "main"):
        return None
    if sample.get("requested_metric", "band_power") != "band_power":
        return None
    iq = sample.get("iq_evidence")
    pose = iq.get("last_pose") if isinstance(iq, Mapping) else None
    pose = pose if isinstance(pose, Mapping) else {}
    measured = (
        (pose.get("az_deg"), pose.get("el_deg")),
        (sample.get("actual_az_deg"), sample.get("actual_el_deg")),
        (sample.get("actual_az"), sample.get("actual_el")),
    )
    sun = (
        (pose.get("theoretical_az_deg"), pose.get("theoretical_el_deg")),
        (sample.get("theoretical_az_deg"), sample.get("theoretical_el_deg")),
        (sample.get("theoretical_az_live"), sample.get("theoretical_el_live")),
        (sample.get("theoretical_az"), sample.get("theoretical_el")),
    )
    actual = next((pair for pair in measured if all(_number(v) is not None for v in pair)), None)
    reference = next((pair for pair in sun if all(_number(v) is not None for v in pair)), None)
    power = _number(sample.get("value"))
    if actual is None or reference is None or power is None:
        return None
    if not (-90 <= actual[1] <= 90 and -90 <= reference[1] <= 90):
        return None

    # Rotate the antenna direction into the Sun's local sky frame, then
    # project radially onto the plane with true angular separation from Sun centre.
    delta_az, el, sun_el = map(math.radians, (actual[0] - reference[0], actual[1], reference[1]))
    projection = math.cos(el) * math.cos(delta_az)
    x = math.cos(el) * math.sin(delta_az)
    y = math.sin(el) * math.cos(sun_el) - projection * math.sin(sun_el)
    dot = math.sin(el) * math.sin(sun_el) + projection * math.cos(sun_el)
    transverse = math.hypot(x, y)
    separation = math.degrees(math.atan2(transverse, dot))
    if separation > 15.0:
        return None
    if transverse == 0.0:
        return 0.0, 0.0, power
    return x * separation / transverse, y * separation / transverse, power


def _disk_quadrature(radius: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Integrate a disk uniformly in azimuth and squared radius."""
    nodes, radial_weights = np.polynomial.legendre.leggauss(10)
    radii = radius * np.sqrt((nodes + 1.0) * 0.5)
    angles = np.arange(48) * (2.0 * np.pi / 48)
    return (
        (radii[:, None] * np.cos(angles)).ravel(),
        (radii[:, None] * np.sin(angles)).ravel(),
        np.repeat(radial_weights / (2.0 * angles.size), angles.size),
    )


def _model(
    params: np.ndarray, x_disk: np.ndarray, y_disk: np.ndarray, weights: np.ndarray,
    *, jacobian: bool = False,
) -> tuple[np.ndarray, np.ndarray | None]:
    x0, y0, log_sx, log_sy, angle, floor, log_amplitude = params
    cos_angle, sin_angle = math.cos(angle), math.sin(angle)
    dx, dy = x_disk - x0, y_disk - y0
    u = dx * cos_angle + dy * sin_angle
    v = dy * cos_angle - dx * sin_angle
    inv_x, inv_y = math.exp(-2.0 * log_sx), math.exp(-2.0 * log_sy)
    gaussian = np.exp(-0.5 * (u * u * inv_x + v * v * inv_y))
    weighted = gaussian * (math.exp(log_amplitude) * weights)
    signal = weighted.sum(axis=1)
    if not jacobian:
        return floor + signal, None
    derivatives = np.column_stack((
        np.sum(weighted * (u * cos_angle * inv_x - v * sin_angle * inv_y), axis=1),
        np.sum(weighted * (u * sin_angle * inv_x + v * cos_angle * inv_y), axis=1),
        np.sum(weighted * (u * u * inv_x), axis=1),
        np.sum(weighted * (v * v * inv_y), axis=1),
        np.sum(weighted * (u * v * (inv_y - inv_x)), axis=1),
        np.ones_like(signal),
        signal,
    ))
    return floor + signal, derivatives


def _least_squares(
    params: np.ndarray, lower: np.ndarray, upper: np.ndarray,
    x_disk: np.ndarray, y_disk: np.ndarray, weights: np.ndarray, power: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Damped Gauss–Newton for this small, bounded problem."""
    params = np.clip(params, lower, upper)
    damping = 0.01
    for _ in range(45):
        expected, jacobian = _model(params, x_disk, y_disk, weights, jacobian=True)
        residual = power - expected
        loss = float(residual @ residual)
        normal = jacobian.T @ jacobian
        diagonal = np.diag(np.maximum(normal.diagonal(), 1e-12))
        gradient = jacobian.T @ residual
        for _ in range(8):
            delta = np.linalg.solve(normal + damping * diagonal, gradient)
            trial = np.clip(params + delta, lower, upper)
            trial_expected, _ = _model(trial, x_disk, y_disk, weights)
            trial_residual = power - trial_expected
            trial_loss = float(trial_residual @ trial_residual)
            if trial_loss < loss:
                break
            damping *= 10.0
        else:
            break
        params = trial
        if loss - trial_loss <= 1e-10 * max(loss, 1e-12):
            break
        damping = max(damping * 0.3, 1e-8)
    expected, jacobian = _model(params, x_disk, y_disk, weights, jacobian=True)
    return params, expected, jacobian


def fit_solar_beam(samples: Iterable[Mapping], *, solar_diameter_deg: float = DEFAULT_SOLAR_DIAMETER_DEG) -> dict:
    """Fit a uniform solar disk convolved with a Gaussian in linear power.

    Input is the measured GRID raster in dB, plus actual and theoretical Sun
    directions at each point. The result is JSON serializable. All widths are
    full widths at half maximum in degrees on the sky, including the AZ/EL
    cuts. The reported standard errors describe the fit under this disk model.
    """
    diameter = _number(solar_diameter_deg)
    points = [point for sample in samples if (point := _read_point(sample)) is not None]
    available_count = len(points)
    result = {
        "status": "unresolved",
        "solar_diameter_deg": diameter,
        "sample_count": min(available_count, _MAX_FIT_POINTS),
        "available_sample_count": available_count,
    }
    if diameter is None or not 0.0 < diameter <= 5.0:
        return {**result, "reason": "The effective solar diameter must be between 0 and 5 degrees."}
    if available_count < _MIN_POINTS:
        return {**result, "reason": "A beam fit needs at least 25 raster samples with measured positions."}

    data = np.asarray(points, dtype=float)
    if available_count > _MAX_FIT_POINTS:
        # Bound the fit memory and retain the peak. A fixed seed keeps saved results reproducible.
        best_index = int(np.argmax(data[:, 2]))
        indices = np.random.default_rng(0).choice(available_count, _MAX_FIT_POINTS, replace=False)
        if best_index not in indices:
            indices[0] = best_index
        data = data[indices]
    x_deg, y_deg, data_db = data.T
    if len(np.unique(np.round(data[:, :2], 5), axis=0)) < _MIN_POINTS:
        return {**result, "reason": "The raster needs at least 25 distinct measured directions."}
    scale = float(max(np.ptp(x_deg), np.ptp(y_deg)))
    if scale == 0.0:
        return {**result, "reason": "The scan positions do not span a two-dimensional beam."}
    coords = data[:, :2] / scale
    x, y = coords.T
    if min(np.ptp(x), np.ptp(y)) < 0.05:
        return {**result, "reason": "The scan positions do not span a two-dimensional beam."}
    radius = diameter / (2.0 * scale)
    floor_db_offset = float(max(data_db))
    power = np.exp(np.clip((data_db - floor_db_offset) * (math.log(10.0) / 10.0), -700.0, 0.0))
    floor = float(np.quantile(power, 0.2))
    peak = 1.0 - floor
    if peak <= 1e-7:
        return {**result, "reason": "No solar power contrast was measured."}
    moments = np.maximum(power - floor - 0.08 * peak, 0.0)
    center = np.average(coords, axis=0, weights=moments)
    covariance = (coords - center).T @ ((coords - center) * moments[:, None]) / moments.sum()
    variances, frame = np.linalg.eigh(covariance)
    if variances[0] <= 1e-8 * max(variances[1], 1.0):
        return {**result, "reason": "The solar peak lacks two-dimensional sampling."}
    sigma_major, sigma_minor = np.sqrt(np.maximum(variances[::-1] - radius**2 / 4.0, 0.025**2))
    initial_angle = math.atan2(frame[1, 1], frame[0, 1])

    sigma_lower = max(1e-4, radius / 24.0)
    if sigma_lower >= 0.5:
        return {**result, "reason": "The scan is too small to cover the solar disk and surrounding baseline."}
    disk_x, disk_y, weights = _disk_quadrature(radius)
    x_disk, y_disk = x[:, None] - disk_x, y[:, None] - disk_y
    lower = np.array([min(x), min(y), math.log(sigma_lower), math.log(sigma_lower), -np.inf, 1e-10, -20.0])
    upper = np.array([max(x), max(y), math.log(2.0), math.log(2.0), np.inf, 1.0, math.log(1e4)])
    params = np.array([
        *center, math.log(sigma_major), math.log(sigma_minor), initial_angle, floor,
        math.log(peak * max(1.0, radius**2 / (2.0 * sigma_major * sigma_minor))),
    ])
    fit, model, jacobian = _least_squares(params, lower, upper, x_disk, y_disk, weights, power)
    offset_x, offset_y, log_sx, log_sy, angle, baseline, _ = map(float, fit)
    if log_sx < log_sy:
        log_sx, log_sy = log_sy, log_sx
        angle += np.pi / 2.0
        jacobian = jacobian[:, (0, 1, 3, 2, 4, 5, 6)]
    sx, sy = math.exp(log_sx), math.exp(log_sy)
    cos_angle, sin_angle = math.cos(angle), math.sin(angle)
    dx, dy = x - offset_x, y - offset_y
    u, v = cos_angle * dx + sin_angle * dy, cos_angle * dy - sin_angle * dx
    half_power = np.hypot(u / sx, v / sy) <= _FWHM / 2.0
    peak_shape = np.column_stack((u[half_power] / sx, v[half_power] / sy))
    if len(peak_shape) < 5 or np.linalg.eigvalsh(np.cov(peak_shape.T))[0] < 0.02:
        return {**result, "reason": "The corrected beam is too narrow for the scan step. Use a finer raster."}
    response = model - baseline
    measured_peak = float(max(response))
    off_source = response < 0.12 * measured_peak
    if (
        int(np.count_nonzero(off_source)) < 6
        or not ((u[off_source].min() < 0 < u[off_source].max()) and (v[off_source].min() < 0 < v[off_source].max()))
        or min(max(u), -min(u)) < radius + _FWHM * sx / 2.0
        or min(max(v), -min(v)) < radius + _FWHM * sy / 2.0
    ):
        return {**result, "reason": "The raster does not cover the beam and off-source baseline on all sides."}
    error = power - model
    rmse = float(np.sqrt(np.mean(error**2)))
    if measured_peak <= 5.0 * max(rmse, 1e-8):
        return {**result, "reason": "The convolved beam fit cannot be distinguished from the scan residuals."}
    residual_variance = float(error @ error / (len(power) - len(fit)))
    # The orientation of a round beam is singular. Width uncertainty can still
    # be determined if neither width depends on the unconstrained directions.
    _, singular_values, directions = np.linalg.svd(jacobian, full_matrices=False)
    resolved = singular_values > 1e-8 * singular_values[0]
    if np.any(np.sum(directions[~resolved, 2:4] ** 2, axis=0) > 0.01):
        return {**result, "reason": "The beam widths are poorly constrained by the measured raster."}
    width_variances = np.sum((directions[resolved, 2:4] / singular_values[resolved, None]) ** 2, axis=0)
    width_errors = np.sqrt(residual_variance * width_variances)
    if max(width_errors) > 0.25:
        return {**result, "reason": "The beam widths are poorly constrained by the measured raster."}

    major_deg, minor_deg = _FWHM * sx * scale, _FWHM * sy * scale
    model_db = 10.0 * np.log10(model) + floor_db_offset
    return {
        **result,
        "status": "accepted",
        "reason": None,
        "beam_major_deg": major_deg,
        "beam_minor_deg": minor_deg,
        "beam_az_deg": 1.0 / math.hypot(cos_angle / major_deg, sin_angle / minor_deg),
        "beam_el_deg": 1.0 / math.hypot(sin_angle / major_deg, cos_angle / minor_deg),
        "beam_major_std_deg": major_deg * float(width_errors[0]),
        "beam_minor_std_deg": minor_deg * float(width_errors[1]),
        "center_x_deg": offset_x * scale,
        "center_y_deg": offset_y * scale,
        "angle_deg": math.degrees(angle) % 180.0 if sx / sy >= 1.02 else None,
        "baseline_db": 10.0 * math.log10(baseline) + floor_db_offset,
        "rmse_db": float(np.sqrt(np.mean((data_db - model_db) ** 2))),
    }
