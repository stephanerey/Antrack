import json
import math
from concurrent.futures import CancelledError
from datetime import datetime, timedelta, timezone

import pytest

from antrack.core.replay import ReplaySession


START = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def _event(sequence, monotonic, kind, payload, *, source="antrack", session_id="session-a", wall_offset=None, valid=True):
    wall_s = monotonic - 100.0 if wall_offset is None else wall_offset
    return {
        "version": 1,
        "session_id": session_id,
        "sequence": sequence,
        "received_at": (START + timedelta(seconds=wall_s)).isoformat(),
        "received_monotonic": monotonic,
        "measured_at": None,
        "measured_monotonic": None,
        "kind": kind,
        "source": source,
        "payload": payload,
        "valid": valid,
    }


def _write_session(path, *events, tail=b""):
    data = "".join(f"{json.dumps(event)}\n" for event in events).encode("utf-8")
    path.write_bytes(data + tail)
    return path


@pytest.fixture
def recorded_session(tmp_path):
    return _write_session(
        tmp_path / "a.jsonl",
        _event(1, 100.0, "session", {"state": "opened"}),
        _event(2, 100.5, "target", {"name": "Sun", "az": 41.0, "el": 20.0}, source="ephemeris"),
        _event(3, 101.0, "antenna", {"az": 40.2, "el": 19.7}, source="axis_driver", wall_offset=-20.0),
        _event(4, 102.0, "target", {"name": "Moon"}, source="ephemeris", valid=False),
        _event(5, 103.0, "target", {"name": "Moon", "az": 111.0, "el": 19.0}, source="ephemeris"),
        _event(6, 103.0, "target", {"name": "Moon", "az": 112.0, "el": 20.0}, source="ephemeris"),
        _event(7, 103.5, "antenna", {"az": None, "el": None}, source="axis_driver", valid=False),
        _event(8, 104.0, "motion_command", {"command": "stop_az", "result": 10}, source="tracker"),
        _event(9, 104.5, "scan_measurement", {"value": -70.0, "unit": "dBm"}, source="scan"),
        _event(10, 105.0, "session", {"state": "closed"}),
    )


def test_replay_uses_receive_monotonic_time_and_clamps_seek(recorded_session):
    replay = ReplaySession(recorded_session)

    assert replay.session_id == "session-a"
    assert replay.started_at == START
    assert replay.duration_s == 5.0
    assert replay.missing_events == 0
    assert replay.ended_cleanly is True
    start = replay.snapshot_at(-4.0)
    assert start.position_s == 0.0
    assert set(start.events) == {"session"}
    assert "antenna" not in replay.snapshot_at(0.9).events

    sampled = replay.snapshot_at(1.0)
    assert sampled.position_s == 1.0
    assert sampled.events["target"].payload["name"] == "Sun"
    antenna = sampled.events["antenna"]
    assert antenna.received_at < replay.started_at
    assert antenna.payload == {"az": 40.2, "el": 19.7}

    end = replay.snapshot_at(500.0)
    assert end.position_s == 5.0
    assert end.events["session"].payload["state"] == "closed"
    assert end.events["motion_command"].payload["command"] == "stop_az"
    assert end.events["scan_measurement"].payload["unit"] == "dBm"


def test_replay_rebuilds_same_state_for_repeated_or_backwards_seeks(recorded_session):
    replay = ReplaySession(recorded_session)

    target_switch = replay.snapshot_at(2.0)
    assert target_switch.events["target"].payload == {"name": "Moon"}
    assert target_switch.events["target"].valid is False
    assert target_switch.events["antenna"].valid is True

    equal_time = replay.snapshot_at(3.0)
    assert equal_time.events["target"].sequence == 6
    assert equal_time.events["target"].payload["az"] == 112.0
    equal_time.events["target"].payload["az"] = -1.0
    equal_time.events.pop("antenna")
    assert replay.snapshot_at(3.0).events["target"].payload["az"] == 112.0

    disconnected = replay.snapshot_at(5.0)
    assert disconnected.events["antenna"].valid is False
    assert disconnected.events["antenna"].payload["az"] is None
    assert replay.snapshot_at(2.0) == target_switch
    assert replay.snapshot_at(1.0).events["antenna"].valid is True
    assert replay.snapshot_at(5.0) == disconnected


