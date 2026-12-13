from dataclasses import replace

import pytest

from antrack.tracking.reacquisition import (
    MotionEnvelope,
    MotionGuarantees,
    MotionPose,
    is_mechanical_path_clear,
    plan_reacquisition,
    reacquisition_simulation,
)


GUARANTEES = MotionGuarantees("directed", 2.0, 1.0, 2.0, 4.0)
ENVELOPE = MotionEnvelope(0.0, 360.0)


def _track(minutes, azimuths, elevations=None, **extra):
    return {
        "minutes": minutes,
        "az": azimuths,
        "el": [25.0] * len(azimuths) if elevations is None else elevations,
        **extra,
    }


def test_directed_route_checks_swept_azimuth_and_reacquires_on_safe_side():
    envelope = MotionEnvelope(-20.0, 400.0, az_forbidden=((350.0, 10.0),))
    track = _track([6.0, 7.0, 8.0], [20.0, 22.0, 355.0])

    plan = plan_reacquisition(track, envelope, MotionPose(340, 25, 0, True), GUARANTEES, now_min=0)

    assert plan.status == "reposition"
    assert plan.waypoints[0].az_raw_deg == 20.0
    assert plan.waypoints[0].az_direction == "CCW"
    assert plan.waypoints[0].el_direction is None
    assert plan.acquisition_min == 6.0
    assert plan.feasible_until_min == 7.0
    assert plan.move_time_upper_s == 162.0
    assert plan.latest_start_min == pytest.approx(6.0 - 162.0 / 60.0)
    assert [point.az_raw_deg for point in plan.follow_path] == [20.0, 22.0]


def test_backend_shortest_route_cannot_replace_the_safe_long_route():
    envelope = MotionEnvelope(-20.0, 400.0, az_forbidden=((350.0, 10.0),))
    track = _track([6.0, 7.0], [20.0, 22.0])

    plan = plan_reacquisition(
        track, envelope, MotionPose(340, 25, 0, True),
        replace(GUARANTEES, route="shortest"), now_min=0,
    )

    assert plan.status == "hold"
    assert "No route" in plan.reason
    assert not plan.waypoints


def test_simulated_motion_uses_the_planned_mechanical_route_and_waits_until_acquisition():
    envelope = MotionEnvelope(-20.0, 400.0, az_forbidden=((350.0, 10.0),))
    track = _track([6.0, 7.0], [20.0, 22.0], [35.0, 36.0])
    plan = plan_reacquisition(track, envelope, MotionPose(340, 25, 0, True), GUARANTEES, now_min=0)

    frames = reacquisition_simulation(plan, 340, 25, GUARANTEES, start_min=0)
    assert [frame.phase for frame in (frames[0], frames[32], frames[48], frames[-1])] == [
        "positioning", "settling", "waiting", "tracking",
    ]
    assert frames[16].az_raw_deg == 20.0
    assert frames[16].el_raw_deg == 25.0
    assert frames[16].at_min == pytest.approx(160.0 / 60.0)
    assert frames[32].el_raw_deg == 35.0
    assert frames[48].at_min == pytest.approx(172.0 / 60.0)
    assert all(first.at_min < second.at_min for first, second in zip(frames, frames[1:]))
    assert all(
        is_mechanical_path_clear(
            envelope, first.az_raw_deg, first.el_raw_deg, second.az_raw_deg, second.el_raw_deg,
        )
        for first, second in zip(frames, frames[1:])
    )
    assert frames[-2].at_min == plan.acquisition_min
    assert frames[-1].at_min == plan.feasible_until_min
    assert reacquisition_simulation(plan, 340, 25, GUARANTEES, start_min=6.0) == ()


def test_simulated_wait_plan_does_not_show_a_move():
    plan = plan_reacquisition(
        _track([6.0, 7.0], [20.0, 22.0]), ENVELOPE,
        MotionPose(20, 25, 0, True), GUARANTEES, now_min=0,
    )
    frames = reacquisition_simulation(plan, 20, 25, GUARANTEES, start_min=0)
    assert {frame.phase for frame in frames} == {"waiting", "tracking"}
    assert all((frame.az_raw_deg, frame.el_raw_deg) == (20, 25) for frame in frames if frame.phase == "waiting")


def test_cable_travel_refuses_north_wrap_until_a_new_physical_course_is_reachable():
    track = _track([6.0, 7.0, 8.0], [355.0, 4.0, 12.0])

    plan = plan_reacquisition(track, ENVELOPE, MotionPose(350, 25, 0, True), GUARANTEES, now_min=0)

    assert plan.status == "reposition"
    assert plan.acquisition_min == 7.0
    assert plan.waypoints[0].az_raw_deg == 4.0
    assert [point.az_raw_deg for point in plan.follow_path] == [4.0, 12.0]


