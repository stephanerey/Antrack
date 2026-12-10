"""Cross-scan helpers."""

from __future__ import annotations

from typing import Dict, List

import numpy as np


def _axis_points(center_deg: float, span_deg: float, step_deg: float) -> list[float]:
    span_deg = float(abs(span_deg))
    step_deg = float(max(1e-6, abs(step_deg)))
    half_span = span_deg / 2.0
    count = max(1, int(round(span_deg / step_deg)))
    values = np.linspace(center_deg - half_span, center_deg + half_span, count + 1)
    return [float(value) for value in values]


def generate_cross_points(
    center_az_deg: float,
    center_el_deg: float,
    span_deg: float,
    step_deg: float,
) -> Dict[str, List[dict]]:
    """Generate orthogonal 1D cuts around the requested center."""
    az_points = [
        {
            "axis": "az",
            "az": float(az_deg),
            "el": float(center_el_deg),
            "relative_az_deg": float(az_deg) - float(center_az_deg),
            "relative_el_deg": 0.0,
            "scan_offset_az_deg": float(az_deg) - float(center_az_deg),
            "scan_offset_el_deg": 0.0,
            "phase": "cross_az",
        }
        for az_deg in _axis_points(center_az_deg, span_deg, step_deg)
    ]
    el_points = generate_elevation_cut(
        center_az_deg,
        center_el_deg,
        0.0,
        _axis_points(0.0, span_deg, step_deg),
        phase="cross_el",
    )
    return {"azimuth": az_points, "elevation": el_points}


def generate_elevation_cut(
    center_az_deg: float,
    center_el_deg: float,
    az_offset_deg: float,
    el_offsets_deg: list[float],
    *,
    phase: str,
) -> list[dict]:
    """Build an elevation profile at one azimuth offset from the scan center."""
    return [
        {
            "axis": "el",
            "az": float(center_az_deg) + az_offset_deg,
            "el": float(center_el_deg) + el_offset_deg,
            "relative_az_deg": az_offset_deg,
            "relative_el_deg": el_offset_deg,
            "scan_offset_az_deg": az_offset_deg,
            "scan_offset_el_deg": el_offset_deg,
            "phase": phase,
        }
        for el_offset_deg in el_offsets_deg
    ]


def estimate_cross_offset(az_curve: List[dict], el_curve: List[dict], center_az_deg: float, center_el_deg: float) -> dict:
    """Estimate the best offset directly from measured azimuth and elevation cuts."""
    if not az_curve or not el_curve:
        return {"az_offset_deg": 0.0, "el_offset_deg": 0.0}

    best_az = max(az_curve, key=lambda point: float(point.get("value", float("-inf"))))
    best_el = max(el_curve, key=lambda point: float(point.get("value", float("-inf"))))
    return {
        "az_offset_deg": float(best_az["az"]) - float(center_az_deg),
        "el_offset_deg": float(best_el["el"]) - float(center_el_deg),
        "best_az_point": best_az,
        "best_el_point": best_el,
    }
