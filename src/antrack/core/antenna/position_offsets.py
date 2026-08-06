"""Coordinate conversion helpers for global antenna position offsets."""

from __future__ import annotations


def load_position_offsets(settings) -> tuple[float, float]:
    if not isinstance(settings, dict):
        return 0.0, 0.0
    section = settings.get("ANTENNA", settings.get("antenna", {})) or {}
    if not isinstance(section, dict):
        return 0.0, 0.0

    def value(name: str) -> float:
        raw = section.get(name, section.get(name.lower(), 0.0))
        try:
            return float(raw or 0.0)
        except (TypeError, ValueError):
            return 0.0

    return value("AZ_POSITION_OFFSET"), value("EL_POSITION_OFFSET")


def corrected_position(azimuth, elevation, az_offset: float, el_offset: float):
    az = None if not isinstance(azimuth, (int, float)) else (float(azimuth) + float(az_offset)) % 360.0
    el = None if not isinstance(elevation, (int, float)) else float(elevation) + float(el_offset)
    return az, el


def hardware_position(azimuth, elevation, az_offset: float, el_offset: float):
    az = None if not isinstance(azimuth, (int, float)) else (float(azimuth) - float(az_offset)) % 360.0
    el = None if not isinstance(elevation, (int, float)) else float(elevation) - float(el_offset)
    return az, el
