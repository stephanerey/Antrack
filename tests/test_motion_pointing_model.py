from datetime import UTC, datetime, timedelta
import math

import pytest

from antrack.core.telemetry import TelemetryEvent
from antrack.tracking.motion_pointing_model import analyze_pointing


EPOCH = datetime(2026, 12, 9, tzinfo=UTC)


def _scan(index, az, el, delta_az, delta_el, *, session="capture", target="RF calibrator", **overrides):
    return TelemetryEvent(
        version=1,
        sequence=index,
        session_id=session,
        received_at=EPOCH + timedelta(seconds=index),
        received_monotonic=float(index),
        measured_at=None,
        measured_monotonic=None,
        kind="scan_result",
        source="scan",
        payload={
            "scan_id": f"scan-{index}",
            "target_name": target,
            "center_mode": "tracking_relative",
            "pointing_context": "same mount and site",
            "rf_frequency_hz": 1_296_000_000,
            "qualified_iq": True,
            "iq_time_source": "verified_capture",
            "valid_iq_samples": 81_920,
            "sample_count": 12,
            "peak": {
                "theoretical_az": az,
                "theoretical_el": el,
                "az_error_deg": delta_az,
                "el_error_deg": delta_el,
                "fit_quality": {"status": "accepted"},
            },
            **overrides,
        },
        valid=True,
    )


def _correction(az_deg, el_deg):
    az = math.radians(az_deg)
    el = math.radians(el_deg)
    az_zero, el_zero, collimation, non_orthogonality, north, east, flexure = (
        0.17, -0.12, 0.08, 0.18, 0.10, -0.06, -0.24,
    )
    az_offset = (
        az_zero + collimation / math.cos(el)
        + (non_orthogonality + north * math.sin(az) - east * math.cos(az)) * math.tan(el)
    )
    el_offset = el_zero + north * math.cos(az) + east * math.sin(az) + flexure * math.cos(el)
    return az_offset, el_offset


def test_model_recovers_signed_geometric_terms_from_independent_sky_positions():
    positions = [(az, el) for az in range(5, 360, 45) for el in (10, 25, 40, 55, 75)]
    observations = [_scan(i, az, el, *_correction(az, el)) for i, (az, el) in enumerate(positions, 1)]
    report = analyze_pointing(iter(observations))
    estimates = [row for row in report.rows if row.status == "Exploratory"]
    assert [row.value for row in estimates] == pytest.approx([0.17, -0.12, 0.08, 0.18, 0.10, -0.06, -0.24])
    assert report.fit_rmse_deg < 1e-10
    assert report.azimuth_coverage_deg == 315.0
    assert report.elevation_coverage_deg == 65.0


def test_geometry_with_two_elevations_does_not_distinguish_correlated_terms():
    positions = [(az, el) for az in range(5, 360, 45) for el in (10, 75)]
    report = analyze_pointing(_scan(i, az, el, *_correction(az, el)) for i, (az, el) in enumerate(positions, 1))
    assert report.eligible_scan_count == 16
    assert report.rows[0].value is None
    assert "does not separate" in report.rows[0].detail
    assert report.preview is None


def test_correction_preview_predicts_each_sample_without_its_azimuth_sector():
    positions = [(az, el) for az in range(5, 360, 45) for el in (10, 25, 40, 55, 75)]
    observations = []
    for index, (az, el) in enumerate(positions, 1):
        delta_az, delta_el = _correction(az, el)
        # A bias local to the first quadrant must not influence its own prediction.
        sector_bias = 0.04 if az < 90 else 0.0
        observations.append(_scan(index, az, el, delta_az, delta_el + sector_bias, session="scan-series"))

    report = analyze_pointing(observations)
    preview = report.preview
    assert preview is not None
    assert preview.pointing_context == "same mount and site"
    assert preview.rf_frequency_hz == 1_296_000_000
    assert preview.after_rmse_deg == pytest.approx(report.fit_rmse_deg)
    assert preview.after_rmse_deg < preview.before_rmse_deg
    assert len(preview.residuals) == len(positions)
    first = preview.residuals[0]
    assert (first.scan_id, first.session_id, first.captured_at) == ("scan-1", "scan-series", observations[0].received_at)
    assert (first.az_deg, first.el_deg) == positions[0]
    assert [row.after_deg for row in preview.residuals if row.sector_start_deg == 0] == pytest.approx([0.04] * 10)


