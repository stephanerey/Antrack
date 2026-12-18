"""Read-only waiting and reacquisition plans for a known mechanical antenna pose."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import ceil, floor, isfinite, remainder
from typing import Literal


_TURN = 360.0
_ANGLE_TOLERANCE = 1e-9
_SECONDS_PER_MINUTE = 60.0
_Ranges = tuple[tuple[float, float], ...]
_Route = Literal["unknown", "directed", "shortest"]
_Status = Literal["hold", "wait", "reposition"]
_SimulationPhase = Literal["positioning", "settling", "waiting", "tracking"]


@dataclass(frozen=True, slots=True)
class MotionEnvelope:
    """Safe motion bounds and sky-to-mechanical offsets, with optional raw EL soft limits."""

    az_min_deg: float | None = None
    az_max_deg: float | None = None
    az_forbidden: _Ranges = ()
    el_forbidden: _Ranges = ()
    az_offset_deg: float = 0.0
    el_offset_deg: float = 0.0
    el_min_deg: float = 0.0
    el_max_deg: float = 90.0
    el_soft_limits_deg: tuple[float, float] | None = None


@dataclass(frozen=True, slots=True)
class MotionPose:
    """Measured mechanical angles, including the actual AZ turn, on the track time axis."""

    az_raw_deg: float | None
    el_raw_deg: float | None
    measured_at_min: float | None
    stationary: bool | None = None


@dataclass(frozen=True, slots=True)
class MotionGuarantees:
    """Certified route semantics, minimum achievable axis rates and maximum settle time.

    A directed backend can honor the requested mechanical course and stop at
    the requested point. A shortest backend can guarantee the shortest circular
    AZ route and stop at its endpoint. A jog direction alone cannot prove either.
    """

    route: _Route = "unknown"
    az_min_rate_deg_s: float | None = None
    el_min_rate_deg_s: float | None = None
    settle_s: float | None = None
    max_position_age_s: float | None = None
    max_sample_gap_s: float | None = None


@dataclass(frozen=True, slots=True)
class ReacquisitionWaypoint:
    at_min: float
    az_raw_deg: float
    el_raw_deg: float
    az_direction: Literal["CW", "CCW"] | None
    el_direction: Literal["UP", "DOWN"] | None


@dataclass(frozen=True, slots=True)
class ReacquisitionPlan:
    status: _Status
    reason: str
    waypoints: tuple[ReacquisitionWaypoint, ...] = ()
    acquisition_min: float | None = None
    feasible_until_min: float | None = None
    move_time_upper_s: float | None = None
    latest_start_min: float | None = None
    follow_path: tuple[ReacquisitionWaypoint, ...] = ()


@dataclass(frozen=True, slots=True)
class ReacquisitionFrame:
    at_min: float
    az_raw_deg: float
    el_raw_deg: float
    phase: _SimulationPhase


def reacquisition_simulation(
    plan: ReacquisitionPlan, start_az_deg: float, start_el_deg: float, guarantees: MotionGuarantees,
    *, start_min: float,
) -> tuple[ReacquisitionFrame, ...]:
    """Make display positions from a feasible plan and its original mechanical pose.

    Each stage has its own checkpoints so a long wait does not hide a short move
    on the scrubber. The positioning schedule uses AZ then EL at the planned
    minimum speeds. The predicted tracking points keep their mechanical AZ turn.
    """
    if (plan.status == "hold" or not plan.waypoints or not plan.follow_path
            or plan.latest_start_min is None or plan.acquisition_min is None
            or not isfinite(start_min) or start_min > plan.latest_start_min):
        return ()
    wait_point = plan.waypoints[-1]
    start = (start_az_deg, start_el_deg)
    wait = (wait_point.az_raw_deg, wait_point.el_raw_deg)
    frames: list[ReacquisitionFrame] = []

    def stage(
        phase: _SimulationPhase, begin_min: float, end_min: float,
        start_pose: tuple[float, float], end_pose: tuple[float, float],
    ) -> None:
        duration_min = end_min - begin_min
        if duration_min <= 1e-9:
            return
        delta_az = end_pose[0] - start_pose[0]
        delta_el = end_pose[1] - start_pose[1]
        for step in range(16):
            fraction = step / 16
            frames.append(ReacquisitionFrame(
                begin_min + duration_min * fraction,
                start_pose[0] + delta_az * fraction,
                start_pose[1] + delta_el * fraction,
                phase,
            ))

    settled_min = start_min
    if plan.status == "reposition":
        if (not guarantees.az_min_rate_deg_s or not guarantees.el_min_rate_deg_s
                or guarantees.settle_s is None):
            return ()
        az_minutes = abs(wait[0] - start[0]) / (guarantees.az_min_rate_deg_s * _SECONDS_PER_MINUTE)
        el_minutes = abs(wait[1] - start[1]) / (guarantees.el_min_rate_deg_s * _SECONDS_PER_MINUTE)
        az_end = min(plan.acquisition_min, start_min + az_minutes)
        move_end = min(plan.acquisition_min, az_end + el_minutes)
        settled_min = min(plan.acquisition_min, move_end + guarantees.settle_s / _SECONDS_PER_MINUTE)
        az_arrival = (wait[0], start[1])
        stage("positioning", start_min, az_end, start, az_arrival)
        stage("positioning", az_end, move_end, az_arrival, wait)
        stage("settling", move_end, settled_min, wait, wait)
    stage("waiting", settled_min, plan.acquisition_min, wait, wait)
    follow = plan.follow_path
    # Retain actual planned points rather than drawing a shortcut through a
    # long follow trajectory. Preserve the handoff and final feasible sample.
    stride = max(1, ceil(len(follow) / 256))
    displayed = follow[::stride]
    if displayed[-1] != follow[-1]:
        displayed = (*displayed, follow[-1])
    frames.extend(ReacquisitionFrame(point.at_min, point.az_raw_deg, point.el_raw_deg, "tracking")
                  for point in displayed)
    return tuple(frames)


@dataclass(frozen=True, slots=True)
class _Sample:
    at_min: float
    az_deg: float | None
    el_deg: float | None
    visible: bool


def _finite(value: float | None) -> bool:
    try:
        return value is not None and isfinite(value)
    except (TypeError, ValueError, OverflowError):
        return False


def _periodic_path_clear(first: float, last: float, forbidden: _Ranges) -> bool:
    low, high = sorted((first, last))
    for start, end in forbidden:
        span = (end % _TURN - start % _TURN) % _TURN
        from_start = (low % _TURN - start % _TURN) % _TURN
        if (
            span <= _ANGLE_TOLERANCE
            or from_start <= span + _ANGLE_TOLERANCE
            or _TURN - from_start <= high - low + _ANGLE_TOLERANCE
        ):
            return False
    return True


def _linear_path_clear(first: float, last: float, forbidden: _Ranges) -> bool:
    low, high = sorted((first, last))
    return not any(
        max(low, min(a, b)) <= min(high, max(a, b)) + _ANGLE_TOLERANCE
        for a, b in forbidden
    )


def is_mechanical_path_clear(envelope: MotionEnvelope, az0: float, el0: float, az1: float, el1: float) -> bool:
    """Check the full swept mechanical intervals between two unwrapped poses."""
    return (
        envelope.az_min_deg <= min(az0, az1) <= max(az0, az1) <= envelope.az_max_deg
        and envelope.el_min_deg <= min(el0, el1) <= max(el0, el1) <= envelope.el_max_deg
        and _periodic_path_clear(az0, az1, envelope.az_forbidden)
        and _linear_path_clear(el0, el1, envelope.el_forbidden)
    )


def _shortest_delta(start: float, end: float) -> float | None:
    delta = remainder(end % _TURN - start % _TURN, _TURN)
    return None if abs(abs(delta) - 180.0) <= _ANGLE_TOLERANCE else delta


def _move_seconds(guarantees: MotionGuarantees, az_delta: float, el_delta: float) -> float:
    # A sequential sum stays conservative when the controller can move both axes at once.
    return abs(az_delta) / guarantees.az_min_rate_deg_s + abs(el_delta) / guarantees.el_min_rate_deg_s


def _waypoint(at_min: float, az0: float, el0: float, az1: float, el1: float) -> ReacquisitionWaypoint:
    az_direction = "CW" if az1 > az0 else "CCW" if az1 < az0 else None
    el_direction = "UP" if el1 > el0 else "DOWN" if el1 < el0 else None
    return ReacquisitionWaypoint(at_min, az1, el1, az_direction, el_direction)


def _input_problem(
    envelope: MotionEnvelope, pose: MotionPose, guarantees: MotionGuarantees, now_min: float,
) -> str | None:
    if (
        not _finite(envelope.az_min_deg) or not _finite(envelope.az_max_deg)
        or envelope.az_min_deg >= envelope.az_max_deg
        or not _finite(envelope.az_max_deg - envelope.az_min_deg)
    ):
        return "Calibrated unwrapped azimuth travel is unavailable."
    if not (
        _finite(envelope.el_min_deg) and _finite(envelope.el_max_deg)
        and 0.0 <= envelope.el_min_deg < envelope.el_max_deg <= 90.0
    ):
        return "The calibrated elevation travel is unavailable."
    if not all(_finite(value) for value in (envelope.az_offset_deg, envelope.el_offset_deg)):
        return "Antenna position offsets are unavailable."
    if any(
        len(sector) != 2 or not all(_finite(edge) for edge in sector)
        for sector in (*envelope.az_forbidden, *envelope.el_forbidden)
    ):
        return "A forbidden sector is unavailable."
    if not all(_finite(value) for value in (pose.az_raw_deg, pose.el_raw_deg, pose.measured_at_min, now_min)):
        return "The actual unwrapped antenna pose is unavailable."
    if pose.stationary is not True:
        return "A stationary antenna pose has not been confirmed."
    if not is_mechanical_path_clear(envelope, pose.az_raw_deg, pose.el_raw_deg, pose.az_raw_deg, pose.el_raw_deg):
        return "The actual pose is outside the verified safe travel."
    if not _finite(guarantees.max_position_age_s) or guarantees.max_position_age_s <= 0:
        return "The allowed age of the antenna pose is unavailable."
    age_s = (now_min - pose.measured_at_min) * _SECONDS_PER_MINUTE
    if not 0.0 <= age_s <= guarantees.max_position_age_s:
        return "The antenna measurement is outside the allowed time bounds."
    if guarantees.route not in {"directed", "shortest"}:
        return "The backend cannot guarantee the planned mechanical route."
    rates = (guarantees.az_min_rate_deg_s, guarantees.el_min_rate_deg_s)
    if any(not _finite(rate) or rate <= 0 for rate in rates):
        return "A bounded travel time is required for both axes."
    if not _finite(guarantees.settle_s) or guarantees.settle_s < 0:
        return "A bounded settling time is required."
    gap = guarantees.max_sample_gap_s
    if gap is not None and (not _finite(gap) or gap <= 0):
        return "The forecast sample time bound is invalid."
    return None


def _target_samples(
    track: Mapping[str, Sequence], envelope: MotionEnvelope, require_occultation: bool,
) -> tuple[_Sample, ...]:
    times = track.get("minutes")
    azimuths, elevations = track.get("az"), track.get("el")
    if times is None or azimuths is None or elevations is None:
        return ()
    occulted = track.get("occulted")
    clearance = track.get("clearance_el")
    horizon = track.get("horizon_el", track.get("site_horizon_el"))
    size = len(times)
    if any(values is not None and len(values) != size for values in (azimuths, elevations, occulted, clearance, horizon)):
        return ()
    if any(not _finite(minute) for minute in times) or any(left >= right for left, right in zip(times, times[1:])):
        return ()

    samples = []
    for i, (minute, azimuth, elevation) in enumerate(zip(times, azimuths, elevations)):
        if not _finite(azimuth) or not _finite(elevation):
            samples.append(_Sample(minute, None, None, False))
            continue
        height = None
        if clearance is not None:
            height = clearance[i]
        elif horizon is None or _finite(horizon[i]):
            height = elevation - (0.0 if horizon is None else max(0.0, horizon[i]))
        unocculted = not require_occultation if occulted is None else occulted[i] is False
        visible = _finite(height) and height >= 0.0 and unocculted
        samples.append(_Sample(
            minute, azimuth % _TURN - envelope.az_offset_deg % _TURN, elevation - envelope.el_offset_deg, visible,
        ))
    return tuple(samples)


def _follow_delta(start: _Sample, end: _Sample, guarantees: MotionGuarantees) -> float | None:
    if not start.visible or not end.visible:
        return None
    duration_s = (end.at_min - start.at_min) * _SECONDS_PER_MINUTE
    if guarantees.max_sample_gap_s is not None and duration_s > guarantees.max_sample_gap_s:
        return None
    delta = _shortest_delta(start.az_deg, end.az_deg)
    if delta is None or _move_seconds(guarantees, delta, end.el_deg - start.el_deg) > duration_s:
        return None
    return delta


def mechanical_arrival_azimuths(
    target: float, follow_delta: float, actual: float, envelope: MotionEnvelope, route: _Route,
) -> tuple[float, ...]:
    """Resolve candidate mechanical turns allowed by the backend route semantics."""
    target %= _TURN
    if route == "shortest":
        delta = _shortest_delta(actual, target)
        return () if delta is None else (actual + delta,)
    if route != "directed":
        return ()

    # A lift is viable only if the first tracking segment fits its physical turn.
    lower = max(envelope.az_min_deg, envelope.az_min_deg - follow_delta)
    upper = min(envelope.az_max_deg, envelope.az_max_deg - follow_delta)
    first_turn, last_turn = ceil((lower - target) / _TURN), floor((upper - target) / _TURN)
    if first_turn > last_turn:
        return ()
    actual_turn = (actual - target) / _TURN
    # Try the nearest lift in each direction. Any farther lift either crosses the
    # same forbidden sector or needs at least as much time to reach.
    candidate_turns = {
        min(last_turn, max(first_turn, floor(actual_turn))),
        min(last_turn, max(first_turn, ceil(actual_turn))),
    }
    return tuple(sorted((target + k * _TURN for k in candidate_turns), key=lambda az: (abs(az - actual), az)))


def _follow_path(
    samples: tuple[_Sample, ...], start: int, azimuth: float, envelope: MotionEnvelope, guarantees: MotionGuarantees,
) -> tuple[ReacquisitionWaypoint, ...]:
    first = samples[start]
    path = [_waypoint(first.at_min, azimuth, first.el_deg, azimuth, first.el_deg)]
    for previous, current in zip(samples[start:], samples[start + 1:]):
        delta = _follow_delta(previous, current, guarantees)
        if delta is None or not is_mechanical_path_clear(
            envelope, azimuth, previous.el_deg, azimuth + delta, current.el_deg,
        ):
            break
        path.append(_waypoint(current.at_min, azimuth, previous.el_deg, azimuth + delta, current.el_deg))
        azimuth += delta
    return tuple(path)


def plan_reacquisition(
    track: Mapping[str, Sequence],
    envelope: MotionEnvelope,
    pose: MotionPose,
    guarantees: MotionGuarantees,
    *,
    now_min: float,
    require_occultation: bool = False,
) -> ReacquisitionPlan:
    """Find the first reachable forecast sample with a verified following segment.

    The plan is a forecast. Motion would require rechecking the actual pose,
    controller state and forecast immediately before any move and acquisition.
    """
    problem = _input_problem(envelope, pose, guarantees, now_min)
    if problem is not None:
        return ReacquisitionPlan("hold", problem)
    if require_occultation and track.get("occulted") is None:
        return ReacquisitionPlan("hold", "Spacecraft occultation coverage is unavailable.")
    samples = _target_samples(track, envelope, require_occultation)

    has_forecast_segment = False
    route_reachable = False
    for index, (entry, following) in enumerate(zip(samples, samples[1:])):
        if entry.at_min < now_min:
            continue
        delta = _follow_delta(entry, following, guarantees)
        if delta is None:
            continue
        has_forecast_segment = True
        plans: list[ReacquisitionPlan] = []
        for aim in mechanical_arrival_azimuths(entry.az_deg, delta, pose.az_raw_deg, envelope, guarantees.route):
            if not is_mechanical_path_clear(envelope, pose.az_raw_deg, pose.el_raw_deg, aim, entry.el_deg):
                continue
            if not is_mechanical_path_clear(envelope, aim, entry.el_deg, aim + delta, following.el_deg):
                continue
            route_reachable = True
            move_s = _move_seconds(guarantees, aim - pose.az_raw_deg, entry.el_deg - pose.el_raw_deg)
            if move_s:
                move_s += guarantees.settle_s
            latest_start = entry.at_min - move_s / _SECONDS_PER_MINUTE
            if latest_start < now_min:
                continue
            path = _follow_path(samples, index, aim, envelope, guarantees)
            plans.append(ReacquisitionPlan(
                "reposition" if move_s else "wait",
                "Reach the waiting point before acquisition." if move_s else "Hold the current pose until acquisition.",
                (_waypoint(entry.at_min, pose.az_raw_deg, pose.el_raw_deg, aim, entry.el_deg),),
                entry.at_min, path[-1].at_min, move_s, latest_start, path,
            ))
        if plans:
            return max(plans, key=lambda plan: (plan.feasible_until_min, -plan.move_time_upper_s))
    if route_reachable:
        reason = "The available time is shorter than the bounded move and settling time."
    elif has_forecast_segment:
        reason = "No route from the actual pose stays within the verified travel and sectors."
    else:
        reason = "No future sampled segment has confirmed visibility and followable motion."
    return ReacquisitionPlan("hold", reason)
