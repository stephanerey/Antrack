import threading
import time

import pytest
from PyQt5.QtCore import QObject
from PyQt5.QtWidgets import QApplication

from antrack.core.instruments.scan_measurement import ScanAcquisitionError
from antrack.tracking.scan_results import scan_result_points
from antrack.tracking.scan_session import ScanSession


class DeferredThreadManager:
    def __init__(self):
        self.tasks = []

    def start_thread(self, name, function, config):
        self.tasks.append((name, function, config))

    def run_task(self, index):
        _, function, config = self.tasks[index]
        function(config)


@pytest.fixture
def scan_config():
    return {"strategy": "grid", "span_deg": 1.0, "step_deg": 1.0, "settle_s": 0.0, "integration_s": 0.25}


def test_each_scan_uses_frozen_config_and_retains_evidence(scan_config):
    manager = DeferredThreadManager()
    events = []
    pose = {"position_monotonic_s": 20.0, "az_deg": 0.0, "el_deg": 0.0}
    axis_client = QObject()

    def move(*, point, config):
        events.append("move")
        config["_applied"] = True

    def settle(*, point, config, settle_s):
        events.append("settle")
        assert config["_applied"]
        assert "_scan_settled_monotonic_s" not in config
        return pose

    def measure(config):
        events.append("measure")
        assert config["integration_s"] == 0.25
        assert config["receiver"]["channel"] == 0
        assert config["_scan_axis_client"] is axis_client
        assert config["_scan_pose_evidence"] == pose
        settled = config["_scan_settled_monotonic_s"]
        assert settled <= time.monotonic()
        return {"value": -8.5, "started_monotonic": settled, "fft_windows": 3}

    session = ScanSession(thread_manager=manager, move_to=move, wait_for_settle=settle, measure=measure)
    scan_config["receiver"] = {"channel": 0}
    scan_config["_scan_axis_client"] = axis_client
    session.start(scan_config)
    scan_config["integration_s"] = 5.0
    scan_config["receiver"]["channel"] = 1
    manager.run_task(0)
    sample = session.latest_result["samples"][0]

    assert [point["phase"] for point in session.latest_result["samples"]] == ["main"] * 4 + ["grid_el"] * 3
    assert events == ["move", "settle", "measure"] * 7
    assert sample["value"] == -8.5
    assert sample["pose_evidence"] == pose
    assert sample["iq_evidence"]["fft_windows"] == 3
    assert sample["iq_evidence"]["started_monotonic"] == sample["settled_monotonic_s"]


def test_scan_rejects_measurement_that_started_before_settling(scan_config):
    emitted = []
    states = []

    def measure(config):
        return {"value": -8.5, "started_monotonic": config["_scan_settled_monotonic_s"] - 0.01}

    session = ScanSession(measure=measure)
    session.point_measured.connect(emitted.append)
    session.state_changed.connect(states.append)
    session._run(scan_config)

    assert emitted == []
    assert session.latest_result is None
    assert states == ["error"]
    assert session.latest_failure["code"] == "invalid_measurement"


def test_settle_failure_does_not_start_iq_integration(scan_config):
    measurements = []
    progress = []

    def settle(_az, _el, _settle_s):
        raise TimeoutError("No fresh stable antenna pose")

    session = ScanSession(wait_for_settle=settle, measure=measurements.append)
    session.progress_updated.connect(progress.append)
    session._run(scan_config)

    assert measurements == []
    assert [event["stage"] for event in progress] == ["move", "settle"]
    assert session.latest_result is None
    assert session.latest_failure == {"code": "timeout", "message": "No fresh stable antenna pose"}


def test_scan_retries_each_sdr_read_up_to_three_times_and_finishes_around_a_lost_point(scan_config):
    attempts = {}
    moves = []
    settles = []

    def move(*, point, config):
        moves.append(config["_progress_current"])

    def settle(*, point, config, settle_s):
        index = config["_progress_current"]
        settles.append(index)
        assert ("_scan_retry_not_before_monotonic_s" in config) == (index in attempts)

    def measure(config):
        index = config["_progress_current"]
        attempts[index] = attempts.get(index, 0) + 1
        if index == 2 or index == 1 and attempts[index] < 3:
            raise ScanAcquisitionError("source_timeout", "No IQ data")
        return -80.0 + index

    session = ScanSession(move_to=move, wait_for_settle=settle, measure=measure)
    session._run(scan_config)
    result = session.latest_result

    assert session.latest_failure is None
    assert moves == list(range(1, 8))
    assert attempts == {1: 3, 2: 3, 3: 1, 4: 1, 5: 1, 6: 1, 7: 1}
    assert settles == [1, 1, 1, 2, 2, 2, 3, 4, 5, 6, 7]
    assert result["samples"][0]["attempts"] == 3
    assert result["samples"][1]["point_index"] == 3
    lost, = result["lost_points"]
    assert lost["point_index"] == 2 and lost["value"] is None
    assert lost["failure"] == {"code": "source_timeout", "message": "No IQ data"}
    assert scan_result_points(result)[1] == lost


@pytest.mark.parametrize("strategy", ["grid", "cross", "adaptive", "spiral"])
def test_scan_with_all_iq_points_lost_completes_without_a_peak(scan_config, strategy):
    def measure(_config):
        raise ScanAcquisitionError("overflow", "No usable samples")

    session = ScanSession(measure=measure)
    session._run({**scan_config, "strategy": strategy, "fine_step_deg": 0.2})
    result = session.latest_result

    assert session.latest_failure is None
    assert result["samples"] == [] and result["lost_points"]
    assert all(point["attempts"] == 3 for point in result["lost_points"])
    assert result["peak_estimate"] is None and not result["error_trace"]


