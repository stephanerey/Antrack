from dataclasses import replace
from types import SimpleNamespace

from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QFileDialog

from antrack.core.instruments.iq_timing import BlockTiming, TimingRow, TimingStatus, write_timing_csv
from antrack.gui.instruments.iq_timing_ui import IQTimingDialog, RFStepDialog


def _trace() -> tuple[TimingRow, ...]:
    rows = []
    for index in range(40):
        receive_ns = 8_000_000_000 + index * 1_000_000
        rows.append(TimingRow(
            source="soapy", generation=4, event="iq",
            read_started_monotonic_ns=receive_ns - 100_000, read_completed_monotonic_ns=receive_ns + 10_000,
            sample_rate_hz=32_000.0, center_frequency_hz=1_296_000_000.0,
            average_power_dbfs=-30.0 if index < 20 else -20.0,
            stream_id=None, epoch=None, sequence=None, rf_revision=None,
            replay=False, discontinuity=False, change_reason=None,
            block=BlockTiming(sample_count=32, first_sample_index=index * 32,
                              received_monotonic_ns=receive_ns, timestamp_ns=index * 1_000_000,
                              clock_domain="soapy_driver", hardware_timestamp=None, driver_flags=4),
        ))
    return tuple(rows)


def _wait_for(predicate) -> None:
    for _ in range(300):
        if predicate():
            return
        QTest.qWait(10)
    assert predicate()


def test_analyze_current_trace_then_compare_receiver_offset():
    app = QApplication.instance() or QApplication([])
    dialog = RFStepDialog(_trace())
    dialog.show()
    try:
        _wait_for(lambda: dialog.analysis_status.text().startswith("RF step detected"))
        assert dialog._values["power"].text() == "-30.00 / -20.00 dBFS (+10.00 dB)"
        assert dialog._values["offset"].text() == "Add a reference to measure the observed delay."
        assert dialog._values["source_stamp"].text() == "20000000 ns · soapy_driver"
        assert dialog._detected_line.isVisible()
        assert not dialog._reference_line.isVisible()

        dialog.reference.setText("8017500000")
        dialog.analyze_button.click()
        _wait_for(lambda: dialog._reference_line.isVisible())
        assert dialog._values["offset"].text() == "+2.500 ms from 8017500000 ns"

        dialog.reference.setText("7999999999")
        dialog.analyze_button.click()
        _wait_for(dialog.analyze_button.isEnabled)
        assert dialog._values["offset"].text() == "—"
        assert "reference" in dialog.analysis_status.text().lower()
    finally:
        dialog.close()
        app.processEvents()


def test_open_csv_displays_analysis_failure_without_inventing_an_offset(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    trace_file = tmp_path / "replay-trace.csv"
    write_timing_csv(trace_file, tuple(replace(row, replay=True) for row in _trace()))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(trace_file), "CSV"))
    dialog = RFStepDialog(())
    dialog.show()
    try:
        assert not dialog.current_button.isEnabled()
        assert not dialog.analyze_button.isEnabled()
        dialog.open_button.click()
        _wait_for(dialog.analyze_button.isEnabled)
        assert dialog.trace_source.text() == "replay-trace.csv · 40 rows"
        assert "replay" in dialog.analysis_status.text().lower()
        assert dialog._values["offset"].text() == "—"
        assert not dialog._detected_line.isVisible()
    finally:
        dialog.close()
        app.processEvents()


def test_iq_timing_passes_only_the_completed_trace_to_analysis(monkeypatch):
    app = QApplication.instance() or QApplication([])
    trace = _trace()
    recorder = SimpleNamespace(
        active=True, rows=lambda: trace,
        status=lambda: TimingStatus(recorder.active, len(trace), "recording" if recorder.active else "complete", trace[-1]),
    )
    timing_dialog = IQTimingDialog(SimpleNamespace(iq_timing=recorder, running=True))
    presented = []

    def inspect_analysis(dialog):
        _wait_for(lambda: dialog.analysis_status.text().startswith("RF step detected"))
        presented.append(dialog._rows)

    monkeypatch.setattr(RFStepDialog, "exec_", inspect_analysis)
    timing_dialog.show()
    try:
        assert not timing_dialog.step_button.isEnabled()
        recorder.active = False
        _wait_for(timing_dialog.step_button.isEnabled)
        timing_dialog.step_button.click()
        assert presented == [trace]
    finally:
        timing_dialog.close()
        app.processEvents()
