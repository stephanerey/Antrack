from antrack.core.antenna.position_offsets import (
    corrected_position,
    hardware_position,
    load_position_offsets,
)


def test_load_position_offsets_accepts_normalized_settings_keys():
    settings = {"ANTENNA": {"az_position_offset": "1.5", "el_position_offset": "-0.25"}}

    assert load_position_offsets(settings) == (1.5, -0.25)


def test_corrected_position_wraps_azimuth_but_not_elevation():
    assert corrected_position(359.0, 10.0, 2.0, -1.5) == (1.0, 8.5)


def test_hardware_position_is_inverse_of_corrected_position():
    corrected = corrected_position(359.0, 10.0, 2.0, -1.5)

    assert hardware_position(*corrected, 2.0, -1.5) == (359.0, 10.0)