def test_rf_change_during_a_read_retry_still_fails_the_scan(scan_config):
    errors = iter(["source_timeout", "stream_changed"])

    def measure(_config):
        raise ScanAcquisitionError(next(errors), "SDR failure")

    session = ScanSession(measure=measure)
    session._run(scan_config)

    assert session.latest_result is None
    assert session.latest_failure["code"] == "stream_changed"


@pytest.mark.parametrize("error_code", ["timeout", "overflow", "gap"])
def test_failed_acquisition_keeps_reason_without_committing_point(scan_config, error_code):
    class AcquisitionFailure(RuntimeError):
        code = error_code

    def measure(_config):
        raise AcquisitionFailure(f"IQ {error_code}")

    emitted = []
    session = ScanSession(measure=measure)
    session.point_measured.connect(emitted.append)
    session._run(scan_config)

    assert emitted == []
    assert session.latest_result is None
    assert session.latest_failure == {"code": error_code, "message": f"IQ {error_code}"}


@pytest.mark.parametrize("second_outcome", ["recover", "pose_stale", "sdr_changed", "stopped"])
def test_scan_retries_stale_pose_once_at_same_point(scan_config, second_outcome):
    class PoseFailure(RuntimeError):
        def __init__(self, code):
            self.code = code
            super().__init__(code)

    steps = []
    points = []
    states = []
    settle_times = []

    def move(*, point, config):
        steps.append(("move", config["_progress_current"]))
        config["_scan_motion_applied_monotonic_s"] = time.monotonic()

    def settle(*, point, config, settle_s):
        index = config["_progress_current"]
        steps.append(("settle", index))
        assert "_scan_settled_monotonic_s" not in config
        assert "_scan_pose_evidence" not in config
        if index == 1 and settle_times:
            assert config["_scan_retry_not_before_monotonic_s"] >= settle_times[0]
        else:
            assert "_scan_retry_not_before_monotonic_s" not in config
        return {"sample_sequence": len(steps), "move": config["_scan_motion_applied_monotonic_s"]}

    def measure(config):
        index = config["_progress_current"]
        steps.append(("measure", index))
        settled = config["_scan_settled_monotonic_s"]
        if index == 1:
            settle_times.append(settled)
            if len(settle_times) == 1:
                if second_outcome == "stopped":
                    session.stop()
                raise PoseFailure("pose_stale")
            if second_outcome != "recover":
                raise PoseFailure(second_outcome)
        return {"value": -8.5, "started_monotonic": settled}

    session = ScanSession(move_to=move, wait_for_settle=settle, measure=measure)
    session.point_measured.connect(points.append)
    session.state_changed.connect(states.append)
    session._run(scan_config)

    first_attempt = [("move", 1), ("settle", 1), ("measure", 1)]
    if second_outcome == "stopped":
        assert steps == first_attempt
        assert points == []
        assert states == ["stopped"]
        assert session.latest_failure is None
        return

    assert steps[:5] == [*first_attempt, ("settle", 1), ("measure", 1)]
    if second_outcome == "recover":
        assert len(points) == 7
        assert states == ["completed"]
        assert points[0]["pose_evidence"]["sample_sequence"] == 4
        assert points[0]["iq_evidence"]["started_monotonic"] == settle_times[1]
    else:
        assert len(steps) == 5
        assert points == []
        assert states == ["error"]
        assert session.latest_failure == {"code": second_outcome, "message": second_outcome}


def test_stop_rejects_completed_events_already_queued_in_qt(scan_config, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    manager = DeferredThreadManager()
    session = ScanSession(thread_manager=manager, measure=lambda config: config["value"])
    points = []
    progress = []
    results = []
    session.point_measured.connect(points.append)
    session.progress_updated.connect(progress.append)
    session.completed.connect(results.append)

    session.start({**scan_config, "value": 1.0})
    worker = threading.Thread(target=manager.run_task, args=(0,), daemon=True)
    worker.start()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert points == []
    assert results == []
    session.stop()
    app.processEvents()

    assert points == []
    assert progress == []
    assert results == []
    assert session.latest_result is None


def test_new_run_accepts_its_own_point_and_rejects_late_old_point(scan_config, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    manager = DeferredThreadManager()
    measuring = threading.Event()
    release_measurement = threading.Event()
    cancelled = []

    def measure(config):
        if config["value"] == 1.0:
            measuring.set()
            release_measurement.wait(timeout=2)
            cancelled.append(config["_scan_cancelled"]())
        return config["value"]

    session = ScanSession(thread_manager=manager, measure=measure)
    points = []
    states = []
    session.point_measured.connect(points.append)
    session.state_changed.connect(states.append)
    session.start({**scan_config, "value": 1.0})
    worker = threading.Thread(target=manager.run_task, args=(0,), daemon=True)
    worker.start()
    try:
        assert measuring.wait(timeout=2)
        session.stop()
        session.start({**scan_config, "value": 2.0})
        manager.run_task(1)
    finally:
        release_measurement.set()
        worker.join(timeout=2)
    app.processEvents()

    assert not worker.is_alive()
    assert cancelled == [True]
    assert manager.tasks[0][0] != manager.tasks[1][0]
    assert [point["value"] for point in points] == [2.0] * 7
    assert points[0]["_scan_run_id"] == session.latest_result["_scan_run_id"]
    assert states == ["running", "stopped", "running", "completed"]
