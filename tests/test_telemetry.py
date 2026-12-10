import errno
import json
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event
from uuid import UUID

import pytest

from antrack.core.telemetry import TelemetryJournal, iter_session


def _reject_nonfinite_json(token):
    raise ValueError(f"Unexpected non-finite JSON literal: {token}")


def test_telemetry_snapshots_and_session_readback(tmp_path):
    journal = TelemetryJournal(tmp_path)
    measured_at = datetime(2026, 12, 8, 12, tzinfo=timezone(timedelta(hours=1)))
    measured_monotonic = time.monotonic()
    original = {"target": "Moon", "axes": [{"az_deg": 103.5}]}
    try:
        event = journal.publish(
            "position", "encoder", original,
            measured_at=measured_at, measured_monotonic=measured_monotonic,
        )
        assert event.sequence == 1
        assert event.version == 1
        assert UUID(event.session_id)
        assert event.kind == "position"
        assert event.source == "encoder"
        assert event.valid is True
        assert measured_monotonic <= event.received_monotonic <= time.monotonic()
        assert event.received_at.utcoffset() == timedelta(0)
        assert event.measured_at == measured_at
        assert event.measured_at.utcoffset() == timedelta(0)
        assert event.measured_monotonic == measured_monotonic

        original["axes"][0]["az_deg"] = -1.0
        event.payload["axes"][0]["az_deg"] = -2.0
        snapshot = journal.latest("position")
        assert snapshot.payload["axes"][0]["az_deg"] == 103.5
        snapshot.payload["axes"][0]["az_deg"] = -3.0
        expected = journal.latest("position")
        assert expected.payload["axes"][0]["az_deg"] == 103.5
        assert journal.latest("unknown") is None
    finally:
        assert journal.close()

    assert journal.status().closed
    assert journal.path.suffix == ".jsonl"
    assert list(iter_session(journal.path)) == [expected]


def test_telemetry_writes_strict_json_and_keeps_provenance_on_invalid_measurement(tmp_path):
    journal = TelemetryJournal(tmp_path)
    try:
        event = journal.publish(
            "rf_level", "sdr", {"db": math.nan, "examples": [math.inf, -math.inf, object()]}, valid=False,
        )
        assert event.payload == {"db": None, "examples": [None, None, None]}
    finally:
        assert journal.close()

    record = json.loads(journal.path.read_text(encoding="utf-8"), parse_constant=_reject_nonfinite_json)
    assert record["source"] == "sdr"
    assert record["valid"] is False
    assert record["measured_at"] is None
    assert record["measured_monotonic"] is None
    assert list(iter_session(journal.path)) == [event]


def test_telemetry_replay_accepts_truncated_tail_and_rejects_invalid_records(tmp_path):
    journal = TelemetryJournal(tmp_path)
    try:
        event = journal.publish("position", "encoder", {"az_deg": 1})
    finally:
        assert journal.close()

    good_line = journal.path.read_text(encoding="utf-8")
    damaged = tmp_path / "damaged.jsonl"
    damaged.write_text(good_line + '{"version":', encoding="utf-8")
    assert list(iter_session(damaged)) == [event]

    unsupported_version = json.loads(good_line)
    unsupported_version["version"] = 100
    nonfinite_record = json.loads(good_line)
    nonfinite_record["payload"]["az_deg"] = math.nan
    overflow_record = json.dumps(json.loads(good_line)).replace('"az_deg": 1', '"az_deg": 1e99999')
    for content in (
        good_line + good_line,
        json.dumps(unsupported_version) + "\n",
        json.dumps(nonfinite_record) + "\n",
        overflow_record + "\n",
    ):
        damaged.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError):
            list(iter_session(damaged))


def test_telemetry_sequences_concurrent_producers_in_publication_order(tmp_path):
    journal = TelemetryJournal(tmp_path, capacity=32)
    ready = Barrier(2, timeout=2.0)

    def publish_series(source):
        ready.wait()
        return [journal.publish("position", source, {"sample": sample}) for sample in range(10)]

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            left = executor.submit(publish_series, "az_encoder")
            right = executor.submit(publish_series, "el_encoder")
            published = sorted(left.result() + right.result(), key=lambda event: event.sequence)
        assert [event.sequence for event in published] == list(range(1, 21))
        times = [event.received_monotonic for event in published]
        assert times == sorted(times)
        assert journal.latest("position") == published[-1]
    finally:
        assert journal.close()

    assert list(iter_session(journal.path)) == published
    assert journal.status().dropped_events == 0


