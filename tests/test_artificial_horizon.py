import math

import numpy as np
import pytest

from antrack.tracking.horizon import (
    HorizonFormatError,
    import_horizon_file,
    load_artificial_horizon,
    parse_horizon_points,
    parse_lady_heather_signals,
)
from antrack.utils.settings_schema import validate_settings


def test_interpolates_circularly_across_true_north():
    profile = parse_horizon_points("350 10\n180 3\n10 20")

    assert profile.points == ((10, 20), (180, 3), (350, 10))
    assert profile.elevation_at(0) == pytest.approx(15)
    assert profile.elevation_at(-5) == pytest.approx(12.5)
    assert profile.elevation_at(365) == pytest.approx(17.5)
    assert profile.largest_gap_deg == pytest.approx(170)
    assert profile.largest_gap_bounds == (10, 180)

    samples = [[355, 0], [365, np.nan], [np.inf, 180]]
    result = profile.elevations_at(samples)
    np.testing.assert_allclose(result, [[12.5, 15.0], [17.5, np.nan], [np.nan, 3]])
    assert math.isnan(profile.elevation_at(math.nan))


def test_pasted_tables_explicit_flat_profile_and_north_aliases():
    assert parse_horizon_points("Azimuth\tElevation\n90,5\t5,25").elevation_at(312) == 5.25
    profile = parse_horizon_points('# observer\n"Azimuth","Elevation"\n0, 5\n360, 5\n180, 8')
    assert profile.points == ((0, 5), (180, 8))
    assert profile.elevation_at(-1e-200) == 5
    assert parse_horizon_points(profile.to_text()) == profile


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("0, 10\n360, 13", "Line 2: Conflicting"),
        ("5, 90.1", "Line 1: Elevation"),
        ("nan, 15", "Line 1: Azimuth"),
        ("5, 12, 30", "Line 1: Expected two columns"),
        ("# blank", "at least one horizon point"),
    ],
)
def test_invalid_profiles_are_rejected_with_location(text, message):
    with pytest.raises(HorizonFormatError, match=message):
        parse_horizon_points(text)


def test_lady_heather_import_uses_lowest_observation_per_azimuth(tmp_path):
    path = tmp_path / "observations.SIG"
    # The exported WZ signal map stores azimuth, elevation and dBc.
    path.write_text("#az el dBc\n350 08 22.50\n350 17 36.00\n010 14 31.25\n", encoding="utf-8")

    profile, source = import_horizon_file(path)

    assert source == "lady_heather"
    assert profile.points == ((10, 14), (350, 8))
    assert profile.elevation_at(0) == 11
    assert profile.largest_gap_deg == 340
    with pytest.raises(HorizonFormatError, match="two different azimuths"):
        parse_lady_heather_signals("#az el dBc\n000 10 30.0\n360 15 35.0")


def test_optional_profile_validation_and_settings_loading():
    assert load_artificial_horizon({}) is None
    assert load_artificial_horizon({"ARTIFICIAL_HORIZON": {"enabled": False, "points": "edited later"}}) is None
    settings = {"artificial_horizon": {"enabled": "yes", "points": "0, 4\n180, 20"}}
    assert load_artificial_horizon(settings).elevation_at(90) == 12

    fields = [("ARTIFICIAL_HORIZON", "ENABLED")]
    assert validate_settings(settings, fields) == {}
    settings["artificial_horizon"]["points"] = ""
    assert ("ARTIFICIAL_HORIZON", "POINTS") in validate_settings(settings, fields)
    with pytest.raises(HorizonFormatError, match="at least one horizon point"):
        load_artificial_horizon(settings)
