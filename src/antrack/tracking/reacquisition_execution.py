"""Feedback-driven motion intents and the virtual actuator used in Before Tracking."""

from __future__ import annotations

from dataclasses import dataclass
from math import copysign, isfinite
from typing import Literal

from antrack.tracking.reacquisition import (
    MotionEnvelope, MotionGuarantees, MotionPose, ReacquisitionPlan,
    _input_problem, is_mechanical_path_clear,
)


_SECONDS_PER_MINUTE = 60.0
_TIME_EPSILON_MIN = 1e-9
_Axis = Literal["AZ", "EL"]
_Phase = Literal["ready", "positioning", "settling", "waiting", "handoff", "hold", "stopped"]


@dataclass(frozen=True, slots=True)
class ReacquisitionContract:
    plan: ReacquisitionPlan
    envelope: MotionEnvelope
    guarantees: MotionGuarantees
    selection: str = ""


@dataclass(frozen=True, slots=True)
class MotionIntent:
    action: Literal["move", "stop", "handoff"]
    axis: _Axis | None = None
    position_deg: float | None = None
    direction: Literal["CW", "CCW", "UP", "DOWN"] | None = None


@dataclass(frozen=True, slots=True)
class ReacquisitionStep:
    phase: _Phase
    detail: str = ""
    intent: MotionIntent | None = None


class ReacquisitionExecution:
    """One run over a verified plan. Intent delivery and controller I/O are separate."""

    def __init__(self, contract: ReacquisitionContract, *, tolerance_deg: float = 0.01):
        if not isfinite(tolerance_deg) or tolerance_deg <= 0:
            raise ValueError("Position tolerance must be finite and positive.")
        self.contract = contract
        self._tolerance = tolerance_deg
        self.phase: _Phase = "ready"
        self.detail = ""
        self._now_min: float | None = None
        self._move: tuple[_Axis, tuple[float, float], tuple[float, float]] | None = None
        self._settling_at_min: float | None = None
        self._last_pose: tuple[float, float] | None = None
        self._last_measured_min: float | None = None

    def _step(self, phase: _Phase, detail: str, intent: MotionIntent | None = None) -> ReacquisitionStep:
        self.phase = phase
        self.detail = detail
        return ReacquisitionStep(phase, detail, intent)

    def _hold(self, reason: str) -> ReacquisitionStep:
        return self._step("hold", reason, MotionIntent("stop"))

    def stop(self) -> ReacquisitionStep:
        if self.phase in {"hold", "stopped"}:
            return ReacquisitionStep(self.phase, self.detail)
        return self._step("stopped", "The operator stopped the run.", MotionIntent("stop"))

    def _at_point(self, current: tuple[float, float], target: tuple[float, float]) -> bool:
        return all(abs(actual - desired) <= self._tolerance for actual, desired in zip(current, target))

    def _move_towards(
        self, position: tuple[float, float], target: tuple[float, float], now_min: float, measured_min: float,
    ) -> ReacquisitionStep:
        plan, envelope, guarantees = self.contract.plan, self.contract.envelope, self.contract.guarantees
        az_delta, el_delta = target[0] - position[0], target[1] - position[1]
        if self._at_point(position, target):
            if plan.status == "wait":
                return self._step("waiting", "Stationary at the waiting point.")
            self._settling_at_min = measured_min
            return self._step("settling", "Confirm stationary feedback at the waiting point.")
        if plan.status != "reposition":
            return self._hold("The measured position has left the waiting point.")

        # Check the full route and the time left again when each axis is started.
        if not is_mechanical_path_clear(envelope, *position, *target):
            return self._hold("The remaining route is outside the verified travel.")
        if guarantees.route == "shortest" and abs(az_delta) >= 180.0:
            return self._hold("The controller cannot guarantee this azimuth turn.")
        seconds = abs(az_delta) / guarantees.az_min_rate_deg_s + abs(el_delta) / guarantees.el_min_rate_deg_s
        if now_min + (seconds + guarantees.settle_s) / _SECONDS_PER_MINUTE > plan.acquisition_min + _TIME_EPSILON_MIN:
            return self._hold("The remaining move and settle time exceed the acquisition deadline.")

        if abs(az_delta) > self._tolerance:
            axis = "AZ"
            endpoint = (target[0], position[1])
            direction = "CW" if az_delta > 0.0 else "CCW"
            angle = target[0]
        else:
            axis = "EL"
            endpoint = (position[0], target[1])
            direction = "UP" if el_delta > 0.0 else "DOWN"
            angle = target[1]
        self._move = (axis, position, endpoint)
        return self._step("positioning", f"Moving {axis} {direction} to {angle:.2f}°.",
                          MotionIntent("move", axis, angle, direction))

    def tick(
        self,
        now_min: float,
        pose: MotionPose,
        contract: ReacquisitionContract,
        *,
        motion_permitted: bool,
        tracking_permitted: bool,
    ) -> ReacquisitionStep:
        if self.phase in {"hold", "stopped", "handoff"}:
            return ReacquisitionStep(self.phase, self.detail)
        if contract != self.contract:
            return self._hold("The selected target, plan or motion limits changed.")
        if not motion_permitted:
            return self._hold("Permission to move was withdrawn.")
        if not isfinite(now_min) or (self._now_min is not None and now_min < self._now_min):
            return self._hold("The run clock is unavailable or moved backwards.")
        self._now_min = now_min
        plan, envelope, guarantees = contract.plan, contract.envelope, contract.guarantees
        if self.phase == "ready":
            problem = _input_problem(envelope, pose, guarantees, now_min)
            if problem is not None:
                return self._hold(problem)
            if (plan.status == "hold" or not plan.waypoints or len(plan.follow_path) < 2
                    or plan.latest_start_min is None or plan.acquisition_min is None
                    or plan.feasible_until_min is None or now_min > plan.latest_start_min):
                return self._hold("The acquisition plan is unavailable or its latest start has passed.")
            wait = plan.waypoints[-1]
            first, second = plan.follow_path[:2]
            if (wait.at_min != first.at_min or first.at_min != plan.acquisition_min
                    or first.at_min >= second.at_min
                    or (wait.az_raw_deg, wait.el_raw_deg) != (first.az_raw_deg, first.el_raw_deg)
                    or not is_mechanical_path_clear(
                        envelope, first.az_raw_deg, first.el_raw_deg, second.az_raw_deg, second.el_raw_deg,
                    )):
                return self._hold("The plan does not establish a safe tracking handoff.")

        if (pose.az_raw_deg is None or pose.el_raw_deg is None or pose.measured_at_min is None
                or pose.stationary is None
                or not all(isfinite(value) for value in (pose.az_raw_deg, pose.el_raw_deg, pose.measured_at_min))):
            return self._hold("Measured position or stopped-state feedback is unavailable.")
        age_s = (now_min - pose.measured_at_min) * _SECONDS_PER_MINUTE
        position = (pose.az_raw_deg, pose.el_raw_deg)
        if (not 0.0 <= age_s <= guarantees.max_position_age_s
                or (self._last_measured_min is not None and pose.measured_at_min < self._last_measured_min)
                or (pose.measured_at_min == self._last_measured_min and position != self._last_pose)):
            return self._hold("The measured position is stale or out of sequence.")
        self._last_measured_min = pose.measured_at_min
        previous = self._last_pose or position
        if not is_mechanical_path_clear(envelope, *previous, *position):
            return self._hold("Measured motion left the verified travel.")
        self._last_pose = position
        waypoint = plan.waypoints[-1]
        target = (waypoint.az_raw_deg, waypoint.el_raw_deg)
        if now_min > plan.acquisition_min + _TIME_EPSILON_MIN and self.phase != "waiting":
            return self._hold("The waiting point was not confirmed before acquisition.")
        if self.phase == "ready":
            step = self._move_towards(position, target, now_min, pose.measured_at_min)
            if step.intent is not None:
                return step
        elif self.phase == "positioning":
            axis, start, endpoint = self._move
            within_route = all(
                min(origin, limit) - self._tolerance <= actual <= max(origin, limit) + self._tolerance
                for origin, limit, actual in zip(start, endpoint, position)
            )
            index = 0 if axis == "AZ" else 1
            direction = copysign(1.0, endpoint[index] - start[index])
            if not within_route or (position[index] - previous[index]) * direction < -self._tolerance:
                return self._hold(f"Measured position left the requested {axis} route.")
            if not self._at_point(position, endpoint) or not pose.stationary:
                return ReacquisitionStep(self.phase, self.detail)
            step = self._move_towards(position, target, now_min, pose.measured_at_min)
            if step.intent is not None:
                return step

        if not pose.stationary or not self._at_point(position, target):
            return self._hold("The antenna did not remain stationary at the waiting point.")
        if self.phase == "settling":
            settle_min = guarantees.settle_s / _SECONDS_PER_MINUTE
            if pose.measured_at_min + _TIME_EPSILON_MIN < self._settling_at_min + settle_min:
                return ReacquisitionStep(self.phase, self.detail)
            self._step("waiting", "Stationary at the waiting point.")

        if now_min + _TIME_EPSILON_MIN < plan.acquisition_min:
            return ReacquisitionStep(self.phase, self.detail)
        latest = min(plan.follow_path[1].at_min, plan.feasible_until_min,
                     plan.acquisition_min + guarantees.max_position_age_s / _SECONDS_PER_MINUTE)
        if now_min > latest or not tracking_permitted:
            return self._hold("The planned handoff no longer has a valid tracking window.")
        return self._step("handoff", "Tracking handoff is permitted.", MotionIntent("handoff"))


