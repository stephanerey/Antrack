from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic

from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from antrack.core.telemetry import TelemetryJournal
from antrack.gui.motion_diagnostics_ui import MotionDiagnosticsPage


def _wait_for(predicate, milliseconds: int = 4000) -> None:
    for _ in range(milliseconds // 15):
        if predicate():
            return
        QTest.qWait(15)
    assert predicate()


def _write_archive(path: Path) -> Path:
    records = []
    start = datetime(2026, 12, 9, 13, tzinfo=UTC)

    def append(t, kind, payload, *, measured=False):
        record = {
            "version": 1,
            "session_id": "motion-diagnostics-ui",
            "sequence": len(records) + 1,
            "received_at": (start + timedelta(seconds=t)).isoformat(),
            "received_monotonic": 50.0 + t,
            "measured_at": None,
            "measured_monotonic": 50.0 + t if measured else None,
            "kind": kind,
            "source": "manual" if kind == "motion_command" else "axis_driver",
            "payload": payload,
            "valid": True,
        }
        records.append(record)

    append(0.0, "session", {"state": "opened"})
    for second in range(61):
        append(second, "antenna", {
            "az": 34.0 + 0.2 * second, "el": 18.0 + 0.1 * second,
            "position_sample_monotonic": 50.0 + second, "position_sample_sequence": second + 1,
            "position_poll_interval_s": 1.0,
        }, measured=True)
        append(second, "tracking", {
            "state": "tracking", "az_set_deg": 35.0 + 0.2 * second, "el_set_deg": 18.0,
            "az_error_deg": -1.0, "el_error_deg": 0.1 * second, "antenna_sequence": len(records),
        })
        if second in (4, 48):
            append(second, "motion_command", {"command": "goto", "axis": "az", "az_set_deg": 35.0, "requested_speed": 60})
    append(60.0, "session", {"state": "closed"})
    path.write_text("".join(f"{json.dumps(event)}\n" for event in records), encoding="utf-8")
    return path


def test_motion_page_live_and_seekable_archive_share_the_same_read_only_charts(tmp_path):
    app = QApplication.instance() or QApplication([])
    journal = TelemetryJournal(tmp_path / "live")
    journal.publish("session", "antrack", {"state": "opened"})
    capture_time = monotonic()
    journal.publish(
        "antenna", "axis_driver", {"az": 22.0, "el": 12.0, "position_sample_monotonic": capture_time},
        measured_monotonic=capture_time,
    )
    path = _write_archive(tmp_path / "archive.jsonl")
    original = path.read_bytes()
    page = MotionDiagnosticsPage(journal=journal, sessions_directory=tmp_path)
    page.resize(940, 650)
    page.show()
    try:
        _wait_for(lambda: page.source_label.text() == "Live journal")
        _, angles = page._curves["position_deg"].getData()
        assert list(angles) == [22.0]
        page.open_session(journal.path)
        assert page.source_label.text() == "Use Live for the active recording."

        page.open_session(path)
        _wait_for(lambda: page.play_button.isEnabled() and page._view is not None)
        assert page._view.interval == (0.0, 30.0)
        assert page.commands_table.rowCount() == 1
        assert page.commands_table.item(0, 2).text() == "goto"
        assert page.position_plot.getViewBox().viewRange()[0] == [0.0, 30.0]
        assert page._curves["rate_deg_s"].isVisible()
        page.rate_mode_combo.setCurrentText("Drive setting")
        _, settings = page._curves["speed_setting"].getData()
        assert list(settings) == [60.0]
        assert not page._curves["rate_deg_s"].isVisible()
        page.rate_mode_combo.setCurrentIndex(0)

        page.play_slider.setValue(round(48 / 60 * page.play_slider.maximum()))
        _wait_for(lambda: page._view.interval == (30.0, 60.0))
        assert page.commands_table.item(0, 0).text() == "48.00"
        assert all(abs(cursor.value() - 48.0) < 0.01 for cursor in page._cursors)
        page.axis_combo.setCurrentText("EL")
        assert page.commands_table.rowCount() == 0
        _, elevation = page._curves["position_deg"].getData()
        assert 21.0 in elevation

        page.pages.setCurrentIndex(1)
        page.analyze_pointing_button.click()
        _wait_for(lambda: page.analyze_pointing_button.isEnabled())
        assert "0/0 scans usable" in page.pointing_status.text()
        assert page.pointing_table.rowCount() > 0

        page.use_live()
        page.pages.setCurrentIndex(0)
        page.axis_combo.setCurrentText("AZ")
        _wait_for(lambda: page.source_label.text() == "Live journal")
        assert not page.playback_controls.isVisible()
        assert page._view.archive is None
        assert path.read_bytes() == original
        assert journal.latest("motion_command") is None
    finally:
        page.close_diagnostics()
        page.close()
        journal.close()
