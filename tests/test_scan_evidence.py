import csv
import json
from threading import Event
from types import SimpleNamespace

import pytest

from antrack.core.instruments.iq_sources import SOAPY_READ_CLOCK, UDP_RECEIVE_CLOCK
from antrack.gui import scan_ui
from antrack.tracking.scan_evidence import point_approach, scan_point_record, scan_result_record, write_solar_result
from antrack.tracking.scan_results import scan_result_points


def _solar_sample():
    return {
        "az": 1.0, "el": 35.0, "value": -50.0, "phase": "main", "timestamp": 1_800_000_000.0,
        "settled_monotonic_s": 102.0,
        "iq_evidence": {
            "started_monotonic": 102.01, "ended_monotonic": 102.25,
            "fft_windows": 3, "sample_count": 3072, "time_source": "simulation_monotonic",
            "last_pose": {
                "az_deg": 1.01, "el_deg": 35.01, "sample_monotonic_s": 102.3,
                "theoretical_az_deg": 0.0, "theoretical_el_deg": 35.0,
            },
            "approach": {"az": 1, "el": -1, "basis": "net_mechanical_position_change"},
        },
    }


def test_scan_evidence_uses_timed_capture_and_real_readback():
    sample = _solar_sample()
    point = scan_point_record(sample, scan_id="sun", index=1, metric="band_power", unit="dBFS")
    assert point["point_id"] == "sun:1"
    assert point["actual_az_deg"] == 1.01
    assert point["actual_el_deg"] == 35.01
    assert point["integration_ended_monotonic_s"] == 102.25
    assert point["qualified_iq"]
    assert point["valid_iq_samples"] == 3072
    assert (point["approach_az"], point["approach_el"]) == (1, -1)

    sample["iq_evidence"]["last_pose"]["sample_monotonic_s"] = 102.2
    point = scan_point_record(sample, scan_id="sun", index=1, metric="band_power", unit="dBFS")
    assert not point["qualified_iq"]
    assert point["valid_iq_samples"] is None


@pytest.mark.parametrize("source", [UDP_RECEIVE_CLOCK, SOAPY_READ_CLOCK])
def test_live_scan_timing_is_preserved_without_qualifying_capture(source):
    sample = _solar_sample()
    sample["iq_evidence"]["time_source"] = source
    point = scan_point_record(sample, scan_id="sun", index=1, metric="band_power", unit="dBFS")
    summary = scan_result_record(
        {"samples": [sample]}, scan_id="sun", context={}, metric="band_power", unit="dBFS",
    )
    for record in (point, summary):
        assert record["iq_time_source"] == source
        assert not record["qualified_iq"]
        assert record["valid_iq_samples"] is None
    assert point["time_basis"] != "iq_capture_monotonic"
    row = scan_ui.ScanUiMixin._scan_sample_csv_row(
        sample, config={}, session_id="s", scan_id=1, sample_index=1,
    )
    assert row["iq_time_source"] == source


def test_point_approach_handles_azimuth_wrap_and_unknown_direction():
    before = {"mechanical_az_deg": 359.0, "mechanical_el_deg": 35.3, "sample_monotonic_s": 10.0}
    after = {"mechanical_az_deg": 1.0, "mechanical_el_deg": 35.0}
    result = point_approach(before, after, az_tolerance=0.05, el_tolerance=0.05)
    assert (result["az"], result["el"], result["delta_az_deg"]) == (1, -1, 2.0)
    assert point_approach(after, after, az_tolerance=0.05, el_tolerance=0.05)["az"] is None
    assert not point_approach(None, after, az_tolerance=0.05, el_tolerance=0.05)


def test_lost_scan_point_is_exported_without_a_power_value(tmp_path):
    measured = dict(_solar_sample(), point_index=2)
    lost = {"az": 0.0, "el": 35.0, "value": None, "point_index": 1, "status": "lost", "attempts": 3,
            "failure": {"code": "source_timeout", "message": "No samples"}}
    result = {"samples": [measured], "lost_points": [lost]}
    summary = scan_result_record(result, scan_id="sun", context={}, metric="band_power", unit="dBFS")

    assert summary["sample_count"] == summary["lost_count"] == 1
    assert not summary["qualified_iq"]
    path = write_solar_result(tmp_path / "points.json", summary, scan_result_points(result))
    points = json.loads(path.read_text(encoding="utf-8"))["samples"]
    assert points[0]["value"] is None and points[0]["failure"] == lost["failure"]
    assert points[1]["value"] == measured["value"]

    path = scan_ui.ScanUiMixin._write_completed_scan_csv(result, tmp_path / "points.csv", scan_id=1)
    with path.open(encoding="utf-8", newline="") as handle:
        missing_row, measured_row = list(csv.DictReader(handle))
    assert (missing_row["status"], missing_row["value"], missing_row["attempts"]) == ("lost", "", "3")
    assert measured_row["value"] == str(measured["value"])


def test_solar_save_exports_frozen_target_and_point_evidence(tmp_path, monkeypatch):
    result = {
        "strategy": "grid",
        "config": {"center_mode": "tracking_relative"},
        "samples": [_solar_sample()],
        "peak_estimate": {"theoretical_az": 1.0, "fit_quality": {"status": "accepted", "rmse_db": 0.1}},
        "solar_beam": {"status": "accepted", "beam_major_deg": 0.85, "beam_minor_deg": 0.60},
    }
    summary = scan_result_record(
        result, scan_id="sun", context={"target_name": "Sun", "target_type": "Solar System"},
        metric="band_power", unit="dBFS",
    )
    result["evidence"] = summary
    destination = tmp_path / "solar.json"
    saved = Event()
    responses = []
    ui = scan_ui.ScanUiMixin()
    ui._scan_last_completed_result = result
    ui._scan_orbit_scan_count = 1
    ui._selected_target_name = "Moon"
    ui.scan_save_button = SimpleNamespace(setEnabled=lambda _enabled: None)
    ui.status_bar = SimpleNamespace(showMessage=lambda *_args: None)

    def on_save(path, error):
        responses.append((path, error))
        saved.set()

    ui._scan_save_bridge = SimpleNamespace(save_finished=SimpleNamespace(emit=on_save))
    monkeypatch.setattr(scan_ui, "get_logs_dir", lambda: tmp_path)

    def select_solar(_window, _title, default, filters):
        assert "Sun" in default
        assert "Solar calibration result (*.json)" in filters
        return str(destination), "Solar calibration result (*.json)"

    monkeypatch.setattr(scan_ui.QFileDialog, "getSaveFileName", select_solar)
    ui._save_last_completed_scan()
    assert saved.wait(2)
    assert responses == [(str(destination), "")]
    export = json.loads(destination.read_text(encoding="utf-8"))
    assert export["kind"] == "solar_calibration"
    assert export["result"]["target_name"] == "Sun"
    assert export["result"]["qualified_iq"] is True
    assert export["result"]["valid_iq_samples"] == 3072
    assert export["samples"][0]["point_id"] == "sun:1"
    assert export["samples"][0]["theoretical_az_deg"] == 0.0
    assert export["samples"][0]["theoretical_el_deg"] == 35.0
    assert export["result"]["solar_beam"] == result["solar_beam"]
    with pytest.raises(FileExistsError):
        write_solar_result(destination, summary, result["samples"])
