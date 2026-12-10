import csv
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
import time

from antrack.core.time_history import TimeHistory, TimeHistoryEntry
from antrack.core.time_protocols import TimeProtocol, TimeQueryError, TimeSample
from antrack.core.time_sync import TimeServer, TimeSyncController, TimeSyncOptions
from antrack.core.windows_time import ClockCorrection, ClockCorrectionError


class TestClock:
    __test__ = False

    def __init__(self):
        self.tick = 100.0
        self.wall = datetime(2026, 1, 8, 12, tzinfo=UTC)
        self.corrections = []

    def advance(self, seconds):
        self.tick += seconds
        self.wall += timedelta(seconds=seconds)

    def sample(self, host, protocol, offset=0.3, rtt=0.040, uncertainty=0.020):
        return TimeSample(host, TimeProtocol.parse(protocol), self.wall, offset, rtt, uncertainty, 2, self.tick)

    def correct(self, offset):
        self.corrections.append(offset)
        self.wall += timedelta(seconds=offset)
        return ClockCorrection(offset, offset, self.wall)


def _controller(history, clock, measure, guard=lambda: None, apply_correction=None):
    return TimeSyncController(
        history,
        correction_allowed=guard,
        apply_correction=apply_correction or clock.correct,
        measure=measure,
        monotonic_clock=lambda: clock.tick,
        wall_clock=lambda: clock.wall,
    )


def _finish(controller):
    deadline = time.monotonic() + 2
    while controller.busy and time.monotonic() < deadline:
        controller.tick()
        time.sleep(0.001)
    assert not controller.busy
    return controller.latest


def test_read_only_selection_picks_lowest_uncertainty_and_skips_disabled_server(tmp_path):
    history = TimeHistory(tmp_path / "time.sqlite")
    clock = TestClock()
    calls = []

    def measure(host, protocol, **kwargs):
        calls.append(host)
        if host == "seconds.example":
            return clock.sample(host, protocol, rtt=0.010, uncertainty=1.0)
        return clock.sample(host, protocol)

    controller = _controller(history, clock, measure)
    options = TimeSyncOptions(
        (
            TimeServer("seconds.example", "http"),
            TimeServer("disabled.example", enabled=False),
            TimeServer("sntp.example"),
        ), enabled=True, schedule="periodic",
    )
    try:
        controller.configure(options)
        controller.tick()
        result = _finish(controller)
        assert result.status == "measured"
        assert result.server.address == "sntp.example"
        assert result.sample.offset_s == 0.3
        assert calls == ["seconds.example", "sntp.example"]
        assert not clock.corrections
        assert controller.next_run_monotonic == clock.tick + options.interval_s
        assert history.query().result(timeout=2)[0].offset_s == 0.3
        assert not controller.request(correct=True)
    finally:
        controller.close()
        history.close()


def test_manual_sync_gates_threshold_activity_rights_and_then_applies_signed_offset(tmp_path):
    history = TimeHistory(tmp_path / "time.sqlite")
    clock = TestClock()
    guards = iter(("Scan in progress", None, None))
    offsets = iter((12.0, 0.3, 0.3, -0.3))
    calls = []

    def apply(offset):
        calls.append(offset)
        if len(calls) == 1:
            raise ClockCorrectionError("access_denied", "Windows denied access.")
        return clock.correct(offset)

    controller = _controller(
        history, clock, lambda host, protocol, **_: clock.sample(host, protocol, offset=next(offsets)),
        lambda: next(guards), apply,
    )
    try:
        controller.configure(TimeSyncOptions(
            (TimeServer("sntp.example"),), enabled=True, mode="manual", maximum_correction_s=10,
        ))
        assert controller.request(correct=True)
        assert _finish(controller).code == "offset_limit"
        assert controller.request(correct=True)
        assert _finish(controller).status == "deferred"
        assert controller.request(correct=True)
        assert _finish(controller).code == "access_denied"
        assert controller.request(correct=True)
        result = _finish(controller)
        assert result.status == "synchronized"
        assert result.correction.applied_offset_s == -0.3
        assert calls == [0.3, -0.3]
        assert clock.corrections == [-0.3]
        assert [entry.status for entry in history.query().result(timeout=2)] == [
            "synchronized", "refused", "deferred", "refused",
        ]
    finally:
        controller.close()
        history.close()


