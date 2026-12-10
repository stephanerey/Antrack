from datetime import UTC, datetime
from math import isfinite, isnan

import pytest

from antrack.core.motion_diagnostics import analyze_motion
from antrack.core.telemetry import TelemetryEvent


class JournalRecords:
    origin = 1000.0

    def __init__(self):
        self.events = []
        self.position_sequence = 0
        self.add(0.0, "session", {"state": "opened"})

    def add(self, t, kind, payload, *, source="test", measured=None, valid=True):
        self.events.append(TelemetryEvent(
            1, "motion-test", len(self.events) + 1, datetime(2026, 12, 9, tzinfo=UTC), self.origin + t,
            None, self.origin + measured if measured is not None else None, kind, source, payload, valid,
        ))

    def position(self, t, az, el=30.0, *, offset=0.02, fresh=True, missed=0):
        self.position_sequence += missed + 1
        payload = {"az": az, "el": el, "position_poll_interval_s": 0.2, "position_sample_sequence": self.position_sequence}
        if fresh:
            payload["position_sample_monotonic"] = self.origin + t
        self.add(t + offset, "antenna", payload, measured=t if fresh else None)

    def fixed_move(self, t, az):
        self.add(t + 0.018, "motion_command", {
            "command": "set_target_position", "az_set_deg": az,
            "started_monotonic_s": self.origin + t, "latency_s": 0.015, "result": True,
        }, source="positioner", measured=t + 0.015)


def test_aligns_pose_setpoint_and_commands_on_monotonic_time_across_azimuth_wrap():
    journal = JournalRecords()
    journal.position(0.1, 359.0)
    journal.add(0.27, "motion_command", {
        "command": "set_az_speed", "started_monotonic_s": 1000.25,
        "requested_speed": 125.0, "latency_s": 0.01,
    }, source="tracker", measured=0.26)
    journal.position(0.3, 1.0)
    journal.add(0.34, "tracking", {
        "state": "tracking", "az_set_deg": -0.2, "el_set_deg": 30.0, "antenna_sequence": 4,
        "scan_pointing": {"az": {"error_deg": 1.30}},
    })
    journal.add(0.42, "motion_command", {
        "command": "set_az_speed", "started_monotonic_s": 1000.4,
        "requested_rate_deg_s": 2.0,
    }, source="test", measured=0.41)
    journal.position(0.5, 2.0, fresh=False)

    data = analyze_motion(iter(journal.events))
    az = data.axes["az"]
    assert az.position_deg[0] == pytest.approx((0.1, 359.0))
    assert any(isnan(deg) for _, deg in az.position_deg)
    assert az.position_deg[-1] == pytest.approx((0.52, 2.0))
    assert [point for point in az.rate_deg_s if isfinite(point[1])] == [pytest.approx((0.2, 10.0))]
    assert az.setpoint_deg == (pytest.approx((0.34, 359.8)),)
    assert az.error_deg[0] == pytest.approx((0.3, 1.2))
    assert az.target_error_deg[0] == pytest.approx((0.3, 1.3))
    assert data.commands[0].time_s == pytest.approx(0.25)
    assert az.speed_setting[0] == pytest.approx((0.25, 125.0))
    assert az.requested_rate_deg_s[0] == pytest.approx((0.4, 2.0))
    assert data.commands[0].latency_s == pytest.approx(0.01)
    assert not data.maneuvers
    assert any("reception time" in note for note in data.notes)


def test_measures_step_response_and_groups_settled_repeats_by_target_and_direction():
    journal = JournalRecords()
    journal.position(0.0, 0.0)
    journal.position(0.2, 0.0)
    journal.fixed_move(0.25, 5.0)
    for t, az in (
        (0.3, 0.0), (0.4, 1.0), (0.5, 4.8), (0.6, 5.7), (0.7, 4.8), (0.8, 5.3),
        (0.9, 5.01), (1.1, 5.01), (1.3, 5.01), (1.5, 5.01), (1.65, 5.01),
    ):
        journal.position(t, az)
    journal.fixed_move(1.7, 0.0)
    for t, az in ((1.8, 4.4), (2.0, 0.0), (2.2, 0.0), (2.4, 0.0), (2.6, 0.0)):
        journal.position(t, az)
    journal.fixed_move(2.7, 5.0)
    for t, az in ((2.8, 0.1), (3.0, 4.9), (3.2, 5.03), (3.4, 5.03), (3.6, 5.03), (3.8, 5.03)):
        journal.position(t, az)

    data = analyze_motion(journal.events)
    first, returned, repeated = data.maneuvers
    assert first.delay_s == pytest.approx(0.15)
    assert first.overshoot_deg == pytest.approx(0.7)
    assert first.oscillations == 2
    assert first.settling_s == pytest.approx(0.65)
    assert first.settled_error_deg == pytest.approx(0.01)
    assert returned.target_deg == 0.0
    assert repeated.target_deg == 5.0
    assert len(data.repeatability) == 1
    [repeatability] = data.repeatability
    assert repeatability.trials == 2 and repeatability.direction == "Positive"
    assert repeatability.spread_deg == pytest.approx(0.02)


