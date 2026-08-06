from antrack.threading_utils.thread_manager import TaskStatus, ThreadManager


def test_thread_manager_records_completion():
    tm = ThreadManager()

    record = tm._ensure_task("TestTask", description="work")
    record.status = TaskStatus.RUNNING
    record.started_at = 100.0

    tm._cleanup_thread("TestTask")

    diag = tm.get_diagnostics()["TestTask"]
    assert diag["status"] == TaskStatus.FINISHED
    assert diag["started_at"] is not None


def test_thread_manager_records_error():
    tm = ThreadManager()

    record = tm._ensure_task("BoomTask", description="boom")
    record.status = TaskStatus.RUNNING
    record.started_at = 200.0

    class DummyWorker:
        last_traceback = "traceback"

    tm.workers["BoomTask"] = DummyWorker()
    tm._record_error("BoomTask", "boom")
    tm._cleanup_thread("BoomTask")

    diag = tm.get_diagnostics()["BoomTask"]
    assert diag["status"] == TaskStatus.FAILED
    assert "boom" in (diag["last_error"] or "")
    assert diag["last_traceback"]


def test_stale_thread_cleanup_does_not_remove_replacement_thread():
    tm = ThreadManager()
    old_thread = object()
    replacement_thread = object()
    replacement_worker = object()
    tm.threads["CalibrationPassTrack"] = replacement_thread
    tm.workers["CalibrationPassTrack"] = replacement_worker
    record = tm._ensure_task("CalibrationPassTrack", description="replacement")
    record.status = TaskStatus.RUNNING

    tm._cleanup_thread("CalibrationPassTrack", old_thread)

    assert tm.threads["CalibrationPassTrack"] is replacement_thread
    assert tm.workers["CalibrationPassTrack"] is replacement_worker
    assert tm.get_diagnostics()["CalibrationPassTrack"]["status"] == TaskStatus.RUNNING


def test_thread_manager_can_submit_coro_without_waiting_for_result():
    tm = ThreadManager()

    async def answer():
        return 42

    future = tm.submit_coro("TestAsyncLoop", answer)

    assert future.result(timeout=1.0) == 42
    tm.stop_thread("TestAsyncLoop")
