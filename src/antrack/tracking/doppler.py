"""One-way geometric Doppler from station-relative range rate."""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, datetime


LIGHT_SPEED_KM_S = 299_792.458


def projected_range_rate(position_km: Iterable[float], velocity_km_s: Iterable[float]) -> float | None:
    """Project the velocity onto the station-to-target sightline, positive away."""
    position = tuple(position_km)
    distance = math.hypot(*position)
    if not math.isfinite(distance) or distance <= 0.0:
        return None
    rate = float(sum((axis / distance) * velocity for axis, velocity in zip(position, velocity_km_s, strict=True)))
    return rate if math.isfinite(rate) and abs(rate) < LIGHT_SPEED_KM_S else None


def _factor(rate_km_s: float | None) -> float | None:
    if rate_km_s is None or not math.isfinite(rate_km_s) or abs(rate_km_s) >= LIGHT_SPEED_KM_S:
        return None
    return 1.0 - rate_km_s / LIGHT_SPEED_KM_S


def doppler_payload(
    when: datetime | None,
    rate_km_s: float | None = None,
    *,
    source: str | None = None,
    quality: str = "modeled",
    reason: str | None = None,
    is_spacecraft: bool = False,
    primary_name: str | None = None,
    planet_rate_km_s: float | None = None,
    spacecraft_rate_km_s: float | None = None,
    terms_source: str | None = None,
) -> dict:
    """Carry availability and provenance alongside the same factors used by the GUI and wire."""
    sample_utc = when.astimezone(UTC).isoformat().replace("+00:00", "Z") if when and when.utcoffset() is not None else None
    factor = _factor(rate_km_s) if sample_utc else None
    planet_factor = _factor(planet_rate_km_s)
    spacecraft_factor = _factor(spacecraft_rate_km_s)
    split_available = factor is not None and planet_factor is not None and spacecraft_factor is not None
    split_reason = "common_sightline_unavailable" if is_spacecraft else "not_applicable"
    return {
        "factor": factor,
        "radial_velocity_km_s": float(rate_km_s) if factor is not None else None,
        "source": source,
        "sample_utc": sample_utc,
        "quality": quality if factor is not None else "unavailable",
        "reason": (reason or "station_range_rate_unavailable") if factor is None else None,
        "planet": {
            "body": primary_name,
            "factor": planet_factor if split_available else None,
            "radial_velocity_km_s": float(planet_rate_km_s) if split_available else None,
            "reason": None if split_available else split_reason,
            **({"source": terms_source} if split_available and terms_source else {}),
        },
        "spacecraft": {
            "factor": spacecraft_factor if split_available else None,
            "radial_velocity_km_s": float(spacecraft_rate_km_s) if split_available else None,
            "reason": None if split_available else split_reason,
            **({"source": terms_source} if split_available and terms_source else {}),
        },
    }
