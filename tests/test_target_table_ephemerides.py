from types import SimpleNamespace
from threading import Lock

import pandas as pd
import pytest
from skyfield.api import load, wgs84

from antrack.tracking import ephemeris_service
from antrack.tracking.ephemeris_service import EphemerisService
from antrack.tracking.satellites import TLERepository


def _service(observer, *, tle_repo=None, spacecraft_repo=None):
    service = EphemerisService.__new__(EphemerisService)
    service.observer = observer
    service.planets = {}
    service._tle_repo = tle_repo
    service._rs_catalog = None
    service._sc_repo = spacecraft_repo
    service._hip_df = None
    service._hip_entries = None
    service._hip_lock = Lock()
    service._star_cache = {}
    return service


def test_stars_use_the_entire_local_catalogue_with_stable_queries(tmp_path, monkeypatch):
    catalogue = tmp_path / "hip_main.dat"
    catalogue.write_bytes(b"synthetic local catalogue")
    monkeypatch.setattr(ephemeris_service, "get_ephemeris_dir", lambda: tmp_path)
    reads = []

    def read(file):
        reads.append(file.read())
        return pd.DataFrame(
            {"ra_hours": [2.5, 0.1, float("nan")], "dec_degrees": [89.2, 1.2, float("nan")],
             "epoch_year": [1991.25, 1991.25, 1991.25]}, index=[11767, 1, 118322],
        )

    monkeypatch.setattr(ephemeris_service.hipparcos, "load_dataframe", read)
    service = _service(None)
    rows = service.star_catalog_entries()
    assert rows == (("Polaris", "Polaris (HIP 11767)"), ("HIP 1", "HIP 1"), ("HIP 118322", "HIP 118322"))
    assert service.star_catalog_entries() is rows
    assert service.data_status("Star")["count"] == 3
    assert reads == [b"synthetic local catalogue"]
    assert service._resolve_star("Polaris") is service._resolve_star("HIP 11767")
    assert service._resolve_star("11767").ra.hours == pytest.approx(2.5)
    assert service._resolve_star("HIP 1").dec.degrees == pytest.approx(1.2)
    assert service._resolve_star("HIP 118322") is None


def test_stars_with_missing_catalogue_do_not_download_or_create_files(tmp_path, monkeypatch):
    catalogue_dir = tmp_path / "missing"
    monkeypatch.setattr(ephemeris_service, "get_ephemeris_dir", lambda: catalogue_dir)
    monkeypatch.setattr(ephemeris_service, "Loader", lambda *_a, **_kw: pytest.fail("network loader was used"))
    service = _service(None)
    assert service.star_catalog_entries() == ()
    assert service._cached_hipparcos(blocking=True) is None
    assert service._resolve_star("HIP 11767") is None
    assert not catalogue_dir.exists()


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
