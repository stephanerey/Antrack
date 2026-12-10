from types import SimpleNamespace

import pytest
from skyfield.api import load, wgs84

from antrack.tracking.ephemeris_service import EphemerisService
from antrack.tracking.satellites import TLERepository


def _service(observer, *, tle_repo=None, spacecraft_repo=None):
    service = EphemerisService.__new__(EphemerisService)
    service.observer = observer
    service.planets = {}
    service._tle_repo = tle_repo
    service._rs_catalog = None
    service._sc_repo = spacecraft_repo
    return service


def test_satellite_catalog_and_pose_work_from_the_local_file_without_refresh(tmp_path, monkeypatch):
    name = "ISS (ZARYA)"
    (tmp_path / "celestrak_stations.tle").write_text(
        name + "\n"
        "1 25544U 98067A   20357.54791667  .00001264  00000-0  29663-4 0  9990\n"
        "2 25544  51.6463  21.3856 0002189  89.5472  41.0380 15.49314927256344\n",
        encoding="ascii",
    )
    repository = TLERepository(str(tmp_path), groups=["stations"])
    monkeypatch.setattr(repository, "refresh_if_due", lambda *_a, **_kw: pytest.fail("network refresh"))
    timescale = load.timescale(builtin=True)
    now = timescale.utc(2020, 12, 22, 13)
    observer = SimpleNamespace(timescale=SimpleNamespace(now=lambda: now), topocentric=wgs84.latlon(46, 6))
    service = _service(observer, tle_repo=repository)

    assert service.tle_groups(cached_only=True) == ["stations"]
    assert service.tle_list_satellites("stations", cached_only=True) == [(name, 25544)]
    assert service.cached_satellite("25544").name == name
    pose = service.browse_pose("Artificial Satellite", "25544")
    assert 0 <= pose["az"] <= 360
    assert -90 <= pose["el"] <= 90
    assert pose["data_error"] is None


def test_spacecraft_cache_interpolates_dated_direction_and_keeps_uncovered_samples_empty():
    timescale = load.timescale(builtin=True)
    times = timescale.utc(2026, 12, 8, 12, [0, 15, 30, 45])
    jd = [value.timestamp() / 86400.0 + 2440587.5 for value in times.utc_datetime()]
    local_attempts = []

    def local_spice(name, utc_dates):
        local_attempts.extend(utc_dates)
        return [None] * len(utc_dates)

    repository = SimpleNamespace(
        horizons=SimpleNamespace(cached_track=lambda _name: [(jd[0], 359.0, 12.0), (jd[2], 1.0, 13.0)]),
        cached_spice_positions=local_spice,
    )
    service = _service(
        SimpleNamespace(timescale=timescale, topocentric=wgs84.latlon(46, 6)),
        spacecraft_repo=repository,
    )

    azimuths, elevations = service.cached_spacecraft_az_el("Cached probe", times)
    az_one, el_one = service.cached_spacecraft_az_el("Cached probe", times[1])
    assert azimuths[:3] == pytest.approx([77.2055, 78.8017, 80.3850], abs=0.001)
    assert elevations[:3] == pytest.approx([4.5559, 6.7902, 9.0323], abs=0.001)
    assert az_one[0] == pytest.approx(azimuths[1])
    assert el_one[0] == pytest.approx(elevations[1])
    assert azimuths[-1] is elevations[-1] is None
    assert local_attempts == [times[-1].utc_datetime()]
