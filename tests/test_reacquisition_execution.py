from dataclasses import replace

import pytest

from antrack.tracking.reacquisition import (
    MotionEnvelope, MotionGuarantees, MotionPose, plan_reacquisition, reacquisition_simulation,
)
from antrack.tracking.reacquisition_execution import (
    ReacquisitionContract, ReacquisitionExecution, VirtualReacquisitionAxis,
)


def _plan():
    envelope = MotionEnvelope(-20, 400, az_forbidden=((350.0, 10.0),))
    guarantees = MotionGuarantees("directed", 2.0, 1.0, 2.0, 4.0)
    pose = MotionPose(340, 25, 0, True)
    track = {"minutes": (6.0, 7.0), "az": (20.0, 22.0), "el": (35.0, 36.0)}
    plan = plan_reacquisition(track, envelope, pose, guarantees, now_min=0)
    assert plan.status == "reposition"
    return ReacquisitionContract(plan, envelope, guarantees, "first target"), pose


def _tick(runner, contract, pose, at_min, *, motion_permitted=True, tracking_permitted=True):
    return runner.tick(
        at_min, pose, contract, motion_permitted=motion_permitted, tracking_permitted=tracking_permitted,
    )


def test_virtual_motor_executes_two_legs_and_hands_off_after_a_confirmed_wait():
    contract, pose = _plan()
    run = ReacquisitionExecution(contract)
    motor = VirtualReacquisitionAxis(340, 25, 0, contract.guarantees)
    frames = reacquisition_simulation(contract.plan, 340, 25, contract.guarantees, start_min=0)
    phases = []
    intents = []
    for frame in frames:
        pose = motor.feedback(frame.at_min)
        step = _tick(run, contract, pose, frame.at_min)
        phases.append(step.phase)
        if step.intent is not None:
            intents.append((frame.at_min, step.intent))
        motor.accept(step.intent)
        if step.phase == "handoff":
            break
    assert set(phases) == {"positioning", "settling", "waiting", "handoff"}
    assert [intent.action for _, intent in intents] == ["move", "move", "handoff"]
    assert [intent.axis for _, intent in intents] == ["AZ", "EL", None]
    assert [intent.direction for _, intent in intents] == ["CCW", "UP", None]
    assert intents[-1][0] == pytest.approx(contract.plan.acquisition_min)
    assert motor.position == (20.0, 35.0)
    assert _tick(run, contract, motor.feedback(6.1), 6.1).intent is None


@pytest.mark.parametrize(
    "fault", ["stale", "unavailable", "changed_limits", "changed_target", "permission_lost", "wrong_axis", "reused_time"],
)
def test_fault_latches_hold_and_sends_stop_once(fault):
    contract, pose = _plan()
    run = ReacquisitionExecution(contract)
    motor = VirtualReacquisitionAxis(340, 25, 0, contract.guarantees)
    motor.accept(_tick(run, contract, pose, 0).intent)
    later = 0.05
    pose = motor.feedback(later, stale=fault == "stale")
    revised = contract
    if fault == "unavailable":
        pose = replace(pose, stationary=None)
    if fault == "changed_limits":
        revised = replace(contract, envelope=replace(contract.envelope, az_max_deg=345))
    if fault == "changed_target":
        revised = replace(contract, selection="replacement target")
    if fault == "wrong_axis":
        pose = replace(pose, el_raw_deg=35.0)
    if fault == "reused_time":
        pose = replace(pose, measured_at_min=0.0)
    step = _tick(run, revised, pose, later, motion_permitted=fault != "permission_lost")
    assert step.phase == "hold"
    assert step.intent.action == "stop"
    motor.accept(step.intent)
    stopped_at = motor.position
    pose = motor.feedback(later + 0.1)
    assert motor.position == stopped_at
    assert _tick(run, contract, pose, later + 0.1).intent is None
    assert run.phase == "hold"
    assert run.stop().intent is None


def test_operator_stop_before_acquisition_latches_with_no_later_handoff():
    contract, pose = _plan()
    run = ReacquisitionExecution(contract)
    assert _tick(run, contract, pose, 0).intent.action == "move"
    assert run.stop().intent.action == "stop"
    assert _tick(run, contract, MotionPose(20, 35, 6, True), 6).phase == "stopped"
    assert _tick(run, contract, MotionPose(20, 35, 6, True), 6).intent is None


def test_waiting_plan_needs_no_position_intent_and_refuses_unavailable_tracking():
    envelope = MotionEnvelope(0, 360)
    guarantees = MotionGuarantees("directed", 2, 1, 0, 4)
    pose = MotionPose(20, 35, 0, True)
    track = {"minutes": (2.0, 3.0), "az": (20.0, 22.0), "el": (35.0, 35.0)}
    plan = plan_reacquisition(track, envelope, pose, guarantees, now_min=0)
    assert plan.status == "wait"
    contract = ReacquisitionContract(plan, envelope, guarantees)
    run = ReacquisitionExecution(contract)
    initial = _tick(run, contract, pose, 0)
    assert initial.phase == "waiting" and initial.intent is None
    result = _tick(run, contract, replace(pose, measured_at_min=2.0), 2.0, tracking_permitted=False)
    assert result.phase == "hold"
    assert result.intent.action == "stop"


def test_exact_deadline_accepts_stationary_feedback_when_no_settling_time_is_required():
    envelope = MotionEnvelope(0, 360)
    guarantees = MotionGuarantees("directed", 2, 1, 0, 4)
    pose = MotionPose(20, 35, 0, True)
    acquisition = 10.0 / 60.0
    track = {"minutes": (acquisition, 1.0), "az": (40.0, 42.0), "el": (35.0, 35.0)}
    plan = plan_reacquisition(track, envelope, pose, guarantees, now_min=0)
    assert plan.status == "reposition"
    contract = ReacquisitionContract(plan, envelope, guarantees)
    run = ReacquisitionExecution(contract)
    assert _tick(run, contract, pose, 0).intent.action == "move"
    result = _tick(run, contract, MotionPose(40, 35, acquisition, True), acquisition)
    assert result.intent.action == "handoff"