def test_wait_at_measured_point_and_prefer_longer_reachable_follow_course():
    track = _track([8.0, 10.0, 12.0], [15.0, 30.0, 120.0])
    wait = plan_reacquisition(track, ENVELOPE, MotionPose(15, 25, 0, True), GUARANTEES, now_min=0)

    assert wait.status == "wait"
    assert wait.move_time_upper_s == 0.0
    assert wait.latest_start_min == wait.acquisition_min == 8.0
    assert wait.feasible_until_min == 12.0

    multi_turn = MotionEnvelope(0.0, 450.0)
    plan = plan_reacquisition(track, multi_turn, MotionPose(370, 25, 0, True), GUARANTEES, now_min=0)
    assert plan.waypoints[0].az_raw_deg == 15.0
    assert plan.feasible_until_min == 12.0


def test_elevation_offsets_and_forbidden_sweeps_use_mechanical_coordinates():
    pose = MotionPose(50, 20, 0, True)
    track = _track([4.0, 5.0], [70.0, 75.0], [60.0, 61.0])
    envelope = MotionEnvelope(0.0, 360.0, az_offset_deg=20, el_offset_deg=10)

    plan = plan_reacquisition(track, envelope, pose, GUARANTEES, now_min=0)
    assert plan.status == "reposition"
    assert plan.waypoints[0].az_raw_deg == 50.0
    assert plan.waypoints[0].el_raw_deg == 50.0
    assert plan.waypoints[0].el_direction == "UP"

    forbidden = replace(envelope, el_forbidden=((30.0, 40.0),))
    assert plan_reacquisition(track, forbidden, pose, GUARANTEES, now_min=0).status == "hold"
    beyond_travel = _track([4.0, 5.0], [70.0, 75.0], [60.0, 61.0])
    assert plan_reacquisition(
        beyond_travel, replace(envelope, el_offset_deg=-30), pose, GUARANTEES, now_min=0,
    ).status == "hold"


def test_explicit_settling_time_and_future_sample_gap_are_applied():
    pose = MotionPose(50, 25, 0, True)
    track = _track([1.0, 2.0], [168.0, 169.0])
    plan = plan_reacquisition(track, ENVELOPE, pose, GUARANTEES, now_min=0)
    assert plan.status == "hold"
    assert "settling time" in plan.reason
    assert plan_reacquisition(
        track, ENVELOPE, pose, replace(GUARANTEES, settle_s=1.0), now_min=0,
    ).status == "reposition"
    assert plan_reacquisition(
        track, ENVELOPE, pose, replace(GUARANTEES, max_sample_gap_s=59.0), now_min=0,
    ).status == "hold"


def test_visibility_and_sample_uncertainty_produce_holds():
    pose = MotionPose(50, 25, 0, True)
    cases = (
        ({}, True),
        ({"occulted": [False, None]}, True),
        ({"occulted": [False, True]}, True),
        ({"clearance_el": [5.0, None]}, False),
        ({"site_horizon_el": [30.0, 29.0]}, False),
    )
    for extra, require_occultation in cases:
        track = _track([4.0, 5.0], [60.0, 63.0], **extra)
        assert plan_reacquisition(
            track, ENVELOPE, pose, GUARANTEES, now_min=0, require_occultation=require_occultation,
        ).status == "hold"
    ambiguous = _track([4.0, 5.0], [60.0, 240.0])
    assert plan_reacquisition(ambiguous, ENVELOPE, pose, GUARANTEES, now_min=0).status == "hold"


@pytest.mark.parametrize(
    ("pose", "envelope", "guarantees", "reason"),
    [
        (MotionPose(50, 25, 0, True), MotionEnvelope(), GUARANTEES, "Calibrated"),
        (MotionPose(None, 25, 0, True), ENVELOPE, GUARANTEES, "actual unwrapped"),
        (MotionPose(50, 25, 0, False), ENVELOPE, GUARANTEES, "stationary"),
        (MotionPose(50, 25, -1, True), ENVELOPE, GUARANTEES, "time bounds"),
        (MotionPose(50, 25, 0, True), ENVELOPE, replace(GUARANTEES, route="unknown"), "backend"),
        (MotionPose(50, 25, 0, True), ENVELOPE, replace(GUARANTEES, az_min_rate_deg_s=None), "travel time"),
        (MotionPose(350, 25, 0, True), MotionEnvelope(0, 360, ((350, 10),)), GUARANTEES, "safe travel"),
    ],
)
def test_uncertain_or_unsafe_start_holds_without_waypoints(pose, envelope, guarantees, reason):
    plan = plan_reacquisition(_track([4.0, 5.0], [60.0, 63.0]), envelope, pose, guarantees, now_min=0)

    assert plan.status == "hold"
    assert reason in plan.reason
    assert not plan.waypoints
    assert plan.acquisition_min is None
