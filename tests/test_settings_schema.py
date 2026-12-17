import pytest

from antrack.utils.settings_schema import get_setting_spec, pointing_server_settings, scan_settle_timeout_margin_s, validate_settings


@pytest.mark.parametrize(("value", "effective", "valid"), [
    (0, 0, True), (60.5, 60.5, True), (-1, 20, False), ("nan", 20, False), ("legacy", 20, False),
])
def test_scan_settling_margin_is_validated_and_has_a_legacy_default(value, effective, valid):
    settings = {"Scan": {"settle_timeout_margin_s": value}}
    field = ("SCAN", "SETTLE_TIMEOUT_MARGIN_S")

    assert get_setting_spec(*field).activation == "next_operation"
    assert scan_settle_timeout_margin_s({}) == 20
    assert scan_settle_timeout_margin_s(settings) == effective
    assert (validate_settings(settings, [field]) == {}) == valid


def test_case_insensitive_lookup_and_activation_for_runtime_settings():
    assert get_setting_spec("axis_driver", "serial_timeout_s").activation == "reconnect"
    assert get_setting_spec("Axis_Server", "Position_Interval_S").unit == "s"
    assert get_setting_spec("sdr", "bias_tee").kind == "bool"
    assert get_setting_spec("POWERMETER", "overall_timeout_s") is None
    assert get_setting_spec("tle_groups", "geo").allow_empty
    assert get_setting_spec("REFERENCES", "REFERENCE_10_NAME") is None


def test_invalid_old_values_are_preserved_when_other_fields_change():
    settings = {
        "Axis_Driver": {"baudrate": "legacy", "status_read_mode": "local driver extension"},
        "OBSERVER": {"latitude": 12.5, "longitude": "legacy"},
        "EXTENSION": {"flag": "ambiguous"},
    }

    assert validate_settings(settings, [("extension", "flag")]) == {}
    assert validate_settings(settings, [("observer", "latitude")]) == {("OBSERVER", "LONGITUDE"): "Enter a finite number."}


def test_changed_fields_report_type_and_bound_errors():
    settings = {
        "observer": {"latitude": 91.25, "altitude": "nan"},
        "SDR": {"agc": "sometimes", "fft_size": "1024.5", "plot_refresh_fps": "invalid", "if_mode": "900"},
    }

    errors = validate_settings(settings, [(section, key) for section, values in settings.items() for key in values])

    assert set(errors) == {
        ("OBSERVER", "LATITUDE"),
        ("OBSERVER", "ALTITUDE"),
        ("SDR", "AGC"),
        ("SDR", "FFT_SIZE"),
        ("SDR", "PLOT_REFRESH_FPS"),
        ("SDR", "IF_MODE"),
    }


def test_edit_accepts_runtime_enum_alias_and_values_parsed_as_numbers():
    settings = {
        "AXIS_DRIVER": {"status_read_mode": "block_101_107", "move_refresh_interval_s": 0},
        "SDR": {"if_mode": 2048, "agc": True, "plot_refresh_fps": "none", "receiver_freq_hz": 8_400_000_000},
    }

    assert validate_settings(settings, [(section, key) for section, values in settings.items() for key in values]) == {}


def test_changed_connection_kind_checks_only_the_selected_endpoint():
    settings = {
        "ANTENNA_CONNECTION": {"mode": "axis_server"},
        "AXIS_SERVER": {"ip_address": "host with spaces", "port": 70000},
        "AXIS_DRIVER": {"comport": "", "baudrate": "invalid"},
    }

    errors = validate_settings(settings, [("ANTENNA_CONNECTION", "MODE")])

    assert set(errors) == {("AXIS_SERVER", "IP_ADDRESS"), ("AXIS_SERVER", "PORT")}


def test_axis_driver_checks_shared_bus_address_and_register_pairs():
    settings = {
        "AXIS_DRIVER": {
            "az_slave_address": 12,
            "el_slave_address": 12,
            "command_confirm_status_block_start": 65535,
            "command_confirm_status_block_length": 2,
        },
    }

    errors = validate_settings(
        settings, [("AXIS_DRIVER", "AZ_SLAVE_ADDRESS"), ("AXIS_DRIVER", "COMMAND_CONFIRM_STATUS_BLOCK_START")],
    )

    assert set(errors) == {("AXIS_DRIVER", "AZ_SLAVE_ADDRESS"), ("AXIS_DRIVER", "COMMAND_CONFIRM_STATUS_BLOCK_START")}
    assert validate_settings(settings, [("AXIS_DRIVER", "COMPORT")]) == {}


def test_forbidden_ranges_accept_signed_and_wrapping_angles_and_reject_partial_parse():
    fields = [("ANTENNA", "AZ_FORBIDDEN_RANGES"), ("ANTENNA", "EL_FORBIDDEN_RANGES")]
    assert validate_settings(
        {"ANTENNA": {"az_forbidden_ranges": "355-10", "el_forbidden_ranges": "-10-0, 85-100"}}, fields,
    ) == {}

    errors = validate_settings(
        {"ANTENNA": {"az_forbidden_ranges": "325-352, malformed", "el_forbidden_ranges": ""}}, fields,
    )
    assert set(errors) == {("ANTENNA", "AZ_FORBIDDEN_RANGES")}


def test_enabling_reference_requires_both_coordinates_but_unused_slots_may_be_empty():
    settings = {"REFERENCES": {"reference_1_name": "Calibration", "reference_1_azimuth": -30.5}}

    errors = validate_settings(settings, [("references", "reference_1_name")])
    assert set(errors) == {("REFERENCES", "REFERENCE_1_ELEVATION")}

    settings["REFERENCES"]["reference_1_elevation"] = 10
    assert validate_settings(settings, [("REFERENCES", "REFERENCE_1_ELEVATION")]) == {}

    settings["REFERENCES"].update(reference_1_name="", reference_1_elevation="")
    assert validate_settings(
        settings, [("REFERENCES", "REFERENCE_1_NAME"), ("REFERENCES", "REFERENCE_1_ELEVATION")],
    ) == {}


def test_pointing_server_defaults_to_disabled_loopback_and_accepts_partial_settings():
    defaults = pointing_server_settings({})
    assert not defaults.enabled
    assert (defaults.host, defaults.port, defaults.interval_s, defaults.error) == ("127.0.0.1", 8877, 0.5, None)
    assert get_setting_spec("pointing_server", "ENABLED").activation == "listener_confirmation"

    configured = pointing_server_settings({"Pointing_Server": {"enabled": "yes", "host": "0:0:0:0:0:0:0:1"}})
    assert configured.enabled
    assert (configured.host, configured.port, configured.interval_s, configured.error) == ("::1", 8877, 0.5, None)


def test_pointing_server_edit_and_startup_share_validation():
    settings = {"POINTING_SERVER": {"enabled": True, "host": "unresolved.example", "port": 0, "interval_s": "NaN"}}
    errors = validate_settings(settings, [("pointing_server", "enabled")])
    assert set(errors) == {("POINTING_SERVER", key) for key in ("HOST", "PORT", "INTERVAL_S")}
    rejected = pointing_server_settings(settings)
    assert not rejected.enabled
    assert rejected.host == "127.0.0.1"
    assert "HOST" in rejected.error

    settings["POINTING_SERVER"].update(host="192.0.2.1", port="8.878e3", interval_s="0.1")
    assert validate_settings(settings, [("POINTING_SERVER", "ENABLED")]) == {}
    configured = pointing_server_settings(settings)
    assert configured.enabled
    assert (configured.host, configured.port, configured.interval_s, configured.error) == ("192.0.2.1", 8878, 0.1, None)
