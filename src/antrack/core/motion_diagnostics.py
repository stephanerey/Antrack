"""Project journal events onto the same clock and analyse verified position responses."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from math import isfinite, nan
from statistics import mean
from types import MappingProxyType

from antrack.core.telemetry import TelemetryEvent


_AXES = ("az", "el")
_DEADBAND_DEG = 0.05
_DWELL_S = 0.5
_MOTION_NAMES = {"move_cw": "az", "move_ccw": "az", "move_up": "el", "move_down": "el"}
type Series = tuple[tuple[float, float], ...]


@dataclass(frozen=True, slots=True)
class AxisMotion:
    position_deg: Series = ()
    setpoint_deg: Series = ()
    rate_deg_s: Series = ()
    requested_rate_deg_s: Series = ()
    speed_setting: Series = ()
    error_deg: Series = ()
    target_error_deg: Series = ()


@dataclass(frozen=True, slots=True)
class MotionCommand:
    time_s: float
    name: str
    source: str
    axis: str | None
    latency_s: float | None
    valid: bool
    speed_setting: float | None
    has_dispatch_time: bool
    az_set_deg: float | None
    el_set_deg: float | None


@dataclass(frozen=True, slots=True)
class MotionManeuver:
    axis: str
    command_time_s: float
    start_deg: float | None
    target_deg: float
    delay_s: float | None = None
    overshoot_deg: float | None = None
    settling_s: float | None = None
    oscillations: int | None = None
    settled_error_deg: float | None = None
    note: str = ""


@dataclass(frozen=True, slots=True)
class MotionRepeatability:
    axis: str
    target_deg: float
    direction: str
    trials: int
    spread_deg: float


@dataclass(frozen=True, slots=True)
class MotionDiagnostics:
    axes: Mapping[str, AxisMotion]
    commands: tuple[MotionCommand, ...]
    maneuvers: tuple[MotionManeuver, ...]
    repeatability: tuple[MotionRepeatability, ...]
    notes: tuple[str, ...]
    duration_s: float
    start_s: float
    end_s: float


@dataclass(frozen=True, slots=True)
class _Position:
    t: float
    deg: float
    verified: bool
    segment: int


@dataclass(slots=True)
class _AxisEvents:
    position: list[tuple[float, float]] = field(default_factory=list)
    samples: list[_Position] = field(default_factory=list)
    setpoint: list[tuple[float, float]] = field(default_factory=list)
    rate: list[tuple[float, float]] = field(default_factory=list)
    requested_rate: list[tuple[float, float]] = field(default_factory=list)
    speed_setting: list[tuple[float, float]] = field(default_factory=list)
    error: list[tuple[float, float]] = field(default_factory=list)
    target_error: list[tuple[float, float]] = field(default_factory=list)
    fixed_steps: list[tuple[float, float]] = field(default_factory=list)
    response_boundaries: list[float] = field(default_factory=list)
    position_segment: int = 0
    gap: bool = True


def _number(value) -> float | None:
    return float(value) if type(value) in {int, float} and isfinite(value) else None


def _delta(axis: str, measured: float, reference: float) -> float:
    difference = measured - reference
    return (difference + 180.0) % 360.0 - 180.0 if axis == "az" else difference


def _event_time(event: TelemetryEvent) -> float:
    measured = _number(event.measured_monotonic)
    return measured if measured is not None and measured <= event.received_monotonic else event.received_monotonic


def _position_gap_budget(event: TelemetryEvent) -> float:
    poll = _number(event.payload.get("position_poll_interval_s"))
    return max(0.15, min(2.0, 3.0 * (poll if poll is not None and poll > 0 else 0.5)))


def _mark_position_gap(axis: _AxisEvents, t: float) -> None:
    if not axis.gap:
        axis.position_segment += 1
        axis.position.append((t, nan))
        axis.rate.append((t, nan))
        for series in (axis.error, axis.target_error, axis.requested_rate, axis.speed_setting):
            if series and isfinite(series[-1][1]):
                series.append((t, nan))
    axis.gap = True


def _record_antenna(
    event: TelemetryEvent,
    origin: float,
    axes: Mapping[str, _AxisEvents],
    previous_capture: tuple[str, float, int | None] | None,
) -> tuple[str, float, int | None] | None:
    if not event.valid:
        for axis in axes.values():
            _mark_position_gap(axis, event.received_monotonic - origin)
        return None

    captured = _number(event.payload.get("position_sample_monotonic"))
    verified = captured is not None and captured == _event_time(event) and captured == event.measured_monotonic
    when = (captured if verified else event.received_monotonic) - origin
    sample_id = event.payload.get("position_sample_sequence")
    sample_id = sample_id if type(sample_id) is int and sample_id > 0 else None
    max_gap = _position_gap_budget(event)
    duplicate = verified and previous_capture is not None and previous_capture[:2] == (event.source, when)
    if verified and previous_capture is not None and previous_capture[0] == event.source and when < previous_capture[1]:
        return previous_capture
    missed_sample = False
    if previous_capture is not None and not duplicate:
        source, prev_time, prev_id = previous_capture
        missed_sample = source != event.source or not 0.0 < when - prev_time <= max_gap
        if sample_id is not None and prev_id is not None and sample_id != prev_id + 1:
            missed_sample = True

    for name, axis in axes.items():
        speed_setting = _number(event.payload.get(f"{name}_setrate"))
        requested_rate = _number(event.payload.get(f"{name}_requested_rate_deg_s"))
        if speed_setting is not None and speed_setting != 0.0:
            axis.speed_setting.append((event.received_monotonic - origin, speed_setting))
        if requested_rate is not None:
            axis.requested_rate.append((event.received_monotonic - origin, requested_rate))
        deg = _number(event.payload.get(name))
        if deg is None:
            _mark_position_gap(axis, when)
        elif not duplicate:
            prior = axis.samples[-1] if axis.samples else None
            half_turn = name == "az" and prior is not None and abs(_delta(name, deg, prior.deg)) == 180.0
            if prior is not None and (missed_sample or verified != prior.verified or half_turn):
                _mark_position_gap(axis, (prior.t + when) / 2)
            if prior is not None and not axis.gap and verified:
                axis.rate.append(((prior.t + when) / 2, _delta(name, deg, prior.deg) / (when - prior.t)))
            axis.position.append((when, deg))
            axis.samples.append(_Position(when, deg, verified, axis.position_segment))
            axis.gap = False
    return event.source, when, sample_id


def _parse_command(event: TelemetryEvent, origin: float) -> MotionCommand | None:
    name = event.payload.get("command")
    if not isinstance(name, str) or not name:
        return None
    axis = event.payload.get("axis")
    axis = axis.lower() if isinstance(axis, str) else None
    if axis not in _AXES:
        axis = _MOTION_NAMES.get(name) or next((part for part in _AXES if name.endswith(f"_{part}") or f"_{part}_" in name), None)
    started = _number(event.payload.get("started_monotonic_s"))
    has_dispatch_time = started is not None and started <= _event_time(event)
    latency = _number(event.payload.get("latency_s"))
    return MotionCommand(
        (started if has_dispatch_time else event.received_monotonic) - origin,
        name, event.source, axis,
        latency if has_dispatch_time and latency is not None and latency >= 0.0 else None,
        event.valid and event.payload.get("result") is not False and not event.payload.get("error_type"),
        _number(event.payload.get("requested_speed")), has_dispatch_time,
        _number(event.payload.get("az_set_deg")), _number(event.payload.get("el_set_deg")),
    )


def _record_tracking(
    event: TelemetryEvent,
    origin: float,
    axes: Mapping[str, _AxisEvents],
    antenna: TelemetryEvent | None,
) -> None:
    t = _event_time(event) - origin
    state = event.payload.get("state")
    active = event.valid and state in {"tracking", "positioning"}
    paired = active and antenna is not None and antenna.valid and antenna.sequence == event.payload.get("antenna_sequence")
    pointing = event.payload.get("scan_pointing")
    for name, axis in axes.items():
        if state == "tracking":
            axis.response_boundaries.append(t)
        desired = _number(event.payload.get(f"{name}_set_deg")) if active else None
        if desired is None:
            if axis.setpoint and isfinite(axis.setpoint[-1][1]):
                axis.setpoint.append((t, nan))
        else:
            axis.setpoint.append((t, desired))
            if state == "positioning" and event.payload.get("static_setpoint") is True:
                axis.fixed_steps.append((t, desired))
        sample = axis.samples[-1] if paired and axis.samples and not axis.gap else None
        if sample is not None:
            capture = _number(antenna.payload.get("position_sample_monotonic")) if sample.verified else antenna.received_monotonic
            if capture is None or capture - origin != sample.t or not 0.0 <= t - sample.t <= _position_gap_budget(antenna):
                sample = None
        if sample is None or desired is None:
            if axis.error and isfinite(axis.error[-1][1]):
                axis.error.append((t, nan))
            if axis.target_error and isfinite(axis.target_error[-1][1]):
                axis.target_error.append((t, nan))
            continue
        if not axis.error or axis.error[-1][0] != sample.t:
            axis.error.append((sample.t, _delta(name, sample.deg, desired)))
        requested = pointing.get(name) if isinstance(pointing, Mapping) else None
        target_error = _number(requested.get("error_deg")) if isinstance(requested, Mapping) else None
        if target_error is not None and (not axis.target_error or axis.target_error[-1][0] != sample.t):
            axis.target_error.append((sample.t, target_error))
        elif target_error is None and axis.target_error and isfinite(axis.target_error[-1][1]):
            axis.target_error.append((sample.t, nan))


def _series(points: list[tuple[float, float]], start: float, end: float, *, circle: bool = False) -> Series:
    selected = sorted((point for point in points if start <= point[0] <= end), key=lambda point: point[0])
    if not circle:
        return tuple(selected)
    shown = []
    for t, value in selected:
        if isfinite(value):
            value %= 360.0
        if shown and isfinite(value) and abs(value - shown[-1][1]) > 180.0:
            shown.append(((shown[-1][0] + t) / 2, nan))
        shown.append((t, value))
    return tuple(shown)


def _command_for_step(
    axis: str,
    observed_at: float,
    target: float,
    commands: list[MotionCommand],
    command_times: list[float],
) -> MotionCommand | None:
    near = commands[bisect_left(command_times, observed_at - 0.75):bisect_right(command_times, observed_at + 0.75)]
    matched = []
    candidates = []
    for command in near:
        if (
            not command.valid or not command.has_dispatch_time or command.axis not in {None, axis}
            or command.source not in {"manual", "positioner"}
        ):
            continue
        desired = command.az_set_deg if axis == "az" else command.el_set_deg
        if desired is not None:
            if abs(_delta(axis, target, desired)) <= _DEADBAND_DEG:
                matched.append(command)
        elif command.axis == axis and command.name in _MOTION_NAMES:
            candidates.append(command)
    if matched:
        return min(matched, key=lambda command: abs(command.time_s - observed_at))
    return candidates[0] if len(candidates) == 1 else None


def _measure_maneuver(
    axis: str, step: tuple[float, float], end_s: float, dispatch: MotionCommand | None,
    samples: list[_Position], sample_times: list[float],
) -> MotionManeuver | None:
    observed_at, target = step
    started = dispatch.time_s if dispatch is not None else observed_at
    before = bisect_right(sample_times, started) - 1
    if before < 0 or not samples[before].verified or started - samples[before].t > 0.75:
        return MotionManeuver(axis, started, None, target, note="No verified position before the move.")
    initial = samples[before]
    displacement = _delta(axis, target, initial.deg)
    if abs(displacement) <= _DEADBAND_DEG:
        return None
    if axis == "az" and abs(displacement) == 180.0:
        return MotionManeuver(axis, started, initial.deg, target, note="Azimuth direction is ambiguous for a half-turn.")
    direction = 1.0 if displacement > 0.0 else -1.0
    quiet_before = (
        before > 0 and samples[before - 1].segment == initial.segment
        and abs(_delta(axis, initial.deg, samples[before - 1].deg)) <= _DEADBAND_DEG
    )
    contiguous = []
    for sample in samples[before + 1:bisect_left(sample_times, end_s)]:
        if not sample.verified or sample.segment != initial.segment:
            break
        contiguous.append(sample)
    if not contiguous:
        return MotionManeuver(axis, started, initial.deg, target, note="No contiguous position samples after the move.")

    positions = []
    travelled = 0.0
    previous = initial.deg
    for sample in contiguous:
        travelled += _delta(axis, sample.deg, previous)
        positions.append(travelled * direction)
        previous = sample.deg
    onset = next((i for i, position in enumerate(positions) if abs(position) > _DEADBAND_DEG), None)
    if onset is None or positions[onset] < 0.0:
        note = "No movement above the deadband observed." if onset is None else "Motion initially went away from the target."
        return MotionManeuver(axis, started, initial.deg, target, note=note)

    errors = [point - abs(displacement) for point in positions]
    last_outside = max((i for i, error in enumerate(errors) if abs(error) > _DEADBAND_DEG), default=-1)
    band_start = last_outside + 1
    settled = band_start < len(errors) and contiguous[-1].t - contiguous[band_start].t >= _DWELL_S
    delay = contiguous[onset].t - started if dispatch is not None and quiet_before else None
    settling = contiguous[band_start].t - started if settled and dispatch is not None else None
    overshoot = max(errors)
    outside_sides = [error > 0.0 for error in errors if abs(error) > _DEADBAND_DEG]
    crossings = sum(before != after for before, after in zip(outside_sides, outside_sides[1:]))
    note = "" if settled else "Settling dwell incomplete in the observed positions."
    if delay is None:
        note = (note + " " if note else "") + ("No timed motion command." if dispatch is None else "No stationary baseline for delay.")
    return MotionManeuver(
        axis, started, initial.deg, target, delay, max(0.0, overshoot) if settled or overshoot > _DEADBAND_DEG else None,
        settling, max(0, crossings - 1) if settled or crossings > 1 else None,
        mean(errors[band_start:]) * direction if settled else None, note,
    )


def _repeatability(maneuvers: list[MotionManeuver]) -> tuple[MotionRepeatability, ...]:
    groups: dict[tuple[str, float, str], list[float]] = {}
    for maneuver in maneuvers:
        if maneuver.start_deg is None or maneuver.settled_error_deg is None:
            continue
        target = maneuver.target_deg % 360.0 if maneuver.axis == "az" else maneuver.target_deg
        direction = "Positive" if _delta(maneuver.axis, target, maneuver.start_deg) > 0 else "Negative"
        groups.setdefault((maneuver.axis, round(target, 4), direction), []).append(maneuver.settled_error_deg)
    return tuple(
        MotionRepeatability(axis, target, direction, len(errors), max(errors) - min(errors))
        for (axis, target, direction), errors in sorted(groups.items()) if len(errors) >= 2
    )


def analyze_motion(
    events: Iterable[TelemetryEvent], *, duration_s: float | None = None,
    origin_monotonic: float | None = None, start_s: float | None = None, end_s: float | None = None,
) -> MotionDiagnostics:
    """Use host monotonic time for both live and archived telemetry from one session."""
    if any(value is not None and not isfinite(value) for value in (duration_s, start_s, end_s, origin_monotonic)):
        raise ValueError("Motion diagnosis time bounds must be finite.")
    if duration_s is not None and duration_s < 0.0:
        raise ValueError("Motion diagnosis duration cannot be negative.")
    axes = {axis: _AxisEvents() for axis in _AXES}
    origin = origin_monotonic
    antenna = None
    capture = None
    commands = []
    session = None
    last_s = 0.0
    for event in events:
        if origin is None:
            origin = event.received_monotonic
        if session is None:
            session = event.session_id
        elif event.session_id != session:
            raise ValueError("Motion diagnostics require events from one session.")
        last_s = max(last_s, event.received_monotonic - origin)
        if event.kind == "antenna":
            capture = _record_antenna(event, origin, axes, capture)
            antenna = event
        elif event.kind == "antenna_connection" and event.payload.get("state") != "CONNECTED":
            for axis in axes.values():
                _mark_position_gap(axis, last_s)
                if axis.setpoint and isfinite(axis.setpoint[-1][1]):
                    axis.setpoint.append((last_s, nan))
            antenna = capture = None
        elif event.kind == "tracking":
            _record_tracking(event, origin, axes, antenna)
        elif event.kind == "motion_command" and (command := _parse_command(event, origin)) is not None:
            commands.append(command)
            for name, axis in axes.items():
                if command.valid and command.axis == name and command.speed_setting is not None:
                    axis.speed_setting.append((command.time_s, command.speed_setting))
                rate = _number(event.payload.get("requested_rate_deg_s"))
                if command.valid and command.axis == name and rate is not None:
                    axis.requested_rate.append((command.time_s, rate))
                desired = command.az_set_deg if name == "az" else command.el_set_deg
                if command.valid and desired is not None and command.axis in {None, name} and command.source in {"manual", "positioner"}:
                    axis.fixed_steps.append((command.time_s, desired))
                    axis.setpoint.append((command.time_s, desired))
                if command.valid and command.source == "manual" and command.axis == name and desired is None:
                    if command.name in _MOTION_NAMES or command.name == "manual_jog":
                        axis.response_boundaries.append(command.time_s)

    end = max(0.0, end_s) if end_s is not None else last_s
    start = max(0.0, start_s or 0.0, end - duration_s if duration_s is not None else 0.0)
    start = min(start, end)
    commands.sort(key=lambda command: command.time_s)
    command_times = [command.time_s for command in commands]
    by_axis = {}
    maneuvers = []
    for name, axis in axes.items():
        by_axis[name] = AxisMotion(
            _series(axis.position, start, end, circle=name == "az"),
            _series(axis.setpoint, start, end, circle=name == "az"),
            _series(axis.rate, start, end), _series(axis.requested_rate, start, end), _series(axis.speed_setting, start, end),
            _series(axis.error, start, end), _series(axis.target_error, start, end),
        )
        boundaries = sorted(axis.response_boundaries)
        steps = []
        for t, desired in sorted(axis.fixed_steps):
            if (
                not steps or abs(_delta(name, desired, steps[-1][1])) > _DEADBAND_DEG
                or bisect_right(boundaries, t) > bisect_right(boundaries, steps[-1][0])
            ):
                steps.append((t, desired))
        axis.samples.sort(key=lambda sample: sample.t)
        sample_times = [p.t for p in axis.samples]
        for i, step in enumerate(steps):
            if not start <= step[0] <= end:
                continue
            dispatch = _command_for_step(name, *step, commands, command_times)
            next_s = min(end + 1e-9, steps[i + 1][0]) if i + 1 < len(steps) else end + 1e-9
            boundary = bisect_right(boundaries, max(step[0], dispatch.time_s if dispatch is not None else step[0]))
            if boundary < len(boundaries):
                next_s = min(next_s, boundaries[boundary])
            maneuver = _measure_maneuver(name, step, next_s, dispatch, axis.samples, sample_times)
            if maneuver is not None:
                maneuvers.append(maneuver)

    notes = []
    if any(not sample.verified for axis in axes.values() for sample in axis.samples if start <= sample.t <= end):
        notes.append("Some positions use reception time and are excluded from response timing and measured rates.")
    if any(axis.speed_setting for axis in by_axis.values()):
        notes.append("Driver speed settings use controller units. Calibrated requested rates use °/s.")
    if maneuvers:
        notes.append("Step metrics use a 0.05° band and a 0.5 s dwell. Delay is host dispatch to first observed movement.")
    else:
        notes.append("Delay, overshoot, settling and repeatability require fixed moves and verified position samples.")
    maneuvers.sort(key=lambda row: (row.command_time_s, row.axis))
    return MotionDiagnostics(
        MappingProxyType(by_axis), tuple(command for command in commands if start <= command.time_s <= end),
        tuple(maneuvers), _repeatability(maneuvers), tuple(notes), max(last_s, end), start, end,
    )