def test_independent_validation_uses_frozen_training_fit_and_checks_rf_sky_support():
    training_az = (350, 5, 55, 100, 145, 190, 235, 280)
    geometry = [(az, el) for az in training_az for el in (10, 25, 40, 55, 75)]
    training = [_scan(i, az, el, *_correction(az, el)) for i, (az, el) in enumerate(geometry, 1)]
    validation = []
    for index, (az, el) in enumerate(((355, 22), (0, 44), (52, 67), (190, 40)), 100):
        az_error, el_error = _correction(az, el)
        validation.append(_scan(index, az, el, az_error, el_error + 0.04, session="separate"))
    validation.extend((
        _scan(150, 304, 40, *_correction(304, 40), session="separate"),
        _scan(151, 0, 6, *_correction(0, 6), session="separate"),
        _scan(152, 0, 44, 0.2, 0.3, session="separate", rf_frequency_hz=2_320_000_000),
        _scan(153, 0, 44, 0.2, 0.3, session="separate", pointing_context="different mount"),
        _scan(154, 0, 44, 0.2, 0.3, session="separate", iq_time_source="soapy_read_monotonic"),
    ))
    report = analyze_pointing(training, validation_events=validation)
    assert report.eligible_scan_count == len(training)
    assert report.preview.after_rmse_deg < 1e-10
    check = report.validation
    assert check.scan_count == 9 and check.session_count == 1
    comparison = check.comparison
    assert comparison.after_rmse_deg == pytest.approx(0.04)
    assert comparison.after_rmse_deg < comparison.before_rmse_deg
    assert [row.scan_id for row in comparison.residuals] == [f"scan-{i}" for i in range(100, 104)]
    assert "2 outside the measured training sky envelope" in check.notes[0]
    assert "2 different pointing context or RF frequency" in check.notes[0]
    assert "1 unqualified IQ" in check.notes[0]


@pytest.mark.parametrize(("session", "scan_id"), [("capture", "distinct"), ("different", "scan-1")])
def test_independent_validation_rejects_shared_session_or_scan_ids(session, scan_id):
    training = [_scan(1, 5, 45, *_correction(5, 45))]
    checks = [_scan(2, 10, 50, *_correction(10, 50), session=session, scan_id=scan_id)]
    check = analyze_pointing(training, validation_events=checks).validation
    assert check.comparison is None
    assert "share a session or scan ID" in check.notes[0]


def test_eligibility_uses_qualified_physical_peaks_and_separates_rf_tunings():
    observations = [
        _scan(1, 5, 35, 1, 1),
        _scan(2, 10, 35, 1, 1, iq_time_source="simulation_monotonic"),
        _scan(3, 15, 35, 1, 1, center_mode="current_position"),
        _scan(4, 20, 35, 1, 1, valid_iq_samples=0),
        _scan(5, 25, 35, 1, 1, rf_frequency_hz=2_320_000_000),
        _scan(6, 30, 35, 1, 1, rf_frequency_hz=2_320_000_000),
    ]
    legacy_point = TelemetryEvent(
        1, "old-archive", 1, EPOCH, 0.0, None, None, "scan_measurement", "scan", {"scan_id": "old"}, True,
    )
    report = analyze_pointing([*observations, observations[-1], legacy_point])
    assert report.scan_count == 7
    assert report.context_count == 2
    assert report.eligible_scan_count == 2
    assert report.excluded_scan_count == 5
    assert report.azimuth_coverage_deg == 5.0
    assert any("1 simulated" in note for note in report.notes)
    assert any("1 scans have point records only" in note for note in report.notes)


def test_repeatability_and_controlled_backlash_require_matched_distinct_peaks():
    observations = []
    for pair in range(3):
        first = 1 + pair * 4
        observations.extend((
            _scan(first, 123, 40, 0.10, 0.01, target="A"),
            _scan(first + 1, 123, 40, 0.10, 0.04, target="A"),
            _scan(first + 2, 123, 40, -0.12, 0.01, target="B", approach_az=-1, approach_el=1),
            _scan(first + 3, 123, 40, 0.13, 0.01, target="B", approach_az=1, approach_el=1),
        ))
    findings = {row.name: row for row in analyze_pointing(observations).rows}
    assert findings["Repeatability"].value == pytest.approx(0.03)
    assert "3 pairs" in findings["Repeatability"].detail
    assert findings["AZ backlash"].value == pytest.approx(0.25)
    assert "3 controlled" in findings["AZ backlash"].detail
    assert findings["EL backlash"].value is None


def test_reports_only_periodic_patterns_that_replicate_in_independent_sweeps():
    observations = []
    index = 0
    for session, shift in (("first", 0), ("second", 5)):
        for az in range(shift, 360, 15):
            phase = math.radians(az * 3)
            for el in (10, 32, 54, 75):
                index += 1
                delta_az, delta_el = _correction(az, el)
                observations.append(_scan(index, az, el, delta_az + 0.10 * math.sin(phase), delta_el, session=session))
    report = analyze_pointing(observations)
    findings = {row.name: row for row in report.rows}
    assert findings["Position-linked periodic signature"].value == pytest.approx(0.10, rel=0.01)
    assert "120°" in findings["Position-linked periodic signature"].detail
    assert findings["Electrical periodic signature"].value is None
    no_repeat = analyze_pointing(event for event in observations if event.session_id == "first")
    assert next(row for row in no_repeat.rows if row.name == "Position-linked periodic signature").value is None
