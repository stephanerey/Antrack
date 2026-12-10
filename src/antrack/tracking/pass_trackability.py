"""Assess a predicted track against local antenna limits without a motor link."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, isfinite

from antrack.core.antenna.position_offsets import load_position_offsets
from antrack.tracking.motion_constraints import parse_forbidden_ranges, point_in_linear_ranges


@dataclass(frozen=True, slots=True)
class PreviewLimits:
    az_forbidden: tuple[tuple[float, float], ...] = ()
    el_forbidden: tuple[tuple[float, float], ...] = ()
    az_offset: float = 0.0
    el_offset: float = 0.0
    az_min_deg: float | None = None
    az_max_deg: float | None = None
    el_min_deg: float = 0.0
    el_max_deg: float = 90.0

    @classmethod
    def from_settings(cls, settings: dict) -> PreviewLimits:
        antenna = settings.get("ANTENNA", settings.get("antenna", {})) or {}
        az_offset, el_offset = load_position_offsets(settings)
        return cls(
            tuple(parse_forbidden_ranges(antenna.get("az_forbidden_ranges"), [(45., 90.), (270., 300.)])),
            tuple(parse_forbidden_ranges(antenna.get("el_forbidden_ranges"), [(-10., 0.), (95., 100.)])),
            az_offset, el_offset,
        )


@dataclass(frozen=True, slots=True)
class TrackabilityWindow:
    start_min: float
    end_min: float
    state: str
    reason: str


def _crossings(start: float, end: float, limits, *, circular: bool = False) -> list[float]:
    if start == end:
        return []
    low, high = sorted((start, end))
    cuts = []
    for limit in limits:
        boundary = low + (limit - low) % 360.0 if circular else limit
        if low < boundary < high:
            cuts.append((boundary - start) / (end - start))
    return cuts


def _in_az_sector(az: float, ranges) -> bool:
    # Compare in circular coordinates so north is inside a sector like 350–10°.
    for start, end in ranges:
        span = (end - start) % 360.0
        if span == 0.0 or 0.0 < (az - start) % 360.0 < span:
            return True
    return False


def assess_pass_track(track: dict, limits: PreviewLimits) -> tuple[TrackabilityWindow, ...]:
    """Split sampled geometry into feasible, blocked and uncertain time windows.

    Interpolate crossings in mechanical coordinates, including along the shortest
    circular AZ arc. Verified Axis limits fix the physical azimuth turn and
    elevation bounds. Local limits retain the one-turn geometric estimate.
    """
    minutes = track.get("minutes", ())
    azimuths = track.get("az", ())
    elevations = track.get("el", ())
    occulted = track.get("occulted")
    windows: list[TrackabilityWindow] = []

    def append(start, end, state, reason):
        if end - start < 1e-9:
            return
        if windows and (windows[-1].state, windows[-1].reason) == (state, reason):
            start = windows.pop().start_min
        windows.append(TrackabilityWindow(start, end, state, reason))

    az_edges = tuple(edge for sector in limits.az_forbidden for edge in sector)
    has_physical_azimuth = limits.az_min_deg is not None and limits.az_max_deg is not None
    if has_physical_azimuth:
        az_edges += (limits.az_min_deg, limits.az_max_deg)
    el_edges = (limits.el_min_deg, limits.el_max_deg, *(edge for sector in limits.el_forbidden for edge in sector))
    unwrapped_az = az_low = az_high = physical_turn = None
    travel_exceeded = False
    for index in range(1, min(len(minutes), len(azimuths), len(elevations))):
        start, end = minutes[index - 1], minutes[index]
        az0, az1 = azimuths[index - 1], azimuths[index]
        el0, el1 = elevations[index - 1], elevations[index]
        if not all(value is not None and isfinite(value) for value in (az0, az1, el0, el1)):
            append(start, end, "Unknown", "Position unavailable")
            unwrapped_az = az_low = az_high = physical_turn = None
            travel_exceeded = False
            continue

        delta_az = (az1 - az0 + 180.0) % 360.0 - 180.0
        if abs(delta_az) == 180.0:
            append(start, end, "Unknown", "Unresolved azimuth direction")
            unwrapped_az = az_low = az_high = physical_turn = None
            travel_exceeded = False
            continue
        az0 = az0 - limits.az_offset if unwrapped_az is None else unwrapped_az
        az1 = unwrapped_az = az0 + delta_az
        el0 -= limits.el_offset
        el1 -= limits.el_offset
        previous = occulted[index - 1] if occulted is not None and index < len(occulted) else None
        current = occulted[index] if occulted is not None and index < len(occulted) else None
        cuts = sorted({0., 1., *_crossings(az0, az1, az_edges, circular=True), *_crossings(el0, el1, el_edges)})
        for left, right in zip(cuts, cuts[1:]):
            midpoint = (left + right) / 2.0
            az = az0 + midpoint * delta_az
            el = el0 + midpoint * (el1 - el0)
            t0, t1 = start + left * (end - start), start + right * (end - start)
            reason = ""
            if previous is True and current is True:
                reason = "Occulted"
            elif not limits.el_min_deg <= el <= limits.el_max_deg:
                reason = "Elevation travel limit"
            elif _in_az_sector(az, limits.az_forbidden):
                reason = "Forbidden azimuth sector"
            elif point_in_linear_ranges(el, limits.el_forbidden):
                reason = "Forbidden elevation sector"
            if reason:
                append(t0, t1, "Blocked", reason)
                az_low = az_high = physical_turn = None
                travel_exceeded = False
                continue
            if occulted is not None and (previous is None or current is None):
                append(t0, t1, "Unknown", "Occultation not confirmed")
                az_low = az_high = physical_turn = None
                travel_exceeded = False
                continue
            if previous != current:
                append(t0, t1, "Unknown", "Occultation transition")
                az_low = az_high = physical_turn = None
                travel_exceeded = False
                continue

            if has_physical_azimuth:
                if physical_turn is None:
                    physical_turn = ceil((limits.az_min_deg - az) / 360.0)
                mechanical_az = az + 360.0 * physical_turn
                if limits.az_min_deg <= mechanical_az <= limits.az_max_deg:
                    append(t0, t1, "Feasible", "Within Axis limits")
                else:
                    append(t0, t1, "Blocked", "Azimuth travel limit")
                continue

            az_left, az_right = az0 + left * delta_az, az0 + right * delta_az
            if az_low is None:
                az_low = az_high = az_left
            limit = az_low + 360.0 if delta_az > 0 else az_high - 360.0
            reached = az_right > limit + 1e-9 if delta_az > 0.0 else az_right < limit - 1e-9
            if travel_exceeded:
                append(t0, t1, "Blocked", "One-turn azimuth travel")
            elif reached:
                fraction = (limit - az_left) / (az_right - az_left)
                crossing = t0 + fraction * (t1 - t0)
                append(t0, crossing, "Feasible", "Within local limits")
                append(crossing, t1, "Blocked", "One-turn azimuth travel")
                travel_exceeded = True
            else:
                append(t0, t1, "Feasible", "Within local limits")
            az_low = min(az_low, az_right)
            az_high = max(az_high, az_right)

    return tuple(windows)
