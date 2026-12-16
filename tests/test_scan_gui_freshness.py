import threading
from types import SimpleNamespace

import pytest

from antrack.core.antenna.config import AxisDriverConnectionConfig
from antrack.core.antenna.controller_qt import AntennaControllerQt
from antrack.core.axis.axis_driver_backend import AxisDriverBackend
from antrack.core.instruments.scan_measurement import ScanIQMeasurement
from antrack.gui import scan_ui
from antrack.gui.scan_ui import ScanUiMixin, _ScanPoseError


class _Clock:
    now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now = round(self.now + seconds, 9)


def _position(timestamp, sequence, *, azimuth=20.0, raw_timestamp=True):
    payload = {
        "az": azimuth, "el": 30.0,
        "position_sample_sequence": sequence,
    }
    if raw_timestamp:
        payload["position_sample_monotonic"] = timestamp
    return SimpleNamespace(source="AxisDriver", valid=True, measured_monotonic=timestamp, payload=payload)


@pytest.fixture
def scan(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(scan_ui, "time", clock)
    positions = []

    def latest_many(*_kinds):
        matching = [event for event in positions if event.measured_monotonic <= clock.now]
        return {"antenna": matching[-1]} if matching else {}

    ui = ScanUiMixin()
    ui.axis_client = AntennaControllerQt(
        AxisDriverBackend(AxisDriverConnectionConfig()),
        thread_manager=None,
        polling_intervals=(0.05, 1.0),
    )
    ui._journal_position_controller = ui.axis_client
    ui.settings = {}
    ui.has_connection = lambda: True
    ui.telemetry = SimpleNamespace(latest_many=latest_many, latest=lambda kind: latest_many(kind).get(kind))
    ui.sdr_client = SimpleNamespace(running=True, validate_scan_measurement=lambda _settings: None)
    config = {
        "center_mode": "current_position",
        "pose_max_age_s": 0.15,
        "pose_az_tolerance_deg": 0.05,
        "pose_el_tolerance_deg": 0.05,
        "pose_stable_samples": 2,
        "_scan_cancelled": lambda: False,
        "_scan_motion_applied_monotonic_s": 100.0,
        "_scan_axis_client": ui.axis_client,
        "_scan_sdr_client": ui.sdr_client,
        "_scan_iq_settings": object(),
        "_scan_forbidden": ([], []),
    }
    return ui, config, {"az": 20.0, "el": 30.0}, clock, positions


def test_settle_restarts_after_drift_and_counts_only_distinct_positions(scan):
    ui, config, point, _, positions = scan
    positions.extend([
        _position(99.98, 1),
        _position(100.02, 2),
        _position(100.06, 3, azimuth=20.2),
        _position(100.08, 4),
        _position(100.12, 5),
        _position(100.18, 6),
    ])

    pose = ui._scan_wait_for_settle(point, config, settle_s=0.08)

    assert pose["stable_since_monotonic_s"] == 100.08
    assert pose["sample_monotonic_s"] == 100.18
    assert pose["stable_samples"] == 3


def test_settle_restarts_if_a_position_update_was_skipped(scan):
    ui, config, point, _, positions = scan
    positions.extend([
        _position(100.02, 2),
        _position(100.06, 4),
        _position(100.12, 5),
    ])

    pose = ui._scan_wait_for_settle(point, config, settle_s=0.05)

    assert pose["stable_since_monotonic_s"] == 100.06
    assert pose["stable_samples"] == 2


def test_extended_settle_margin_allows_a_slow_scan_point(scan):
    ui, config, point, clock, positions = scan
    positions.extend([_position(125.0 + index * 0.1, index + 1) for index in range(4)])

    with pytest.raises(_ScanPoseError, match="within 20.2 s") as failure:
        ui._scan_wait_for_settle(point, config, settle_s=0.2)
    assert failure.value.code == "settle_timeout"

    clock.now = 100.0
    config["settle_timeout_margin_s"] = 30.0
    pose = ui._scan_wait_for_settle(point, config, settle_s=0.2)
    assert pose["stable_since_monotonic_s"] == 125.0
    assert pose["sample_monotonic_s"] >= 125.2


def test_retry_settles_using_only_positions_captured_after_failure(scan):
    ui, config, point, clock, positions = scan
    config["_scan_retry_not_before_monotonic_s"] = 100.07
    clock.now = 100.07
    positions.extend([
        _position(100.02, 2),
        _position(100.06, 3),
        _position(100.10, 4),
        _position(100.14, 5),
    ])

    pose = ui._scan_wait_for_settle(point, config, settle_s=0.03)

    assert pose["stable_since_monotonic_s"] == 100.10
    assert pose["sample_monotonic_s"] == 100.14
    assert pose["move_applied_monotonic_s"] == 100.0


@pytest.mark.parametrize("position", [_position(99.99, 1), _position(100.02, 2, raw_timestamp=False)])
def test_pose_rejects_pre_move_or_status_only_timestamps(scan, position):
    ui, config, point, clock, positions = scan
    clock.now = 100.04
    positions.append(position)

    with pytest.raises(_ScanPoseError) as failure:
        ui._scan_read_pose(point, config)

    assert failure.value.code == "pose_stale"


@pytest.mark.parametrize("source", [
    {"source_mode": "simulation", "scan_available": True, "precision_scan_available": True},
    {"source_mode": "sdrbridge_udp", "scan_available": True, "precision_scan_available": False},
    {"source_mode": "soapy", "scan_available": True, "precision_scan_available": False},
])
@pytest.mark.parametrize(("timestamp", "current_controller", "can_start"), [
    (99.99, True, True),
    (99.0, True, False),
    (99.99, False, False),
])
def test_current_position_scan_uses_fresh_center_from_current_controller(
    scan, monkeypatch, timestamp, current_controller, can_start, source,
):
    ui, config, _, _, positions = scan
    if not current_controller:
        ui._journal_position_controller = SimpleNamespace(backend_name=ui.axis_client.backend_name)
    positions.append(_position(timestamp, 1, azimuth=75.0))
    config.update(center_az_deg=5.0, center_el_deg=10.0, band_offset_hz=0.0, bandwidth_hz=25_000.0,
                  integration_s=0.25, metric="band_power")
    ui.sdr_client.snapshot_state = lambda: {**source, "running": True}
    ui.sdr_client.freeze_scan_measurement = lambda **_settings: object()
    actions = []
    ui.ephem = SimpleNamespace(stop_object=lambda _key: actions.append("stop ephemeris"))
    ui._clear_selected_target_details = lambda: None
    monkeypatch.setattr(scan_ui.QMessageBox, "warning", lambda *_args: actions.append("warning"))

    assert ui._prepare_scan_session(config) is can_start

    assert (config["center_az_deg"], config["center_el_deg"]) == ((75.0, 30.0) if can_start else (5.0, 10.0))
    assert actions == (["stop ephemeris"] if can_start else ["warning"])


def test_tracking_relative_settle_moves_with_the_selected_target(scan):
    ui, config, _, _, positions = scan
    point = {"az": 20.0, "el": 30.0, "relative_az_deg": 1.0, "relative_el_deg": -0.5}
    target_key = ("ephemeris", "Artificial Satellite", "Target")
    config.update(center_mode="tracking_relative", _scan_target_key=target_key)
    ui.tracker = SimpleNamespace(is_running=lambda: True)
    positions.extend([_position(100.02, 1), _position(100.06, 2, azimuth=20.3)])
    latest_many = ui.telemetry.latest_many

    def telemetry(*kinds):
        events = latest_many(*kinds)
        if "antenna" in events:
            position = events["antenna"]
            events["target"] = SimpleNamespace(
                source=target_key[0], valid=True, measured_monotonic=position.measured_monotonic,
                payload={"object_type": target_key[1], "name": target_key[2], "az": position.payload["az"] - 1.0, "el": 30.5},
            )
        return events

    ui.telemetry.latest_many = telemetry

    pose = ui._scan_wait_for_settle(point, config, settle_s=0.02)

    assert pose["az_deg"] == 20.3
    assert pose["az_error_deg"] == 0.0
    assert pose["stable_samples"] == 2


def _prepare_measurement(scan, acquire):
    ui, config, point, clock, positions = scan
    positions.extend([_position(100.02, 1), _position(100.04, 2)])
    ui.sdr_client.measure_scan_point = acquire
    config["_scan_pose_evidence"] = ui._scan_wait_for_settle(point, config, settle_s=0.0)
    config["_scan_settled_monotonic_s"] = clock.now


def test_measurement_uses_frozen_settings_and_confirms_pose_after_iq(scan):
    ui, config, _, clock, positions = scan

    def acquire(settings, *, not_before_monotonic, cancel_requested, validate_pose):
        assert settings is config["_scan_iq_settings"]
        assert not_before_monotonic == 100.04
        assert not cancel_requested()
        clock.now = 100.08
        validate_pose()
        return ScanIQMeasurement(1.25, 100.05, 100.08, 300, 3, "simulation_monotonic", -25.0, 1.25)

    _prepare_measurement(scan, acquire)
    positions.extend([_position(100.06, 3), _position(100.10, 4)])

    evidence = ui._scan_measure(config)

    assert evidence["value"] == 1.25
    assert evidence["last_pose"]["sample_monotonic_s"] == 100.10
    assert evidence["pose_samples"] == 3


@pytest.mark.parametrize(("az_tolerance", "el_tolerance", "az_error", "el_error"), [
    (0.05, 0.05, 0.05000027228078352, 0.0),
    (0.07, 0.05, 0.12, 0.08),
    (0.05, 0.08, 0.08, 0.15),
])
def test_scan_doubles_each_configured_tolerance_only_during_measurement(
    scan, az_tolerance, el_tolerance, az_error, el_error,
):
    ui, config, point, clock, positions = scan
    config.update(pose_az_tolerance_deg=az_tolerance, pose_el_tolerance_deg=el_tolerance)

    def acquire(_settings, *, not_before_monotonic, cancel_requested, validate_pose):
        clock.now = 100.06
        validate_pose()
        return ScanIQMeasurement(1.25, 100.05, 100.06, 300, 3, "simulation_monotonic", -25.0, 1.25)

    _prepare_measurement(scan, acquire)
    sample = _position(100.06, 3, azimuth=20.0 - az_error)
    sample.payload["el"] = 30.0 - el_error
    positions.append(sample)
    clock.now = 100.06

    with pytest.raises(_ScanPoseError) as unstable:
        ui._scan_read_pose(point, config)
    assert unstable.value.code == "pose_unstable"
    assert ui._scan_measure(config)["value"] == 1.25


def test_unreachable_scan_point_reports_the_requested_position_and_local_limit_source(scan):
    ui, config, point, clock, positions = scan
    config["_scan_forbidden"] = ([(19.0, 21.0)], [])
    positions.append(_position(100.02, 1))
    clock.now = 100.03

    with pytest.raises(_ScanPoseError) as blocked:
        ui._scan_read_pose({**point, "az": 20.50}, config)

    assert blocked.value.code == "pose_blocked"
    assert "Antenna AZ 20.00°, EL 30.00°" in str(blocked.value)
    assert "Requested AZ 20.50°, EL 30.00°" in str(blocked.value)
    assert "Using local or default forbidden ranges" in str(blocked.value)


def test_scan_pose_uses_firmware_limits_from_the_real_controller_contract(scan, monkeypatch):
    ui, config, point, clock, positions = scan
    config["_scan_forbidden"] = ([(19.0, 21.0)], [])
    snapshot = {
        "connected": True,
        "limits": {
            "AZ": {"ccw_raw": 0, "cw_raw": 10000, "ccw_deg": 0.0, "cw_deg": 100.0, "endstop_raw": 1},
            "EL": {"ccw_raw": 0, "cw_raw": 9000, "ccw_deg": 0.0, "cw_deg": 90.0, "endstop_raw": 1},
            "measured_at": 100.0, "age_s": 0.02,
        },
    }
    monkeypatch.setattr(ui.axis_client.backend, "get_parameter_snapshot", lambda: snapshot)
    positions.append(_position(100.02, 1))
    clock.now = 100.03

    pose = ui._scan_read_pose({**point, "az": 20.03}, config)
    assert abs(pose["az_error_deg"]) == pytest.approx(0.03)

    with pytest.raises(_ScanPoseError) as blocked:
        ui._scan_read_pose({**point, "az": 101.0}, config)
    assert blocked.value.code == "pose_blocked"
    assert "Using Axis travel limits" in str(blocked.value)


@pytest.mark.parametrize(("middle", "failure"), [(20.075, None), (20.101, "pose_unstable"), (None, "pose_gap")])
def test_scan_rechecks_intermediate_journal_positions_after_fft(scan, middle, failure):
    ui, config, _, clock, positions = scan

    def acquire(_settings, *, not_before_monotonic, cancel_requested, validate_pose):
        clock.now = 100.08
        validate_pose()
        return ScanIQMeasurement(1.25, 100.05, 100.08, 300, 3, "simulation_monotonic", -25.0, 1.25)

    _prepare_measurement(scan, acquire)
    if middle is not None:
        positions.append(_position(100.06, 3, azimuth=middle))
    positions.append(_position(100.08, 4))
    for event in positions:
        event.kind = "antenna"
        event.received_monotonic = event.measured_monotonic
    ui.telemetry.recent_events = lambda **_kwargs: tuple(positions)
    if failure:
        with pytest.raises(_ScanPoseError) as error:
            ui._scan_measure(config)
        assert error.value.code == failure
    else:
        assert ui._scan_measure(config)["pose_samples"] == 3


def test_measurement_is_discarded_if_antenna_telemetry_stops_before_iq_ends(scan):
    ui, config, _, clock, _ = scan

    def acquire(_settings, *, not_before_monotonic, cancel_requested, validate_pose):
        clock.now = 100.08
        validate_pose()
        return ScanIQMeasurement(1.25, 100.05, 100.08, 300, 3, "simulation_monotonic", -25.0, 1.25)

    _prepare_measurement(scan, acquire)

    with pytest.raises(_ScanPoseError) as failure:
        ui._scan_measure(config)

    assert failure.value.code == "pose_stale"


@pytest.mark.parametrize(("next_position", "code"), [
    (_position(100.06, 3, azimuth=20.101), "pose_unstable"),
    (_position(100.06, 4), "pose_gap"),
])
def test_measurement_rejects_drift_or_unobserved_positions(scan, next_position, code):
    ui, config, _, clock, positions = scan

    def acquire(_settings, *, not_before_monotonic, cancel_requested, validate_pose):
        clock.now = 100.06
        validate_pose()
        pytest.fail("A scan measurement out of tolerance must be discarded.")

    _prepare_measurement(scan, acquire)
    positions.append(next_position)

    with pytest.raises(_ScanPoseError) as failure:
        ui._scan_measure(config)

    assert failure.value.code == code


def test_queued_motion_cannot_reapply_a_probe_offset_after_stop(scan):
    ui, config, point, clock, _ = scan
    ui.scan_session = SimpleNamespace(accepts_run=lambda run_id: False)
    ui.set_scan_probe_offset = lambda *_args: pytest.fail("A stopped scan cannot apply an offset.")
    config.update(center_mode="tracking_relative", _scan_run_id=8)
    request = {"point": point, "config": config, "done": threading.Event(), "deadline": clock.now + 1.0}

    ui._scan_apply_move_request(request)

    assert request["done"].is_set()
    assert request["error"].code == "cancelled"


def test_sdr_failure_interrupts_settling_before_the_dwell_timeout(scan):
    ui, config, point, clock, positions = scan
    positions.append(_position(100.02, 1))

    def validate_sdr(_settings):
        if clock.now >= 100.04:
            raise _ScanPoseError("sdr_stopped", "The SDR was stopped.")

    ui.sdr_client.validate_scan_measurement = validate_sdr

    with pytest.raises(_ScanPoseError) as failure:
        ui._scan_wait_for_settle(point, config, settle_s=0.2)

    assert failure.value.code == "sdr_stopped"
    assert clock.now == 100.04