def test_replay_reads_bounded_intervals_without_losing_equal_time_events(recorded_session):
    replay = ReplaySession(recorded_session)

    assert replay.origin_monotonic == 100.0
    assert [event.sequence for event in replay.events_between(2.5, 4.0)] == [5, 6, 7, 8]
    assert [event.sequence for event in replay.events_between(-10.0, 0.5)] == [1, 2]
    assert list(replay.events_between(6.0, 10.0)) == []
    with pytest.raises(CancelledError):
        list(replay.events_between(0.0, 5.0, cancelled=lambda: True))
    with pytest.raises(ValueError, match="finite and ordered"):
        list(replay.events_between(3.0, 2.0))


def test_replay_keeps_independent_sessions_and_does_not_write(recorded_session, tmp_path):
    other_session = _write_session(
        tmp_path / "b.jsonl",
        _event(1, 100.0, "target", {"name": "Jupiter"}, session_id="session-b", source="ephemeris"),
    )
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in tmp_path.iterdir()}

    session_a = ReplaySession(recorded_session)
    session_b = ReplaySession(other_session)
    assert session_a.snapshot_at(1.0).events["target"].payload["name"] == "Sun"
    assert session_b.session_id == "session-b"
    assert session_b.duration_s == 0.0
    assert session_b.ended_cleanly is False
    assert session_b.snapshot_at(1.0).events["target"].payload["name"] == "Jupiter"
    assert "antenna" not in session_b.snapshot_at(1.0).events
    assert session_a.snapshot_at(3.0).events["target"].payload["name"] == "Moon"

    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in tmp_path.iterdir()} == before


def test_replay_counts_sequence_gaps_and_ignores_an_incomplete_tail(tmp_path):
    path = _write_session(
        tmp_path / "partial.jsonl",
        _event(3, 100.0, "target", {"name": "Sun"}),
        _event(6, 101.0, "session", {"state": "closed"}),
        tail=b'{"version":1',
    )

    replay = ReplaySession(path)

    assert replay.missing_events == 4
    assert replay.ended_cleanly is False
    assert replay.duration_s == 1.0
    assert replay.snapshot_at(1.0).events["session"].payload == {"state": "closed"}


@pytest.mark.parametrize(
    "bad_line",
    [
        b'{"version":1}\n',
        (json.dumps(_event(2, 101.0, "target", {}, session_id="mixed")) + "\n").encode("utf-8"),
        (json.dumps(_event(2, 99.0, "target", {})) + "\n").encode("utf-8"),
        (json.dumps(_event(1, 101.0, "target", {})) + "\n").encode("utf-8"),
    ],
    ids=["bad-record", "mixed-session", "monotonic-backwards", "duplicate-sequence"],
)
def test_replay_rejects_complete_corrupt_records(tmp_path, bad_line):
    path = _write_session(
        tmp_path / "corrupt.jsonl",
        _event(1, 100.0, "session", {"state": "opened"}),
        tail=bad_line,
    )

    with pytest.raises(ValueError):
        ReplaySession(path)


def test_replay_can_cancel_indexing_without_modifying_source(recorded_session):
    original = recorded_session.read_bytes()
    attempts = iter([False, False, True])

    with pytest.raises(CancelledError):
        ReplaySession(recorded_session, cancelled=lambda: next(attempts))

    assert recorded_session.read_bytes() == original


def test_replay_rejects_nonfinite_seek_positions(recorded_session):
    replay = ReplaySession(recorded_session)

    for value in (math.inf, -math.inf, math.nan):
        with pytest.raises(ValueError):
            replay.snapshot_at(value)


def test_replay_rejects_a_source_changed_after_indexing(recorded_session):
    replay = ReplaySession(recorded_session)
    with recorded_session.open("ab") as handle:
        handle.write(b'{"version":1')

    with pytest.raises(ValueError, match="Session file changed"):
        replay.snapshot_at(0.0)
