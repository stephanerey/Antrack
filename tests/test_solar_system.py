from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from skyfield.constants import AU_KM, DAY_S

from antrack.tracking.doppler import LIGHT_SPEED_KM_S
from antrack.tracking.horizons import HorizonsEphemerisUnavailable, HorizonsSpacecraftClient
from antrack.tracking.solar_system import SolarSystemEphemeris, SolarTrack, _State, _state_at
from antrack.tracking.spacecraft_history import MissionHistory


def test_vector_interpolation_respects_velocity_and_coverage():
    start, stop = 10.0, 10.003
    duration = stop - start
    states = (
        _State(start, (1.0, 0.0, 0.0), (0.0, 0.0, 0.0)),
        _State(stop, (1.0 + duration**2, 0.0, 0.0), (2.0 * duration, 0.0, 0.0)),
        _State(11.0, (2.0, 0.0, 0.0), (1.0, 0.0, 0.0)),
    )
    midpoint = _state_at(states, start + duration / 2)
    assert midpoint.position_au[0] == pytest.approx(1.0 + duration**2 / 4)
    assert midpoint.velocity_au_day[0] == pytest.approx(duration)
    assert _state_at(states, start) is states[0]
    assert _state_at(states, 9.0) is None
    assert _state_at(states, 10.5) is None
    assert _state_at(states, 12.0) is None


def test_spacecraft_map_uses_shared_horizons_transport_and_offline_cache(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"Voyager 1": "-31"})
    repo = SimpleNamespace(horizons=client)
    planets = object()
    service = SolarSystemEphemeris(planets, None, repo)
    when = datetime(2026, 12, 10, 16, 2, 0, tzinfo=UTC)
    epoch = service._timescale.from_datetime(when).tdb
    requests = []

    def request(params):
        requests.append(params)
        assert params["EPHEM_TYPE"] == "VECTORS"
        assert params["CENTER"] == "500@10"
        assert params["REF_PLANE"] == "ECLIPTIC"
        assert params["TIME_TYPE"] == "TDB"
        assert params["TLIST_TYPE"] == "JD"
        assert params["OUT_UNITS"] == "AU-D"
        assert params["VEC_CORR"] == "NONE"
        query_times = [float(item.strip("'")) for item in params["TLIST"].split()]
        assert query_times[0] < epoch - 25
        assert len(query_times) == 35
        rows = ["$$SOE"]
        for jd in query_times:
            x = 3.0 + 0.01 * (jd - epoch)
            rows.append(f"{jd:.9f}, calendar, {x:.14f}, 0, 0, 0.01, 0, 0,")
        return "\n".join([*rows, "$$EOE"])

    def earth_state(key, _):
        assert key == "earth"
        return np.array([1.0, 0.0, 0.0]), np.array([0.001, 0.0, 0.0])

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(SolarSystemEphemeris, "_heliocentric_state", lambda self, key, times: earth_state(key, times))
    track = service.spacecraft_track("Voyager 1", when)
    assert track.position_au == pytest.approx((3.0, 0.0, 0.0))
    assert track.epoch_utc == when
    assert track.trajectory_au[-1] == track.position_au
    assert track.trajectory_au[0][0] < 2.8
    assert track.earth_distance_au == pytest.approx(2.0)
    assert track.doppler_factor == pytest.approx(1 - 0.009 * AU_KM / DAY_S / LIGHT_SPEED_KM_S)
    assert (client.cache_dir / "solar_system_vectors" / "-31.csv").is_file()

    from_disk = SolarSystemEphemeris(planets, None, repo).spacecraft_track("Voyager 1", when)
    assert from_disk == track
    without_planets = SolarSystemEphemeris(None, None, repo).spacecraft_track("Voyager 1", when)
    assert without_planets.position_au == track.position_au
    assert without_planets.earth_distance_au is None
    assert without_planets.doppler_factor is None
    assert len(requests) == 1


def test_uncovered_spacecraft_is_not_drawn_or_cached(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"Probe": "-99"})
    monkeypatch.setattr(client, "_request", lambda _: "No ephemeris for target in specified date range.")
    service = SolarSystemEphemeris(None, None, SimpleNamespace(horizons=client))
    when = datetime(2026, 12, 10, 16, tzinfo=UTC)
    with pytest.raises(HorizonsEphemerisUnavailable, match="no vectors"):
        service.spacecraft_track("Probe", when)
    assert not (client.cache_dir / "solar_system_vectors").exists()


@pytest.mark.parametrize(("target_id", "speed", "kind"), [
    ("-8888", 0.0172, "osculating"),
    ("-74", 0.0172, "history"),
    ("-31", 0.03, "history"),
    ("-85", None, "history"),
])
def test_selected_path_uses_ellipse_only_for_sun_bound_flight(target_id, speed, kind, monkeypatch):
    service = SolarSystemEphemeris(None, None, SimpleNamespace(horizons=SimpleNamespace(target_id=lambda _: target_id)))
    when = datetime(2026, 12, 10, 16, tzinfo=UTC)
    now = (1.0, 0.0, 0.0)
    launch = when - timedelta(days=30)
    history = MissionHistory(((0.8, 0.2, 0.0), now), launch, when, launch)

    def track(name, epoch):
        if speed is None:
            raise HorizonsEphemerisUnavailable("No vectors at the requested time.")
        return SolarTrack(name, epoch, now, (now,), velocity_au_day=(0.0, speed, 0.0))

    monkeypatch.setattr(service, "spacecraft_track", track)
    monkeypatch.setattr(service._history, "trajectory", lambda _target, _epoch: history)
    result = service.spacecraft_trajectory("Probe", when)
    assert result.kind == kind
    assert (result.track is None) == (speed is None)
    if kind == "osculating":
        assert result.points_au[0] == result.points_au[-1] == now
    else:
        assert result.points_au == history.points_au
        assert result.start_utc == launch