def _wrap_journal_writes(monkeypatch, directory, wrap_write):
    open_file = Path.open

    class FileWrapper:
        def __init__(self, handle):
            self.handle = handle

        def write(self, data):
            return wrap_write(self.handle.write, data)

        def __getattr__(self, name):
            return getattr(self.handle, name)

    @contextmanager
    def wrapped(handle):
        with handle:
            yield FileWrapper(handle)

    def open_for_test(path, mode="r", *args, **kwargs):
        handle = open_file(path, mode, *args, **kwargs)
        if path.parent == directory and path.suffix == ".jsonl" and mode == "x":
            return wrapped(handle)
        return handle

    monkeypatch.setattr(Path, "open", open_for_test)


def test_telemetry_bounds_pending_writes_and_close_when_disk_is_slow(tmp_path, monkeypatch):
    write_started = Event()
    release_write = Event()

    def wait_before_write(write, data):
        write_started.set()
        if not release_write.wait(5.0):
            raise OSError("Test writer was not released")
        return write(data)

    _wrap_journal_writes(monkeypatch, tmp_path, wait_before_write)
    journal = TelemetryJournal(tmp_path, capacity=2)
    try:
        journal.publish("position", "encoder", {"az_deg": 1})
        assert write_started.wait(2.0)
        for az_deg in range(2, 6):
            journal.publish("position", "encoder", {"az_deg": az_deg})
        assert journal.latest("position").payload == {"az_deg": 5}
        status = journal.status()
        assert status.pending_events == 2
        assert status.dropped_events == 2
        assert journal.close(timeout=0.0) is False
        assert journal.publish("position", "encoder", {"az_deg": 6}) is None
    finally:
        release_write.set()
        assert journal.close(timeout=2.0)

    assert [event.sequence for event in iter_session(journal.path)] == [1, 4, 5]


def test_telemetry_keeps_latest_value_after_disk_failure(tmp_path, monkeypatch):
    failure_logged = Event()

    class FailureHandler(logging.Handler):
        def emit(self, record):
            if "Simulated disk full" in record.getMessage():
                failure_logged.set()

    logger = logging.Logger("telemetry-test")
    logger.addHandler(FailureHandler())

    def fail_write(_write, _data):
        raise OSError(errno.ENOSPC, "Simulated disk full")

    _wrap_journal_writes(monkeypatch, tmp_path, fail_write)
    journal = TelemetryJournal(tmp_path, logger=logger)
    try:
        journal.publish("position", "encoder", {"az_deg": 1})
        assert failure_logged.wait(2.0)
        newest = journal.publish("position", "encoder", {"az_deg": 2})
        assert journal.latest("position") == newest
        assert newest.sequence == 2
    finally:
        assert journal.close()

    status = journal.status()
    assert "Simulated disk full" in status.disk_error
    assert status.dropped_events == 2
    assert status.pending_events == 0
def test_recent_events_are_bounded_detached_and_ordered(tmp_path, monkeypatch):
    clock = iter((10.0, 11.0, 12.0))
    monkeypatch.setattr("antrack.core.telemetry.monotonic", lambda: next(clock))
    journal = TelemetryJournal(tmp_path, history_capacity=2)
    try:
        journal.publish("session", "test", {"state": "opened"})
        journal.publish("antenna", "test", {"position": [1.0, 2.0]})
        journal.publish("tracking", "test", {"state": "tracking"})
        second, third = journal.recent_events()
        assert (second.sequence, third.sequence) == (2, 3)
        second.payload["position"][0] = 100.0
        assert journal.latest("antenna").payload["position"] == [1.0, 2.0]
        assert journal.recent_events()[0].payload["position"] == [1.0, 2.0]
        assert [event.sequence for event in journal.recent_events(duration_s=0)] == [3]
    finally:
        journal.close()
