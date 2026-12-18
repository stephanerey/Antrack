import pytest

from antrack.tracking.axis_limits import (
    axis_motion_envelope,
    effective_axis_limits,
    guarded_axis_errors,
    guarded_axis_route,
    load_repositioning_setup,
    resolve_mechanical_azimuth,
)
from antrack.tracking.pass_trackability import assess_pass_track
from antrack.tracking.reacquisition import MotionEnvelope, MotionGuarantees, MotionPose, plan_reacquisition
from antrack.utils.settings_schema import validate_settings


def test_repositioning_limits_require_a_selected_valid_source_and_backend_route():
    settings = {
        "ANTENNA": {"az_forbidden_ranges": "325-352", "el_forbidden_ranges": "85-100"},
        "AXIS_REPOSITIONING": {
            "az_travel_min_deg": -20, "az_travel_max_deg": 340,
            "az_min_rate_deg_s": 2.0, "el_min_rate_deg_s": 1.5, "settle_s": 3.0,
        },
    }
    setup = load_repositioning_setup(settings, "axis_driver", max_position_age_s=2.0)
    assert setup.envelope.az_min_deg == -20
    assert setup.envelope.az_forbidden == ((325.0, 352.0),)
    assert setup.guarantees.route == "directed"
    assert load_repositioning_setup(settings, "pst_rotator", max_position_age_s=2.0).guarantees is None

    settings["AXIS_REPOSITIONING"]["limits_source"] = "axis"
    fallback = load_repositioning_setup(settings, "axis_driver", max_position_age_s=2.0)
    assert fallback.envelope == setup.envelope and "verified readback" in fallback.fallback_reason
    assert fallback.source == "local"
    firmware = MotionEnvelope(-10, 310, el_min_deg=8, el_max_deg=82)
    reading = load_repositioning_setup(settings, "axis_driver", max_position_age_s=2.0, axis_limits=firmware)
    assert reading.envelope == firmware and reading.source == "axis"


def test_wrapped_azimuth_is_rejected_when_two_turns_fit_one_reading():
    assert resolve_mechanical_azimuth(355, -20, 340) == -5
    assert resolve_mechanical_azimuth(20, -20, 340) == 20
    assert resolve_mechanical_azimuth(340, -20, 340) is None
    assert resolve_mechanical_azimuth(330, -20, 300) is None


def test_settings_validate_mechanical_span_and_positive_speed():
    section = "AXIS_REPOSITIONING"
    fields = {"AZ_TRAVEL_MIN_DEG": 0, "AZ_TRAVEL_MAX_DEG": 400, "AZ_MIN_RATE_DEG_S": 0}
    errors = validate_settings({section: fields}, {(section, key) for key in fields})
    assert set(errors) == {(section, "AZ_TRAVEL_MAX_DEG"), (section, "AZ_MIN_RATE_DEG_S")}


def _batch(*, az=(-20.0, 310.0), el=(10.0, 80.0), az_endstop=1, el_endstop=1):
    def registers(lower, upper, endstop):
        return {
            "ccw_raw": round(lower * 100) & 0xFFFF, "cw_raw": round(upper * 100),
            "ccw_deg": lower, "cw_deg": upper, "endstop_raw": endstop,
        }

    return {
        "AZ": registers(*az, az_endstop), "EL": registers(*el, el_endstop),
        "measured_at": 1750000000.0, "age_s": 0.5,
    }


def test_readback_preserves_signed_109_unsigned_108_offsets_and_hardware_el_course():
    settings = {"ANTENNA": {"az_position_offset": 5.0, "el_position_offset": -2.0}}

    envelope, reason = axis_motion_envelope(settings, {"limits": _batch(az=(-20.0, 340.0))})

    assert reason == ""
    assert envelope.az_min_deg == -20.0
    assert envelope.az_max_deg == 340.0
    assert envelope.el_min_deg == 10.0
    assert envelope.el_max_deg == 80.0
    assert envelope.az_offset_deg == 5.0
    assert envelope.el_offset_deg == -2.0


