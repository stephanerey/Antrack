from datetime import datetime, timezone

import pytest

from antrack.tracking.horizons import HorizonsSpacecraftClient


def test_horizons_catalog_parser_extracts_spacecraft_only():
    result = """
       399  Earth
       -31  Voyager 1 (spacecraft)             1977-084A
     -156  Aditya-L1                          2023-132A
     -170  James Webb Space Telescope (spacecr2021-130A    JWST
    """

    targets = HorizonsSpacecraftClient._parse_catalog_result(result)

    assert targets == {
        "voyager 1": ("Voyager 1", "-31"),
        "aditya-l1": ("Aditya-L1", "-156"),
        "james webb space telescope": ("James Webb Space Telescope", "-170"),
    }


def test_horizons_catalog_parser_removes_truncated_parenthetical_marker():
    result = (
        "      -74  Mars Reconnaissance Orbiter (spacec2005-029A    MRO\n"
        "     -171  Carruthers Geocorona Observatory (s2025-215C    CGO\n"
    )

    targets = HorizonsSpacecraftClient._parse_catalog_result(result)

    assert targets["mars reconnaissance orbiter"] == ("Mars Reconnaissance Orbiter", "-74")
    assert targets["carruthers geocorona observatory"] == ("Carruthers Geocorona Observatory", "-171")


def test_horizons_catalog_parser_excludes_simulations_and_debris():
    result = (
        "  -399050  2015 PDC (simulation)\n"
        "  -999789  2023 NM (debris)\n"
        "      -31  Voyager 1 (spacecraft)\n"
    )

    targets = HorizonsSpacecraftClient._parse_catalog_result(result)

    assert targets == {"voyager 1": ("Voyager 1", "-31")}


def test_horizons_track_parser_and_ra_wrap_interpolation(tmp_path):
    client = HorizonsSpacecraftClient(str(tmp_path))
    result = """
$$SOE
2460000.500000000, , ,   359.00000,   10.00000,
2460000.500694444, , ,     1.00000,   12.00000,
$$EOE
    """
    rows = client._parse_track_result(result)
    client._targets = {"test probe": ("Test Probe", "-999")}
    client._tracks["-999"] = rows
    client._track_path("-999").touch()

    midpoint = datetime.fromtimestamp(
        ((2460000.500347222 - 2440587.5) * 86400.0),
        tz=timezone.utc,
    )
    ra_hours, dec_degrees = client.radec_at("Test Probe", midpoint)

    assert ra_hours == pytest.approx(0.0, abs=1e-5)
    assert dec_degrees == pytest.approx(11.0, abs=1e-5)


def test_horizons_unavailable_track_is_not_retried_in_tight_loop(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(str(tmp_path))
    client._targets = {"mars orbiter mission": ("Mars Orbiter Mission", "-3")}
    calls = []

    def unavailable(target_id, center_time):
        calls.append((target_id, center_time))
        from antrack.tracking.horizons import HorizonsEphemerisUnavailable
        raise HorizonsEphemerisUnavailable(
            'No ephemeris for target "Mars Orbiter Mission" after A.D. 2022-NOV-26'
        )

    monkeypatch.setattr(client, "_download_track", unavailable)
    when = datetime(2026, 11, 29, tzinfo=timezone.utc)

    assert client.radec_at("Mars Orbiter Mission", when) is None
    assert client.radec_at("Mars Orbiter Mission", when) is None
    assert len(calls) == 1
    assert "2022-NOV-26" in client.last_error("Mars Orbiter Mission")
    assert client.availability_status("-3") == "archived"

    reloaded = HorizonsSpacecraftClient(str(tmp_path))
    reloaded._targets = {"mars orbiter mission": ("Mars Orbiter Mission", "-3")}
    assert reloaded.availability_status("-3") == "archived"
    assert "2022-NOV-26" in reloaded.last_error("Mars Orbiter Mission")
