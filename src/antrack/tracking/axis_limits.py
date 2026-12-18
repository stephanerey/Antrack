"""Choose the mechanical envelope for a read-only repositioning prediction."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from math import ceil, floor, isfinite
from typing import Literal

from antrack.core.antenna.position_offsets import load_position_offsets
from antrack.core.axis.axis_driver_constants import ENDSTOP_REGISTER, decode_axis_azimuth_ccw_degrees
from antrack.tracking.pass_trackability import PreviewLimits
from antrack.tracking.reacquisition import (
    MotionEnvelope, MotionGuarantees, is_mechanical_path_clear, mechanical_arrival_azimuths,
)


REPOSITIONING_SECTION = "AXIS_REPOSITIONING"
ELEVATION_DISPLAY_MIN_DEG = -10.0
ELEVATION_DISPLAY_MAX_DEG = 100.0
_TURN_TOLERANCE_DEG = 1e-9


def repositioning_options(settings: dict) -> dict:
    section = settings.get(REPOSITIONING_SECTION, settings.get(REPOSITIONING_SECTION.lower(), {})) or {}
    return {key.lower(): value for key, value in section.items()}


@dataclass(frozen=True, slots=True)
class RepositioningSetup:
    envelope: MotionEnvelope | None
    guarantees: MotionGuarantees | None
    reason: str
    source: str
    fallback_reason: str = ""


@dataclass(frozen=True, slots=True)
class GuardedAxisRoute:
    az_raw_deg: float
    el_raw_deg: float
    az_direction: Literal["CW", "CCW"] | None
    el_direction: Literal["UP", "DOWN"] | None


def _finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


_ENDSTOP_BLOCKS = {
    0: "endstop monitoring is disabled",
    2: "endstop is active",
    3: "is in firmware forced return",
}


def _read_axis_bounds(limits: Mapping[str, object], axis: str) -> tuple[tuple[float, float] | None, str]:
    values = limits.get(axis)
    if not isinstance(values, Mapping):
        return None, f"{axis} travel readback is unavailable."
    status = values.get("endstop_raw")
    if type(status) is not int or status != 1:
        reason = _ENDSTOP_BLOCKS.get(status) if type(status) is int else None
        return None, f"{axis} {reason or 'endstop state is unrecognized'}."

    cw_word, ccw_word = values.get("cw_raw"), values.get("ccw_raw")
    if not all(type(word) is int and 0 <= word <= 0xFFFF for word in (cw_word, ccw_word)):
        return None, f"{axis} limit register words are unavailable."
    upper = cw_word / 100.0
    lower = (ccw_word if ccw_word < 0x8000 else ccw_word - 0x10000) / 100.0
    if values.get("cw_deg") != upper or values.get("ccw_deg") != lower:
        return None, f"{axis} limit angles do not match the raw register words."
    if axis == "AZ":
        lower = decode_axis_azimuth_ccw_degrees(cw_word, ccw_word)
    if lower >= upper:
        positive, negative = ("CW", "CCW") if axis == "AZ" else ("UP", "DOWN")
        return None, f"{axis} {positive} limit must be greater than the {negative} limit."
    return (lower, upper), ""


def axis_motion_envelope(
    settings: dict,
    snapshot: Mapping[str, object] | None,
    *,
    max_age_s: float | None = None,
) -> tuple[MotionEnvelope | None, str]:
    """Use one coherent AxisDriver 104/108/109 readback as a planning envelope."""
    if isinstance(snapshot, Mapping) and snapshot.get("connected") is False:
        return None, "AxisDriver is disconnected."
    limits = snapshot.get("limits", snapshot) if isinstance(snapshot, Mapping) else None
    if not isinstance(limits, Mapping):
        return None, "Axis travel limits have no verified readback."
    axis_status = snapshot.get("axes") or {}
    for axis in ("AZ", "EL"):
        state = axis_status.get(axis, {}).get("registers", {}).get(ENDSTOP_REGISTER, {}).get("value")
        if state == 0:
            return None, f"{axis} endstop monitoring is disabled."
    measured_at, age = limits.get("measured_at"), limits.get("age_s")
    if not _finite_number(measured_at) or not _finite_number(age) or age < 0:
        return None, "Axis travel limit readback time is unavailable."
    if max_age_s is not None and (not _finite_number(max_age_s) or max_age_s <= 0 or age > max_age_s):
        return None, "Axis travel limit readback is outside the allowed age."
    azimuth, problem = _read_axis_bounds(limits, "AZ")
    if azimuth is None:
        return None, problem
    elevation, problem = _read_axis_bounds(limits, "EL")
    if elevation is None:
        return None, problem
    if azimuth[1] - azimuth[0] > 360.0 + _TURN_TOLERANCE_DEG:
        return None, "Axis azimuth travel exceeds one unwrapped turn."
    # The AxisDriver sends MOTION_CW for UP and MOTION_CCW for DOWN.
    el_min, el_max = max(0.0, elevation[0]), min(90.0, elevation[1])
    if el_min >= el_max:
        return None, "Axis elevation has no usable travel between 0° and 90°."
    az_offset, el_offset = load_position_offsets(settings)
    envelope = MotionEnvelope(
        *azimuth, az_offset_deg=az_offset, el_offset_deg=el_offset,
        el_min_deg=el_min, el_max_deg=el_max, el_soft_limits_deg=elevation,
    )
    return envelope, ""


def elevation_display_sectors(lower: float, upper: float) -> tuple[tuple[float, float], ...]:
    """Clip the forbidden regions outside the soft limits to the elevation display."""
    display_min, display_max = ELEVATION_DISPLAY_MIN_DEG, ELEVATION_DISPLAY_MAX_DEG
    return tuple(
        (start, end)
        for start, end in ((display_min, min(lower, display_max)), (max(upper, display_min), display_max))
        if start < end
    )


def _axis_preview_limits(envelope: MotionEnvelope) -> PreviewLimits:
    azimuth = ()
    if envelope.az_max_deg - envelope.az_min_deg < 360.0 - _TURN_TOLERANCE_DEG:
        azimuth = ((envelope.az_max_deg % 360.0, envelope.az_min_deg % 360.0),)
    elevation = elevation_display_sectors(*(envelope.el_soft_limits_deg or (envelope.el_min_deg, envelope.el_max_deg)))
    return PreviewLimits(
        azimuth, elevation, envelope.az_offset_deg, envelope.el_offset_deg,
        az_min_deg=envelope.az_min_deg, az_max_deg=envelope.az_max_deg,
        el_min_deg=envelope.el_min_deg, el_max_deg=envelope.el_max_deg,
    )


def effective_axis_limits(
    settings: dict, snapshot: Mapping[str, object] | None, *, max_age_s: float | None = None,
) -> tuple[PreviewLimits, MotionEnvelope | None, Literal["axis", "local"]]:
    """Resolve effective zones, preferring coherent Axis limits unless locally overridden."""
    requested = str(repositioning_options(settings).get("limits_source", "auto")).strip().lower()
    if requested in {"auto", "axis"}:
        envelope, _reason = axis_motion_envelope(settings, snapshot, max_age_s=max_age_s)
        if envelope is not None:
            return _axis_preview_limits(envelope), envelope, "axis"
    return PreviewLimits.from_settings(settings), None, "local"


def guarded_axis_route(
    envelope: MotionEnvelope,
    *,
    actual_az_deg: float,
    actual_el_deg: float,
    target_az_deg: float,
    target_el_deg: float,
    route: Literal["unknown", "directed", "shortest"],
) -> GuardedAxisRoute | None:
    """Find a mechanical destination whose entire path obeys both sets of limits."""
    if not all(_finite_number(value) for value in (
        actual_az_deg, actual_el_deg, target_az_deg, target_el_deg,
        envelope.az_min_deg, envelope.az_max_deg, envelope.az_offset_deg, envelope.el_offset_deg,
        envelope.el_min_deg, envelope.el_max_deg,
    )):
        return None
    if not (
        0.0 < envelope.az_max_deg - envelope.az_min_deg <= 360.0 + _TURN_TOLERANCE_DEG
        and 0.0 <= envelope.el_min_deg < envelope.el_max_deg <= 90.0
    ):
        return None
    azimuth = target_az_deg % 360.0 - envelope.az_offset_deg % 360.0
    elevation = target_el_deg - envelope.el_offset_deg
    for candidate in mechanical_arrival_azimuths(azimuth, 0.0, actual_az_deg, envelope, route):
        if is_mechanical_path_clear(envelope, actual_az_deg, actual_el_deg, candidate, elevation):
            return GuardedAxisRoute(
                candidate,
                elevation,
                "CW" if candidate > actual_az_deg else "CCW" if candidate < actual_az_deg else None,
                "UP" if elevation > actual_el_deg else "DOWN" if elevation < actual_el_deg else None,
            )
    return None


def guarded_axis_errors(
    envelope: MotionEnvelope,
    *,
    actual_az_deg: float,
    actual_el_deg: float,
    target_az_deg: float,
    target_el_deg: float,
) -> tuple[float | None, float | None]:
    """Lift an AxisDriver reading and return legacy signed errors for a clear course."""
    unwrapped = resolve_mechanical_azimuth(actual_az_deg, envelope.az_min_deg, envelope.az_max_deg)
    if unwrapped is None:
        return None, None
    planned = guarded_axis_route(
        envelope, actual_az_deg=unwrapped, actual_el_deg=actual_el_deg,
        target_az_deg=target_az_deg, target_el_deg=target_el_deg, route="directed",
    )
    if planned is None:
        return None, None
    return unwrapped - planned.az_raw_deg, actual_el_deg - planned.el_raw_deg


def load_repositioning_setup(
    settings: dict,
    backend_mode: str,
    *,
    max_position_age_s: float,
    axis_limits: MotionEnvelope | None = None,
    axis_reason: str = "",
) -> RepositioningSetup:
    """Resolve preview motion limits, with the configured local setup as fallback."""
    options = repositioning_options(settings)
    requested = str(options.get("limits_source", "auto")).strip().lower()
    source = "local"
    fallback_reason = ""

    def number(key: str) -> float:
        return float(options.get(key, "nan"))

    try:
        if requested not in {"auto", "axis", "local"}:
            return RepositioningSetup(None, None, "Unknown azimuth travel limit source.", requested)

        if requested != "local" and axis_limits is not None:
            source = "axis"
            az_offset, el_offset = load_position_offsets(settings)
            envelope = replace(axis_limits, az_offset_deg=az_offset, el_offset_deg=el_offset)
        else:
            local = PreviewLimits.from_settings(settings)
            if requested != "local":
                fallback_reason = axis_reason or "Axis travel limits have no verified readback."
            low, high = number("az_travel_min_deg"), number("az_travel_max_deg")
            if not all(isfinite(value) for value in (low, high)):
                return RepositioningSetup(
                    None, None, "Set the measured azimuth travel bounds in Settings.", source, fallback_reason,
                )
            if not 0.0 < high - low <= 360.0:
                return RepositioningSetup(
                    None, None, "Azimuth travel must be positive and at most 360°.", source, fallback_reason,
                )
            envelope = MotionEnvelope(low, high, local.az_forbidden, local.el_forbidden, local.az_offset, local.el_offset)

        if backend_mode != "axis_driver":
            return RepositioningSetup(
                envelope, None, "This backend has no verified repositioning route guarantee.", source, fallback_reason,
            )
        az_rate, el_rate = number("az_min_rate_deg_s"), number("el_min_rate_deg_s")
        settle = number("settle_s")
        if not (all(isfinite(value) for value in (az_rate, el_rate, settle, max_position_age_s))
                and min(az_rate, el_rate, max_position_age_s) > 0 and settle >= 0):
            return RepositioningSetup(
                envelope, None, "Set verified AZ/EL speeds and settling time in Settings.", source, fallback_reason,
            )
        guarantees = MotionGuarantees("directed", az_rate, el_rate, settle, max_position_age_s)
        return RepositioningSetup(envelope, guarantees, "", source, fallback_reason)
    except (TypeError, ValueError, OverflowError):
        return RepositioningSetup(None, None, "Invalid repositioning settings.", source, fallback_reason)


def resolve_mechanical_azimuth(
    az_deg: float | None, az_min_deg: float | None, az_max_deg: float | None,
) -> float | None:
    """Lift a wrapped reading only when precisely one turn fits the physical travel."""
    if not all(_finite_number(value) for value in (az_deg, az_min_deg, az_max_deg)):
        return None
    if not 0.0 < az_max_deg - az_min_deg <= 360.0 + _TURN_TOLERANCE_DEG:
        return None
    angle = az_deg % 360.0
    first = ceil((az_min_deg - angle) / 360.0)
    last = floor((az_max_deg - angle) / 360.0)
    return angle + 360.0 * first if first == last else None
