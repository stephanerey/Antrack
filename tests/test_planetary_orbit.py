"""Exercise the Horizons contract, local projection, and offline orbit cache."""

import math
from datetime import UTC, datetime, timedelta

import pytest
from skyfield.api import load
from skyfield.constants import DAY_S

from antrack.tracking.horizons import HorizonsEphemerisUnavailable, HorizonsSpacecraftClient
from antrack.tracking.planetary_orbit import PlanetaryOrbitEphemeris


_EPOCH = datetime(2026, 12, 10, 16, tzinfo=UTC)
_MARS_GM = 42828.37362
_MRO = "Mars Reconnaissance Orbiter"


def _circular_orbit_text(params, reference_jd, radius):
    start = float(params["START_TIME"][2:])
    stop = float(params["STOP_TIME"][2:])
    step = int(params["STEP_SIZE"][:-1]) * 60 / DAY_S
    angular_rate = math.sqrt(_MARS_GM / radius**3)
    rows = ["Center body name: Mars (499) {source: test}", "$$SOE"]
    for index in range(int((stop - start) / step + 1e-5) + 1):
        jd = start + index * step
        angle = (jd - reference_jd) * DAY_S * angular_rate
        y = radius * math.cos(angle)
        z = radius * math.sin(angle)
        rows.append(f"{jd:.9f}, unused, 0, {y:.9f}, {z:.9f}, 0, {-z * angular_rate:.9f}, {y * angular_rate:.9f},")
    return "\n".join([*rows, "$$EOE"])


def test_orbit_uses_primary_center_and_keeps_real_motion_in_projection(tmp_path, monkeypatch):
    timescale = load.timescale(builtin=True)
    reference_jd = timescale.from_datetime(_EPOCH).tdb
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={_MRO: "-74", "Voyager 1": "-31"})
    service = PlanetaryOrbitEphemeris(client, timescale)
    radius = 3720.0
    requests = []

    def request(params):
        assert params["CENTER"] == "500@499"
        assert params["COMMAND"] == "-74"
        assert params["EPHEM_TYPE"] == "VECTORS"
        assert params["VEC_CORR"] == "NONE"
        assert params["OUT_UNITS"] == "KM-S"
        assert params["REF_PLANE"] == "ECLIPTIC"
        assert params["TIME_TYPE"] == "TDB"
        requests.append(params)
        return _circular_orbit_text(params, reference_jd, radius)

    monkeypatch.setattr(client, "_request", request)
    assert service.primary_for(_MRO).name == "Mars"
    assert service.primary_for("Voyager 1") is None
    with pytest.raises(ValueError, match="no identified orbital body"):
        service.orbit_track("Voyager 1", _EPOCH)
    assert not requests

    orbit = service.orbit_track(_MRO, _EPOCH)
    assert orbit.pos_xy_km == pytest.approx((radius, 0.0), abs=0.002)
    assert orbit.altitude_km == pytest.approx(radius - orbit.radius_km)
    assert orbit.trail_xy_km[-1] == orbit.pos_xy_km
    assert (orbit.end_utc - orbit.start_utc).total_seconds() >= orbit.period_s - 60.1
    assert all(math.hypot(*point) == pytest.approx(radius, abs=0.002) for point in orbit.trail_xy_km)

    later = _EPOCH + timedelta(minutes=4, seconds=20)
    offline = PlanetaryOrbitEphemeris(client, timescale)
    next_orbit = offline.orbit_track(_MRO, later)
    assert next_orbit.epoch_utc == later
    assert next_orbit.pos_xy_km[1] > 500.0
    assert len(requests) == 1
    assert (client.cache_dir / "planetary_orbit_vectors" / "-74_499_current.csv").is_file()


def test_long_period_queries_a_wider_arc_without_resolving_the_current_point_coarsely(tmp_path, monkeypatch):
    timescale = load.timescale(builtin=True)
    reference_jd = timescale.from_datetime(_EPOCH).tdb
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={_MRO: "-74"})
    service = PlanetaryOrbitEphemeris(client, timescale)
    requests = []

    def request(params):
        requests.append(params)
        return _circular_orbit_text(params, reference_jd, 20_000.0)

    monkeypatch.setattr(client, "_request", request)
    orbit = service.orbit_track(_MRO, _EPOCH)
    first, second = requests
    assert first["STEP_SIZE"] == "1m"
    assert second["STEP_SIZE"] != "1m"
    assert orbit.pos_xy_km == pytest.approx((20_000.0, 0.0), abs=0.01)
    assert (orbit.end_utc - orbit.start_utc).total_seconds() >= orbit.period_s - 4 * 60


def test_unavailable_or_unverified_center_is_not_plotted(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={_MRO: "-74"})
    service = PlanetaryOrbitEphemeris(client)
    monkeypatch.setattr(client, "_request", lambda _: "No ephemeris available")
    with pytest.raises(HorizonsEphemerisUnavailable, match="no spacecraft vectors"):
        service.orbit_track(_MRO, _EPOCH)

    def wrong_center(params):
        jd = service._timescale.from_datetime(_EPOCH).tdb
        return _circular_orbit_text(params, jd, 3720).replace("Mars (499)", "Sun (10)")

    monkeypatch.setattr(client, "_request", wrong_center)
    with pytest.raises(ValueError, match="center of the returned.*could not be verified"):
        service.orbit_track(_MRO, _EPOCH)
    assert not (client.cache_dir / "planetary_orbit_vectors").exists()


def test_flyby_has_a_contiguous_arc_before_and_after_the_epoch_and_no_period(tmp_path, monkeypatch):
    timescale = load.timescale(builtin=True)
    reference_jd = timescale.from_datetime(_EPOCH).tdb
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"Voyager 2": "-32"})
    service = PlanetaryOrbitEphemeris(client, timescale)
    requests = []

    def request(params):
        assert params["CENTER"] == "500@899"
        assert params["COMMAND"] == "-32"
        assert params["STEP_SIZE"] == "1m"
        requests.append(params)
        rows = ["Center body name: Neptune (899)", "$$SOE"]
        start = float(params["START_TIME"][2:])
        for index in range(361):
            if index == 225:
                continue  # A real gap in the returned vectors must stay a gap.
            jd = start + index * 60 / DAY_S
            x = (jd - reference_jd) * DAY_S * 25.0
            rows.append(f"{jd:.9f}, unused, {x:.6f}, 29100, 0, 25, 0, 0,")
        return "\n".join([*rows, "$$EOE"])

    monkeypatch.setattr(client, "_request", request)
    assert service.primary_for("Voyager 2") is None
    orbit = service.orbit_track("Voyager 2", _EPOCH, center_id="899")
    assert orbit.body_name == "Neptune"
    assert orbit.period_s is None
    assert orbit.start_utc < _EPOCH < orbit.end_utc < _EPOCH + timedelta(minutes=45)
    assert math.hypot(*orbit.pos_xy_km) == pytest.approx(29100.0, abs=0.002)
    assert orbit.pos_xy_km in orbit.trail_xy_km[1:-1]

    cached = service.orbit_track("Voyager 2", _EPOCH + timedelta(minutes=5), center_id="899")
    assert cached.period_s is None
    assert cached.pos_xy_km != orbit.pos_xy_km
    assert len(requests) == 1
    assert (client.cache_dir / "planetary_orbit_vectors" / "-32_899_current.csv").is_file()