class VirtualReacquisitionAxis:
    """A virtual actuator with measured position and a separately injectable feedback fault."""

    def __init__(self, az_deg: float, el_deg: float, start_min: float, guarantees: MotionGuarantees):
        self.position = (az_deg, el_deg)
        self._clock_min = start_min
        self._guarantees = guarantees
        self._move: MotionIntent | None = None

    def accept(self, intent: MotionIntent | None) -> None:
        if intent is not None:
            self._move = intent if intent.action == "move" else None

    def feedback(self, now_min: float, *, stale: bool = False) -> MotionPose:
        elapsed_s = (now_min - self._clock_min) * _SECONDS_PER_MINUTE
        self._clock_min = now_min
        if self._move is not None:
            az, el = self.position
            intent = self._move
            actual, rate = ((az, self._guarantees.az_min_rate_deg_s) if intent.axis == "AZ"
                            else (el, self._guarantees.el_min_rate_deg_s))
            delta = intent.position_deg - actual
            if abs(delta) <= rate * elapsed_s + 1e-9:
                actual = intent.position_deg
                self._move = None
            else:
                actual += copysign(rate * elapsed_s, delta)
            self.position = (actual, el) if intent.axis == "AZ" else (az, actual)
        sampled_min = now_min
        if stale:
            sampled_min -= (self._guarantees.max_position_age_s + 1) / _SECONDS_PER_MINUTE
        return MotionPose(*self.position, sampled_min, stationary=self._move is None)