def test_wrapped_axis_ccw_word_uses_axis_limits_instead_of_local_settings():
    settings = {"ANTENNA": {"az_forbidden_ranges": "325-352", "el_forbidden_ranges": "-10-0, 85-100"}}
    batch = _batch(az=(-304.36, 326.0), el=(0.0, 85.0))
    assert batch["AZ"]["ccw_raw"] == 35100

    preview, envelope, source = effective_axis_limits(settings, batch)

    assert source == "axis"
    assert (envelope.az_min_deg, envelope.az_max_deg) == (-9.0, 326.0)
    assert preview.az_forbidden == ((326.0, 351.0),)
    assert preview.el_forbidden == ((-10.0, 0.0), (85.0, 100.0))
    assert batch["AZ"]["ccw_deg"] == -304.36


def test_ccw_word_keeps_its_signed_meaning_for_a_valid_single_turn():
    batch = _batch(az=(-304.36, 40.0))
    envelope, reason = axis_motion_envelope({}, batch)

    assert reason == ""
    assert (envelope.az_min_deg, envelope.az_max_deg) == (-304.36, 40.0)


def test_firmware_geometry_takes_precedence_and_local_override_or_invalid_readback_uses_local():
    settings = {"ANTENNA": {"az_forbidden_ranges": "125-140", "el_forbidden_ranges": "60-70"}}
    batch = _batch(az=(20.0, 350.0))
    preview, envelope, source = effective_axis_limits(settings, batch)

    assert source == "axis"
    assert preview.az_forbidden == ((350.0, 20.0),)
    assert preview.el_forbidden == ((-10.0, 10.0), (80.0, 100.0))
    assert envelope.az_forbidden == envelope.el_forbidden == ()

    disabled = {"limits": batch, "connected": True, "axes": {"EL": {"registers": {104: {"value": 0}}}}}
    disconnected = {"limits": batch, "connected": False}
    for rejected in (None, _batch(az_endstop=2), disabled, disconnected):
        preview, envelope, source = effective_axis_limits(settings, rejected)
        assert source == "local"
        assert envelope is None
        assert preview.az_forbidden == ((125.0, 140.0),)
        assert preview.el_forbidden == ((60.0, 70.0),)

    settings["AXIS_REPOSITIONING"] = {"limits_source": "local"}
    preview, envelope, source = effective_axis_limits(settings, batch)
    assert source == "local" and envelope is None
    assert preview.az_forbidden == ((125.0, 140.0),)


@pytest.mark.parametrize(
    ("batch", "expected_reason"),
    [
        (_batch(az_endstop=0), "monitoring is disabled"),
        (_batch(el_endstop=2), "endstop is active"),
        (_batch(el_endstop=3), "firmware forced return"),
        (_batch(az_endstop=4), "state is unrecognized"),
        (_batch(az=(70.0, 40.0)), "CW limit must be greater"),
        (_batch(az=(-70.0, 300.0)), "exceeds one unwrapped turn"),
        (_batch(az=(-304.36, 355.0)), "exceeds one unwrapped turn"),
        (_batch(az=(-304.36, 351.0)), "exceeds one unwrapped turn"),
        (_batch(el=(91.0, 110.0)), "no usable travel between"),
        (_batch(el=(-1.0, 0.0)), "no usable travel between"),
    ],
)
def test_unsafe_or_inconsistent_readback_rejects_axis_source(batch, expected_reason):
    envelope, reason = axis_motion_envelope({}, batch)

    assert envelope is None
    assert expected_reason in reason


def test_raw_word_and_angle_must_agree_and_optional_maximum_age_is_enforced():
    batch = _batch()

    assert axis_motion_envelope({}, batch, max_age_s=0.4)[0] is None
    assert axis_motion_envelope({}, batch, max_age_s=0.5)[0] is not None
    batch["AZ"]["ccw_deg"] = 635.36
    envelope, reason = axis_motion_envelope({}, batch)
    assert envelope is None and "raw register words" in reason


