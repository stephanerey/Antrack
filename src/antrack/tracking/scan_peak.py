"""Noise peak estimators for measured scan samples."""

from __future__ import annotations

import math
import time
from collections.abc import Iterable

import numpy as np

from antrack.tracking.scan_results import make_peak_estimate


_MIN_PEAK_CONTRAST_DB = 0.05


def _finite_float(value, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return float(default)
    return result if math.isfinite(result) else float(default)


def _rounded_key(value: float) -> float:
    return round(float(value), 9)


def _sample_value(sample: dict) -> float:
    return _finite_float(sample.get("value"), float("-inf"))


def project_peak_profile(samples: Iterable[dict], axis: str) -> tuple[list[float], list[float]]:
    """Project a scan onto one axis by retaining the strongest value per coordinate."""
    if axis not in {"az", "el"}:
        raise ValueError(f"Unsupported scan profile axis: {axis}")
    projected: dict[float, float] = {}
    for sample in samples:
        coordinate = _finite_float(sample.get(axis), float("nan"))
        value = _finite_float(sample.get("value"), float("nan"))
        if not (math.isfinite(coordinate) and math.isfinite(value)):
            continue
        key = _rounded_key(coordinate)
        projected[key] = max(value, projected.get(key, float("-inf")))
    coordinates = sorted(projected)
    return [float(value) for value in coordinates], [float(projected[value]) for value in coordinates]


def parabolic_profile_peak(coordinates: Iterable[float], values: Iterable[float]) -> dict | None:
    """Fit a bracketed maximum with up to two neighboring samples per side."""
    xs = np.asarray(list(coordinates), dtype=np.float64)
    ys = np.asarray(list(values), dtype=np.float64)
    if xs.ndim != 1 or xs.size == 0 or xs.shape != ys.shape or not (np.isfinite(xs).all() and np.isfinite(ys).all()):
        return None
    order = np.argsort(xs)
    xs, ys = xs[order], ys[order]
    peak_index = int(np.argmax(ys))
    grid_position = float(xs[peak_index])
    grid_value = float(ys[peak_index])
    result = {
        "grid_position": grid_position,
        "grid_value": grid_value,
        "interpolated_position": grid_position,
        "interpolated_value": grid_value,
        "interpolation_used": False,
        "confidence": 0.0,
        "fit_quality": _fit_quality("insufficient_samples", xs.size),
    }
    if xs.size < 3 or np.any(np.diff(xs) <= 0.0):
        return result
    if peak_index == 0 or peak_index == xs.size - 1:
        result["fit_quality"] = _fit_quality("boundary", xs.size)
        return result

    local_start = max(0, peak_index - 2)
    local_stop = min(xs.size, peak_index + 3)
    local_x = xs[local_start:local_stop] - grid_position
    local_y = ys[local_start:local_stop] - grid_value
    if -max(local_y[0], local_y[-1]) < _MIN_PEAK_CONTRAST_DB:
        result["fit_quality"] = _fit_quality("low_contrast", local_x.size)
        return result
    scale = float(np.max(np.abs(local_x)))
    x = local_x / scale
    design = np.column_stack((x * x, x, np.ones_like(x)))
    fit = _checked_quadratic(design, local_y)
    if fit is None:
        result["fit_quality"] = _fit_quality("poor_fit", local_x.size)
        return result
    (a, b, c), residual, tolerance = fit
    if a >= 0.0:
        result["fit_quality"] = _fit_quality("not_a_maximum", local_x.size, residual)
        return result
    vertex = float(-b / (2 * a))
    if not (xs[peak_index - 1] - grid_position < vertex * scale < xs[peak_index + 1] - grid_position):
        result["fit_quality"] = _fit_quality("boundary", local_x.size, residual)
        return result
    other_values = np.concatenate((ys[:local_start], ys[local_stop:]))
    if _competing_peak(other_values, grid_value, residual):
        result["fit_quality"] = _fit_quality("competing_peak", local_x.size, residual)
        return result
    vertex_value = float(grid_value + (a * vertex + b) * vertex + c)
    if not math.isfinite(vertex_value) or vertex_value < grid_value - tolerance:
        result["fit_quality"] = _fit_quality("poor_fit", local_x.size, residual)
        return result

    result.update(
        {
            "interpolated_position": grid_position + vertex * scale,
            "interpolated_value": vertex_value,
            "interpolation_used": True,
            "confidence": _fit_confidence(residual, tolerance),
            "fit_quality": _fit_quality(None, local_x.size, residual),
            "profile_fit": _profile_fit(xs[local_start:local_stop], grid_position, scale, (a, b, c + grid_value)),
        }
    )
    return result


def _profile_fit(coordinates, origin: float, scale: float, coefficients) -> dict:
    return {"bounds": (float(coordinates[0]), float(coordinates[-1])), "origin": float(origin),
            "scale": float(scale), "coefficients": tuple(float(value) for value in coefficients)}


def evaluate_profile_fit(fit: dict, coordinates) -> np.ndarray:
    normalized = (np.asarray(coordinates, dtype=float) - fit["origin"]) / fit["scale"]
    return np.polyval(fit["coefficients"], normalized)


def _fit_quality(reason: str | None, sample_count: int, residual: float | None = None) -> dict:
    return {
        "status": "accepted" if reason is None else "fallback",
        "reason": reason,
        "sample_count": int(sample_count),
        "rmse_db": residual,
    }


def _checked_quadratic(design: np.ndarray, values: np.ndarray) -> tuple[np.ndarray, float | None, float] | None:
    """Fit the local lobe in dB and limit residuals relative to the measured contrast."""
    if not np.isfinite(design).all() or not np.isfinite(values).all():
        return None
    try:
        coefficients, _, rank, singular = np.linalg.lstsq(design, values, rcond=None)
    except np.linalg.LinAlgError:
        return None
    if rank < design.shape[1] or singular[-1] * 100.0 < singular[0]:
        return None
    errors = design @ coefficients - values
    tolerance = min(0.5, max(_MIN_PEAK_CONTRAST_DB, float(np.ptp(values)) * 0.12))
    residual = float(np.sqrt(np.mean(errors * errors)))
    if residual > tolerance or np.max(np.abs(errors)) > 2.0 * tolerance:
        return None
    # An exactly identified fit has no independent residual with which to judge quality.
    return coefficients, residual if len(values) > rank else None, tolerance


def _fit_confidence(residual: float | None, tolerance: float) -> float:
    """Report a heuristic quality score for accepted models."""
    return 0.55 if residual is None else 1.0 - 0.4 * residual / tolerance


def _competing_peak(other_values: np.ndarray, value: float, residual: float | None) -> bool:
    return bool(other_values.size and value - np.max(other_values) <= max(_MIN_PEAK_CONTRAST_DB, 2.0 * (residual or 0.0)))


def estimate_separable_parabolic_peak(
    samples: Iterable[dict], *, center_az_deg: float, center_el_deg: float
) -> dict | None:
    sample_list = list(samples)
    if not sample_list:
        return None
    az_xs, az_ys = project_peak_profile(sample_list, "az")
    el_xs, el_ys = project_peak_profile(sample_list, "el")
    az_peak = parabolic_profile_peak(az_xs, az_ys)
    el_peak = parabolic_profile_peak(el_xs, el_ys)
    if az_peak is None or el_peak is None:
        return None
    best_sample = max(sample_list, key=lambda point: _finite_float(point.get("value"), float("-inf")))
    peak = make_peak_estimate(
        {
            "az": az_peak["interpolated_position"],
            "el": el_peak["interpolated_position"],
            "value": max(float(az_peak["interpolated_value"]), float(el_peak["interpolated_value"])),
            "timestamp": best_sample.get("timestamp", time.time()),
        },
        method="separable_parabolic" if az_peak["interpolation_used"] or el_peak["interpolation_used"] else "grid_peak",
        theoretical_az_deg=center_az_deg,
        theoretical_el_deg=center_el_deg,
    )
    peak.update(
        {
            "discrete_peak": {
                "az": float(az_peak["grid_position"]),
                "el": float(el_peak["grid_position"]),
                "value": _finite_float(best_sample.get("value"), 0.0),
            },
            "interpolated_peak": {
                "az": float(az_peak["interpolated_position"]),
                "el": float(el_peak["interpolated_position"]),
                "value": float(peak["value"]),
            },
            "interpolation_used": bool(az_peak["interpolation_used"] or el_peak["interpolation_used"]),
            "interpolation_used_az": bool(az_peak["interpolation_used"]),
            "interpolation_used_el": bool(el_peak["interpolation_used"]),
        }
    )
    return peak


def beam_width_at_minus_db(
    coordinates: Iterable[float], values: Iterable[float], *, drop_db: float = 3.0
) -> dict | None:
    """Return linearly interpolated left/right crossings below the profile peak."""
    xs = np.asarray(list(coordinates), dtype=np.float64)
    ys = np.asarray(list(values), dtype=np.float64)
    if xs.size < 3 or xs.size != ys.size or not (np.all(np.isfinite(xs)) and np.all(np.isfinite(ys))):
        return None
    peak_index = int(np.argmax(ys))
    if peak_index == 0 or peak_index == xs.size - 1:
        return None
    level = float(ys[peak_index] - abs(float(drop_db)))

    def crossing(first_index: int, second_index: int) -> float | None:
        x0, x1 = float(xs[first_index]), float(xs[second_index])
        y0, y1 = float(ys[first_index]), float(ys[second_index])
        if math.isclose(y0, y1, rel_tol=0.0, abs_tol=1e-12):
            return None
        fraction = (level - y0) / (y1 - y0)
        if fraction < 0.0 or fraction > 1.0:
            return None
        return x0 + fraction * (x1 - x0)

    left = None
    for index in range(peak_index, 0, -1):
        if ys[index - 1] <= level <= ys[index] or ys[index] <= level <= ys[index - 1]:
            left = crossing(index - 1, index)
            if left is not None:
                break
    right = None
    for index in range(peak_index, xs.size - 1):
        if ys[index] >= level >= ys[index + 1] or ys[index] <= level <= ys[index + 1]:
            right = crossing(index, index + 1)
            if right is not None:
                break
    if left is None or right is None or right <= left:
        return None
    return {"level_db": level, "left_deg": left, "right_deg": right, "width_deg": right - left}


def _corner_map(samples: Iterable[dict], *, preserve_missing: bool = False) -> dict[tuple[float, float], dict]:
    points = {}
    for sample in samples:
        az = _finite_float(sample.get("az"), float("nan"))
        el = _finite_float(sample.get("el"), float("nan"))
        value = _sample_value(sample)
        if not (math.isfinite(az) and math.isfinite(el) and (preserve_missing or math.isfinite(value))):
            continue
        key = (_rounded_key(az), _rounded_key(el))
        if key not in points or value > _sample_value(points[key]):
            points[key] = sample
    return points


def _analysis_points(
    samples: Iterable[dict], relative: bool, *, preserve_missing: bool = False,
) -> dict[tuple[float, float], dict]:
    if not relative:
        return _corner_map(samples, preserve_missing=preserve_missing)
    points = (
        {
            **sample,
            "az": sample.get("relative_az_deg", sample.get("offset_az")),
            "el": sample.get("relative_el_deg", sample.get("offset_el")),
        }
        for sample in samples
    )
    return _corner_map(points, preserve_missing=preserve_missing)


def _absolute_peak(az: float, el: float, value: float, reference: dict, relative: bool) -> dict:
    if relative:
        az += _finite_float(reference.get("theoretical_az"))
        el += _finite_float(reference.get("theoretical_el"))
    return {"az": az, "el": el, "value": value, "timestamp": reference.get("timestamp", time.time())}


def _qualified_peak(
    point: dict,
    best: dict,
    quality: dict,
    *,
    relative: bool,
    method: str = "best_sample",
    confidence: float = 0.0,
) -> dict:
    discrete = _absolute_peak(float(best["az"]), float(best["el"]), float(best["value"]), best, relative)
    peak = make_peak_estimate(
        point,
        method=method,
        confidence=confidence,
        theoretical_az_deg=_finite_float(best.get("theoretical_az"), discrete["az"]),
        theoretical_el_deg=_finite_float(best.get("theoretical_el"), discrete["el"]),
    )
    peak.update(
        fit_quality=quality,
        discrete_peak={key: discrete[key] for key in ("az", "el", "value")},
        interpolated_peak={key: peak[key] for key in ("az", "el", "value")},
        interpolation_used=method != "best_sample",
        relative_az_deg=peak["az_error_deg"],
        relative_el_deg=peak["el_error_deg"],
    )
    return peak


def _measured_peak(best: dict, quality: dict, relative: bool) -> dict:
    point = _absolute_peak(float(best["az"]), float(best["el"]), float(best["value"]), best, relative)
    return _qualified_peak(point, best, quality, relative=relative)


def _peak_on_cut(points: dict[tuple[float, float], dict], axis: str) -> dict | None:
    varying, fixed = (0, 1) if axis == "az" else (1, 0)
    if not points or len({coordinate[fixed] for coordinate in points}) != 1:
        return None
    ordered = sorted(points, key=lambda coordinate: coordinate[varying])
    if any(not math.isfinite(_sample_value(points[coordinate])) for coordinate in ordered):
        return None
    return parabolic_profile_peak(
        (coordinate[varying] for coordinate in ordered),
        (points[coordinate]["value"] for coordinate in ordered),
    )


def estimate_cut_peak(samples: Iterable[dict], axis: str, *, relative: bool = False) -> dict | None:
    """Fit a single measured cut in its command frame."""
    if axis not in {"az", "el"}:
        raise ValueError(f"Unsupported scan profile axis: {axis}")
    return _peak_on_cut(_analysis_points(samples, relative, preserve_missing=True), axis)


def estimate_cross_peak(
    az_samples: Iterable[dict], el_samples: Iterable[dict], *, relative: bool = False,
) -> dict | None:
    """Estimate a beam maximum only from two measured one-dimensional profiles."""
    az_points = _analysis_points(az_samples, relative, preserve_missing=True)
    el_points = _analysis_points(el_samples, relative, preserve_missing=True)
    best = max((*az_points.values(), *el_points.values()), default=None, key=_sample_value)
    if best is None or not math.isfinite(_sample_value(best)):
        return None
    az_peak = _peak_on_cut(az_points, "az")
    el_peak = _peak_on_cut(el_points, "el")
    if az_peak is None or el_peak is None:
        return _measured_peak(best, _fit_quality("missing_profile", len(az_points) + len(el_points)), relative)
    for peak in (az_peak, el_peak):
        if not peak["interpolation_used"]:
            return _measured_peak(best, peak["fit_quality"], relative)
    az_position = az_peak["interpolated_position"]
    if not math.isclose(next(iter(el_points))[0], az_position, rel_tol=0.0, abs_tol=1e-8):
        return _measured_peak(best, _fit_quality("unverified_cut_azimuth", len(el_points)), relative)
    point = _absolute_peak(az_position, el_peak["interpolated_position"], el_peak["interpolated_value"], best, relative)
    quality = _combined_quality(az_peak["fit_quality"], el_peak["fit_quality"])
    peak = _qualified_peak(
        point, best, quality, relative=relative, method="separable_parabolic",
        confidence=min(az_peak["confidence"], el_peak["confidence"]),
    )
    peak["profile_fits"] = {"az": az_peak["profile_fit"], "el": el_peak["profile_fit"]}
    return peak


def _combined_quality(*parts: dict) -> dict:
    residuals = [part["rmse_db"] for part in parts if part["rmse_db"] is not None]
    return _fit_quality(None, sum(part["sample_count"] for part in parts), max(residuals, default=None))


def _local_raster_fit(points: dict[tuple[float, float], dict], best: dict) -> tuple[tuple | None, dict]:
    peak_az, peak_el = _rounded_key(best["az"]), _rounded_key(best["el"])
    az_values = sorted({az for az, _ in points})
    el_values = sorted({el for _, el in points})
    if min(len(az_values), len(el_values)) < 3:
        return None, _fit_quality("insufficient_samples", len(points))
    az_index, el_index = az_values.index(peak_az), el_values.index(peak_el)
    if az_index in {0, len(az_values) - 1} or el_index in {0, len(el_values) - 1}:
        return None, _fit_quality("boundary", len(points))
    local_az = az_values[az_index - 1:az_index + 2]
    local_el = el_values[el_index - 1:el_index + 2]
    neighborhood = [(az, el) for el in local_el for az in local_az]
    if any(coordinate not in points or not math.isfinite(_sample_value(points[coordinate]))
           for coordinate in neighborhood):
        return None, _fit_quality("incomplete_neighborhood", len(points))

    peak_value = float(best["value"])
    local_values = np.array([float(points[coordinate]["value"]) - peak_value for coordinate in neighborhood])
    if -np.max(local_values[[1, 3, 5, 7]]) < _MIN_PEAK_CONTRAST_DB:
        return None, _fit_quality("low_contrast", len(neighborhood))
    offsets = np.asarray(neighborhood) - [peak_az, peak_el]
    scale = np.max(np.abs(offsets), axis=0)
    x, y = (offsets / scale).T
    design = np.column_stack((x * x, x * y, y * y, x, y, np.ones_like(x)))
    fit = _checked_quadratic(design, local_values)
    if fit is None:
        return None, _fit_quality("poor_fit", len(neighborhood))
    (xx, xy, yy, linear_x, linear_y, constant), residual, tolerance = fit
    hessian = np.array([[2.0 * xx, xy], [xy, 2.0 * yy]])
    stronger, weaker = np.linalg.eigvalsh(hessian)
    if weaker >= 0 or -weaker < max(_MIN_PEAK_CONTRAST_DB, -stronger / 100.0):
        return None, _fit_quality("not_a_maximum", len(neighborhood), residual)
    vertex = np.linalg.solve(hessian, -np.array([linear_x, linear_y]))
    az, el = vertex * scale + [peak_az, peak_el]
    if not (local_az[0] < az < local_az[-1] and local_el[0] < el < local_el[-1]):
        return None, _fit_quality("boundary", len(neighborhood), residual)
    local_keys = set(neighborhood)
    outside = np.array([_sample_value(sample) for coordinate, sample in points.items() if coordinate not in local_keys])
    if _competing_peak(outside, peak_value, residual):
        return None, _fit_quality("competing_peak", len(neighborhood), residual)
    vertex_value = peak_value + constant + float(0.5 * np.dot([linear_x, linear_y], vertex))
    if not math.isfinite(vertex_value) or vertex_value < peak_value - tolerance:
        return None, _fit_quality("poor_fit", len(neighborhood), residual)
    quality = _fit_quality(None, len(neighborhood), residual)
    fit_x, fit_y = vertex
    profiles = {
        "az": _profile_fit(local_az, peak_az, scale[0],
                           (xx, xy * fit_y + linear_x, (yy * fit_y + linear_y) * fit_y + constant + peak_value)),
        "el": _profile_fit(local_el, peak_el, scale[1],
                           (yy, xy * fit_x + linear_y, (xx * fit_x + linear_x) * fit_x + constant + peak_value)),
    }
    return (float(az), float(el), vertex_value, _fit_confidence(residual, tolerance), profiles), quality


def estimate_grid_peak(
    raster_samples: Iterable[dict], elevation_samples: Iterable[dict] = (), *,
    relative: bool = False, method: str = "auto",
) -> dict | None:
    """Fit a measured raster and, when present, refine the result with its elevation cut."""
    raster = _analysis_points(raster_samples, relative, preserve_missing=True)
    refinement = _analysis_points(elevation_samples, relative, preserve_missing=True)
    raster_best = max(raster.values(), key=_sample_value, default=None)
    if raster_best is None or not math.isfinite(_sample_value(raster_best)):
        return None
    best = max((raster_best, *refinement.values()), key=_sample_value)
    if method == "best_sample":
        return _measured_peak(best, _fit_quality("measured_only", len(raster) + len(refinement)), relative)
    experimental = method in {"4point", "four_point", "four_point_divergence", "divergence"}
    if experimental:
        estimate = estimate_four_point_divergence_peak(raster.values())
        candidate = None if estimate is None else (
            estimate["az"], estimate["el"], estimate["value"], estimate["confidence"], {},
        )
        quality = _fit_quality("insufficient_samples", len(raster)) if estimate is None else {
            **_fit_quality(None, 4), "status": "experimental",
        }
    else:
        candidate, quality = _local_raster_fit(raster, raster_best)
    if candidate is None:
        return _measured_peak(best, quality, relative)
    az, el, value, confidence, profiles = candidate
    method_name = "four_point_divergence" if experimental else "quadratic_2d"
    if refinement:
        cut = _peak_on_cut(refinement, "el")
        anchored = math.isclose(next(iter(refinement))[0], az, rel_tol=0.0, abs_tol=1e-8)
        if cut is not None and cut["interpolation_used"] and anchored:
            el, value = cut["interpolated_position"], cut["interpolated_value"]
            profiles["el"] = cut["profile_fit"]
            confidence = min(confidence, cut["confidence"])
            if not experimental:
                quality = _combined_quality(quality, cut["fit_quality"])
                method_name = "quadratic_2d_el_refined"
        elif not experimental:
            reason = "unverified_cut_azimuth" if not anchored else "missing_profile"
            cut_quality = cut["fit_quality"] if cut is not None and anchored else _fit_quality(reason, len(refinement))
            return _measured_peak(best, cut_quality, relative)
    point = _absolute_peak(az, el, value, best, relative)
    peak = _qualified_peak(point, best, quality, relative=relative, method=method_name, confidence=confidence)
    peak["profile_fits"] = profiles
    return peak


def build_raster_heatmap(samples: Iterable[dict], *, relative: bool = False) -> dict | None:
    """Retain the rectangular measured grid in antenna coordinates or target-relative offsets."""
    points = _analysis_points(samples, relative, preserve_missing=True)
    az_values = sorted({az for az, _ in points})
    el_values = sorted({el for _, el in points})
    if not points or len(az_values) * len(el_values) > 4 * len(points):
        return None
    az_columns = {az: column for column, az in enumerate(az_values)}
    el_rows = {el: row for row, el in enumerate(el_values)}
    grid = np.full((len(el_values), len(az_values)), np.nan)
    for (az, el), sample in points.items():
        grid[el_rows[el], az_columns[az]] = _finite_float(sample.get("value"), float("nan"))
    return {"az_values": np.asarray(az_values), "el_values": np.asarray(el_values), "grid": grid}


def interpolate_heatmap(heatmap: dict, *, subdivisions: int = 5) -> dict | None:
    """Subdivide measured cells bilinearly while retaining unsupported holes."""
    az = np.asarray(heatmap["az_values"], dtype=float)
    el = np.asarray(heatmap["el_values"], dtype=float)
    grid = np.asarray(heatmap["grid"], dtype=float)
    if az.ndim != 1 or el.ndim != 1 or min(az.size, el.size) < 2 or grid.shape != (el.size, az.size):
        return None
    if not all(np.all(np.isfinite(values)) and np.all(np.diff(values) > 0.0) for values in (az, el)):
        return None
    subdivisions = min(int(subdivisions), 511 // (max(az.size, el.size) - 1))
    finite = np.isfinite(grid)
    complete_cells = finite[:-1, :-1] & finite[1:, :-1] & finite[:-1, 1:] & finite[1:, 1:]
    if subdivisions < 2 or not complete_cells.any():
        return None
    grid = np.where(finite, grid, np.nan)

    def interpolate_axis(values):
        # Include both end nodes and retain measured coordinates exactly.
        positions = np.arange((values.size - 1) * subdivisions + 1)
        right = np.minimum(positions // subdivisions + 1, values.size - 1)
        fraction = positions / subdivisions - (right - 1)
        dense = np.interp(positions, np.arange(values.size) * subdivisions, values)
        return dense, right, fraction

    dense_az, right, az_fraction = interpolate_axis(az)
    dense_el, upper, el_fraction = interpolate_axis(el)
    column_weight = az_fraction[np.newaxis, :]
    row_weight = el_fraction[:, np.newaxis]
    surface = np.zeros((dense_el.size, dense_az.size))
    for row, y_weight in ((upper - 1, 1.0 - row_weight), (upper, row_weight)):
        for column, x_weight in ((right - 1, 1.0 - column_weight), (right, column_weight)):
            weight = y_weight * x_weight
            corner = grid[np.ix_(row, column)]
            surface += np.where(weight > 0.0, corner, 0.0) * weight
    return {"az_values": dense_az, "el_values": dense_el, "grid": surface}


def find_best_four_point_cell(samples: Iterable[dict]) -> dict | None:
    """Return the best complete adjacent 4-point cell from a grid-like sample set."""
    points = _corner_map(samples, preserve_missing=True)
    if not points:
        return None
    az_values = sorted({key[0] for key in points})
    el_values = sorted({key[1] for key in points})
    best_cell = None
    best_score = float("-inf")

    for az_index in range(len(az_values) - 1):
        for el_index in range(len(el_values) - 1):
            x0 = az_values[az_index]
            x1 = az_values[az_index + 1]
            y0 = el_values[el_index]
            y1 = el_values[el_index + 1]
            keys = [(x0, y0), (x1, y0), (x0, y1), (x1, y1)]
            if any(key not in points for key in keys):
                continue
            corners = [points[key] for key in keys]
            values = np.asarray([corner["value"] for corner in corners], dtype=np.float64)
            if not np.isfinite(values).all():
                continue
            score = float(np.max(values) + np.mean(values) * 1e-3)
            if score > best_score:
                best_score = score
                best_cell = {
                    "az_min": float(x0),
                    "az_max": float(x1),
                    "el_min": float(y0),
                    "el_max": float(y1),
                    "corners": {
                        "bottom_left": points[(x0, y0)],
                        "bottom_right": points[(x1, y0)],
                        "top_left": points[(x0, y1)],
                        "top_right": points[(x1, y1)],
                    },
                }
    return best_cell


def estimate_four_point_divergence_peak(samples: Iterable[dict]) -> dict | None:
    """Estimate an in-cell peak from the best measured 4-point cell.

    With only four corners this is intentionally a confidence-scored estimate,
    not proof that a true maximum exists inside the cell. The estimator uses
    linear-domain weights from the measured dB values and exposes gradient and
    divergence-like diagnostics for later strategy decisions.
    """
    cell = find_best_four_point_cell(samples)
    if cell is None:
        return None

    corners = cell["corners"]
    ordered = [
        corners["bottom_left"],
        corners["bottom_right"],
        corners["top_left"],
        corners["top_right"],
    ]
    values = np.asarray([corner["value"] for corner in ordered], dtype=np.float64)
    max_value = float(np.max(values))
    weights = np.power(10.0, (values - max_value) / 10.0)
    weight_sum = float(np.sum(weights))
    if weight_sum <= 0.0 or not math.isfinite(weight_sum):
        weights = np.ones_like(values)
        weight_sum = float(weights.size)

    az_values = np.asarray([corner["az"] for corner in ordered], dtype=np.float64)
    el_values = np.asarray([corner["el"] for corner in ordered], dtype=np.float64)
    peak_az = float(np.sum(az_values * weights) / weight_sum)
    peak_el = float(np.sum(el_values * weights) / weight_sum)

    left_avg = float((values[0] + values[2]) * 0.5)
    right_avg = float((values[1] + values[3]) * 0.5)
    bottom_avg = float((values[0] + values[1]) * 0.5)
    top_avg = float((values[2] + values[3]) * 0.5)
    gradient_az = right_avg - left_avg
    gradient_el = top_avg - bottom_avg

    az_center = (float(cell["az_min"]) + float(cell["az_max"])) * 0.5
    el_center = (float(cell["el_min"]) + float(cell["el_max"])) * 0.5
    half_az = max(1e-12, (float(cell["az_max"]) - float(cell["az_min"])) * 0.5)
    half_el = max(1e-12, (float(cell["el_max"]) - float(cell["el_min"])) * 0.5)
    normalized_radius = max(abs((peak_az - az_center) / half_az), abs((peak_el - el_center) / half_el))
    interior_score = float(max(0.0, min(1.0, 1.0 - normalized_radius)))
    value_span = float(np.max(values) - np.min(values))
    dynamic_score = float(value_span / (value_span + 3.0)) if value_span > 0.0 else 0.0
    balance_score = float((1.0 - (np.max(weights) / weight_sum)) * (4.0 / 3.0))
    confidence = float(max(0.0, min(1.0, 0.25 + 0.75 * dynamic_score * max(interior_score, balance_score))))

    theoretical_az = float(np.mean([_finite_float(corner.get("theoretical_az"), az_center) for corner in ordered]))
    theoretical_el = float(np.mean([_finite_float(corner.get("theoretical_el"), el_center) for corner in ordered]))
    peak = make_peak_estimate(
        {
            "az": peak_az,
            "el": peak_el,
            "value": max_value,
            "timestamp": max(_finite_float(corner.get("timestamp"), 0.0) for corner in ordered),
        },
        method="four_point_divergence",
        confidence=confidence,
        theoretical_az_deg=theoretical_az,
        theoretical_el_deg=theoretical_el,
    )
    peak.update(
        {
            "cell": cell,
            "gradient_az_db": gradient_az,
            "gradient_el_db": gradient_el,
            "divergence_score": interior_score,
            "value_span_db": value_span,
        }
    )
    return peak