def test_missing_samples_break_velocity_and_prevent_unverified_settling():
    journal = JournalRecords()
    journal.position(0.1, 0.0)
    journal.position(0.2, 0.0)
    journal.fixed_move(0.25, 5.0)
    journal.position(0.3, 0.4)
    journal.position(0.4, 5.0, missed=1)
    for t in (0.6, 0.8, 1.0, 1.2):
        journal.position(t, 5.0)

    data = analyze_motion(journal.events)
    [move] = data.maneuvers
    assert move.delay_s == pytest.approx(0.05)
    assert move.overshoot_deg is None
    assert move.settling_s is None
    assert move.settled_error_deg is None
    assert any(isnan(deg) for _, deg in data.axes["az"].position_deg)
    assert not any(rate > 30 for _, rate in data.axes["az"].rate_deg_s)


def test_window_retains_archive_origin_and_uses_preceding_baseline():
    journal = JournalRecords()
    journal.position(20.1, 355.0)
    journal.position(20.2, 355.0)
    journal.fixed_move(20.3, 2.0)
    for t, az in ((20.4, 355.0), (20.5, 358.0), (20.6, 2.0), (20.8, 2.0), (21.0, 2.0), (21.2, 2.0)):
        journal.position(t, az)

    data = analyze_motion(journal.events[1:], origin_monotonic=1000.0, start_s=20.25, end_s=22.0)
    assert data.start_s == 20.25 and data.end_s == 22.0 and data.duration_s == 22.0
    assert data.axes["az"].position_deg[0] == pytest.approx((20.4, 355.0))
    [move] = data.maneuvers
    assert move.command_time_s == pytest.approx(20.3)
    assert move.delay_s == pytest.approx(0.2)
    assert move.settling_s == pytest.approx(0.3)
    assert move.settled_error_deg == pytest.approx(0.0)


def test_target_observation_without_command_has_no_dispatch_timing():
    journal = JournalRecords()
    journal.position(0.0, 0.0)
    journal.position(0.1, 0.0)
    journal.add(0.18, "tracking", {"state": "positioning", "static_setpoint": True, "az_set_deg": 3.0})
    for t, az in ((0.2, 0.0), (0.3, 1.0), (0.4, 3.0), (0.6, 3.0), (0.8, 3.0), (1.0, 3.0)):
        journal.position(t, az)

    data = analyze_motion(journal.events)
    [move] = data.maneuvers
    assert move.delay_s is None and move.settling_s is None
    assert move.settled_error_deg == pytest.approx(0.0)
    assert "No timed motion command" in move.note


def test_directional_positioner_command_uses_only_its_own_axis():
    journal = JournalRecords()
    journal.position(0.0, 0.0)
    journal.position(0.1, 0.0)
    journal.add(0.25, "motion_command", {
        "command": "move_cw", "axis": "az", "az_set_deg": 2.0, "el_set_deg": 50.0,
        "started_monotonic_s": 1000.2,
    }, source="positioner", measured=0.24)
    for t, az in ((0.3, 0.1), (0.4, 2.0), (0.6, 2.0), (0.8, 2.0), (1.0, 2.0)):
        journal.position(t, az)

    data = analyze_motion(journal.events)
    [movement] = data.maneuvers
    assert movement.axis == "az"
    assert movement.delay_s == pytest.approx(0.1)
    assert movement.settling_s == pytest.approx(0.2)
    assert not data.axes["el"].setpoint_deg