def test_signed_elevation_travel_is_intersected_with_safety_span():
    batch = _batch(el=(-5, 95))

    envelope, reason = axis_motion_envelope({}, batch)

    assert not reason
    assert (envelope.el_min_deg, envelope.el_max_deg) == (0.0, 90.0)
    assert (batch["EL"]["ccw_deg"], batch["EL"]["cw_deg"]) == (-5, 95)


@pytest.mark.parametrize(("el", "sectors"), [
    ((-0.2, 75.0), ((-10.0, -0.2), (75.0, 100.0))),
    ((-20.0, 75.0), ((75.0, 100.0),)),
    ((4.0, 120.0), ((-10.0, 4.0),)),
    ((-10.0, 100.0), ()),
])
def test_axis_display_sectors_preserve_signed_soft_limits_and_clip_to_gauge(el, sectors):
    preview, envelope, source = effective_axis_limits({}, _batch(el=el))

    assert source == "axis"
    assert preview.el_forbidden == sectors
    assert envelope.el_soft_limits_deg == el
    assert (preview.el_min_deg, preview.el_max_deg) == (max(0.0, el[0]), min(90.0, el[1]))


def test_full_turn_has_no_display_sector_but_constrains_route_to_actual_turn():
    preview, envelope, _source = effective_axis_limits({}, _batch(az=(-20.0, 340.0)))
    angles = {
        "actual_az_deg": 339.0, "actual_el_deg": 30.0, "target_az_deg": 341.0, "target_el_deg": 36.0,
    }

    assert preview.az_forbidden == ()
    assert guarded_axis_route(envelope, **angles, route="shortest") is None
    route = guarded_axis_route(envelope, **angles, route="directed")
    assert route.az_raw_deg == -19.0
    assert route.az_direction == "CCW"
    assert route.el_direction == "UP"
    assert guarded_axis_errors(envelope, **angles) == (358.0, -6.0)


def test_route_and_wait_forecast_enforce_firmware_el_bounds_without_angles_wrapping():
    settings = {"ANTENNA": {"az_position_offset": 5.0, "el_position_offset": 2.0}}
    envelope, _reason = axis_motion_envelope(settings, _batch())
    angles = {"actual_az_deg": 350.0, "actual_el_deg": 30.0, "target_az_deg": 6.0, "target_el_deg": 31.0}

    assert guarded_axis_errors(envelope, **angles) == (-11.0, 1.0)
    assert guarded_axis_errors(envelope, **{**angles, "target_el_deg": 83.0}) == (None, None)
    track = {"minutes": [2, 3], "az": [6, 8], "el": [81, 83]}
    plan = plan_reacquisition(
        track, envelope, MotionPose(-10, 30, 0, True), MotionGuarantees("directed", 3, 1, 0, 3), now_min=0,
    )
    assert plan.status == "hold"


def test_preview_splits_a_full_turn_at_its_mechanical_seam():
    preview, _envelope, _source = effective_axis_limits({}, _batch(az=(-20.0, 340.0)))
    track = {"minutes": [0, 1, 2], "az": [339, 341, 342], "el": [25, 25, 25]}

    windows = assess_pass_track(track, preview)

    assert [(window.start_min, window.end_min, window.state) for window in windows] == [
        (0.0, 0.5, "Feasible"), (0.5, 2.0, "Blocked"),
    ]
    assert windows[-1].reason == "Azimuth travel limit"


def test_preview_respects_narrower_firmware_elevation_at_geometric_horizon():
    preview, _envelope, _source = effective_axis_limits({}, _batch())
    track = {"minutes": [0, 1], "az": [20, 21], "el": [0, 0]}

    window, = assess_pass_track(track, preview)

    assert window.state == "Blocked"
    assert window.reason == "Elevation travel limit"