def test_disabling_discards_unfinished_query_even_after_reenable(tmp_path):
    history = TimeHistory(tmp_path / "time.sqlite")
    clock = TestClock()
    started, released = Event(), Event()

    def measure(host, protocol, **kwargs):
        started.set()
        assert released.wait(2)
        return clock.sample(host, protocol)

    controller = _controller(history, clock, measure)
    options = TimeSyncOptions((TimeServer("sntp.example"),), enabled=True, mode="manual")
    try:
        controller.configure(options)
        assert controller.request(correct=True)
        assert started.wait(2)
        detached = controller._job.future
        controller.stop()
        assert not controller.busy
        assert not controller.request(correct=True)
        controller.configure(options)
        released.set()
        detached.result(timeout=2)
        controller.tick()
        assert controller.latest is None
        assert not clock.corrections
        assert not history.query().result(timeout=2)
    finally:
        released.set()
        controller.close()
        history.close()


def test_automatic_once_waits_for_network_rate_limit_and_busy_guard(tmp_path):
    history = TimeHistory(tmp_path / "time.sqlite")
    clock = TestClock()
    reasons = iter(("Tracking active", None))
    calls = []

    def measure(host, protocol, **kwargs):
        calls.append(host)
        if len(calls) == 1:
            raise TimeQueryError("timeout", "Network unavailable.")
        if len(calls) == 2:
            raise TimeQueryError("kod", "Server requested slow polling.", retry_after_s=64)
        return clock.sample(host, protocol, offset=0.2)

    controller = _controller(history, clock, measure, lambda: next(reasons))
    options = TimeSyncOptions((TimeServer("sntp.example"),), enabled=True, mode="automatic", schedule="once")
    try:
        controller.configure(options)
        controller.tick()
        assert _finish(controller).code == "timeout"
        assert controller.next_run_monotonic == clock.tick + options.network_check_s
        clock.advance(options.network_check_s)
        controller.tick()
        assert _finish(controller).code == "kod"
        assert controller.next_run_monotonic == clock.tick + 64
        assert controller.request(server=options.servers[0], test_only=True)
        assert _finish(controller).code == "kod"
        assert len(calls) == 2
        clock.advance(64)
        controller.tick()
        assert _finish(controller).status == "deferred"
        assert not clock.corrections
        clock.advance(options.network_check_s)
        controller.tick()
        assert _finish(controller).status == "synchronized"
        assert clock.corrections == [0.2]
        assert controller.next_run_monotonic is None
        clock.advance(options.interval_s)
        controller.tick()
        assert not controller.busy
    finally:
        controller.close()
        history.close()


def test_host_clock_step_between_measurement_and_tick_disarms_correction(tmp_path):
    history = TimeHistory(tmp_path / "time.sqlite")
    clock = TestClock()
    sample = clock.sample("sntp.example", "sntp")
    controller = _controller(history, clock, lambda *_, **__: sample)
    try:
        controller.configure(TimeSyncOptions((TimeServer(sample.host),), enabled=True, mode="manual"))
        assert controller.request(correct=True)
        clock.advance(0.1)
        clock.wall += timedelta(seconds=0.2)
        assert _finish(controller).code == "stale_sample"
        assert not clock.corrections
        assert history.query().result(timeout=2)[0].code == "stale_sample"
    finally:
        controller.close()
        history.close()


def test_time_history_retention_filter_pagination_export_and_clear(tmp_path):
    history = TimeHistory(tmp_path / "time.sqlite", capacity=2)
    clock = TestClock()
    entry = TimeHistoryEntry(clock.wall, "sntp.example", "sntp", "measured", offset_s=-0.05)
    try:
        history.record(entry).result(timeout=2)
        clock.advance(1)
        recent = replace(entry, recorded_at=clock.wall, offset_s=0.05)
        history.record(recent).result(timeout=2)
        clock.advance(1)
        latest = replace(entry, recorded_at=clock.wall, offset_s=0.1)
        history.record(latest).result(timeout=2)
        assert history.query().result(timeout=2) == [latest, recent]
        assert history.query(limit=1, offset=1).result(timeout=2) == [recent]
        assert history.query(since=latest.recorded_at).result(timeout=2) == [latest]
        path = history.export_csv(tmp_path / "time.csv").result(timeout=2)
        with path.open(encoding="utf-8", newline="") as handle:
            assert [row["offset_s"] for row in csv.DictReader(handle)] == ["0.05", "0.1"]
        history.clear().result(timeout=2)
        assert history.query().result(timeout=2) == []
    finally:
        history.close()
