from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from skyfield.constants import AU_KM

from antrack.tracking import horizons_precision
from antrack.tracking.horizons import HorizonsSpacecraftClient, _datetime_to_jd
from antrack.tracking.horizons_precision import (
    HorizonsPrecisionCache,
    ObserverSite,
    PrecisionStatus,
    PrecisionWindow,
    load_precision_window,
)


START = datetime(2020, 4, 10, 4, 25, 50, tzinfo=UTC)
END = START + timedelta(seconds=10)
MIDPOINT = START + timedelta(seconds=5)
RIO = ObserverSite(-43.1729, -22.9068, 2.0)

# JPL Horizons spacecraft -121, observer at RIO, BepiColombo Earth flyby.
# The midpoint from the 1-second reference was withheld from the test cache.
_BEPI_10S = """
$$SOE
2458949.684606481, ,m, 270.649471858, -16.331399153, 91.025107270, 43.774127496, 0.00009419475947, -2.0347926,
2458949.684722222, ,m, 270.328482647, -16.387653000, 90.965379740, 44.124051677, 0.00009405980913, -2.0031905,
$$EOE
"""
_BEPI_MIDPOINT_AZ = 90.995324446
_BEPI_MIDPOINT_EL = 43.948992281
_BEPI_MIDPOINT_RANGE_AU = 0.00009412702026
_BEPI_MIDPOINT_RATE_KM_S = -2.0190100


def _client(path):
    return HorizonsSpacecraftClient(str(path), target_aliases={"BepiColombo": "-121", "Bepi alias": "-121"})


def test_precision_settings_validate_utc_and_limit_explicit_window():
    assert load_precision_window({}) is None
    assert load_precision_window({"SPACECRAFT_PRECISION": {"ENABLED": False, "START_UTC": "bad"}}) is None
    raw = {
        "enabled": "true", "target": "BepiColombo",
        "start_utc": "2020-04-10T04:25:50Z", "end_utc": "2020-04-10T04:26:00+00:00",
    }
    assert load_precision_window({"spacecraft_precision": raw}) == PrecisionWindow("BepiColombo", START, END)
    with pytest.raises(ValueError, match="UTC"):
        load_precision_window({"spacecraft_precision": {**raw, "end_utc": "2020-04-10T04:26:00+01:00"}})
    with pytest.raises(ValueError, match="UTC"):
        load_precision_window({"spacecraft_precision": {**raw, "end_utc": "2020-04-10T04:26:00"}})
    with pytest.raises(ValueError, match="24 hours"):
        load_precision_window({"spacecraft_precision": {**raw, "end_utc": "2020-04-12T04:26:00Z"}})


def test_historical_flyby_uses_site_matched_cache_and_interpolation(tmp_path, monkeypatch):
    client = _client(tmp_path)
    window = PrecisionWindow("BepiColombo", START, END)
    cache = HorizonsPrecisionCache(client, window, RIO)
    requests = []
    jobs = []

    def request(params):
        requests.append(params)
        return _BEPI_10S

    def submit(*job):
        jobs.append(job)

    monkeypatch.setattr(client, "_request", request)
    waiting = cache.diagnostics()
    assert (waiting.window, waiting.site, waiting.target_id) == (window, RIO, "-121")
    assert (waiting.state, waiting.loading, waiting.table) == ("idle", False, None)
    assert "Select the configured spacecraft" in waiting.detail
    assert cache.status("BepiColombo", START) is PrecisionStatus.PENDING
    assert cache.sample_at("BepiColombo", START) is None
    assert cache.coverage("BepiColombo") is None
    assert list(client.cache_dir.iterdir()) == []
    cache.queue_refresh("Bepi alias", START - timedelta(hours=3), submit)
    cache.queue_refresh("Other probe", START, submit)
    assert jobs == []
    cache.queue_refresh("Bepi alias", START - timedelta(hours=1), submit)
    loading = cache.diagnostics()
    assert (loading.state, loading.loading, loading.table) == ("loading", True, None)
    cache.queue_refresh("BepiColombo", START, submit)
    assert len(jobs) == 1 and requests == []
    work, target_id = jobs.pop()
    work(target_id)

    params, = requests
    assert params["COMMAND"] == "-121"
    assert params["CENTER"] == "coord@399"
    assert params["COORD_TYPE"] == "GEODETIC"
    assert tuple(map(float, params["SITE_COORD"].split(","))) == (-43.1729, -22.9068, 0.002)
    assert params["STEP_SIZE"] == "1"
    assert params["QUANTITIES"] == "1,4,20"
    assert params["APPARENT"] == "AIRLESS"
    assert cache.coverage("Bepi alias") == (START, END)
    loaded = cache.diagnostics()
    assert (loaded.state, loaded.loading, loaded.nominal_step_s) == ("ready", False, 10)
    assert loaded.table is cache.diagnostics().table
    assert loaded.table.source == "Horizons"
    assert loaded.table.times_utc == (START, END)
    assert (len(loaded.table.samples), loaded.table.gap_count, loaded.table.largest_interval_s) == (2, 0, 10.0)
    assert loaded.table.samples[0] == cache.sample_at("Bepi alias", START)
    assert cache.status("BepiColombo", MIDPOINT) is PrecisionStatus.READY
    assert cache.status("Other probe", MIDPOINT) is PrecisionStatus.OUTSIDE_WINDOW

    midpoint = cache.sample_at("Bepi alias", MIDPOINT)
    assert midpoint is not None
    actual = np.array(horizons_precision._direction(midpoint.az_deg, midpoint.el_deg))
    reference = np.array(horizons_precision._direction(_BEPI_MIDPOINT_AZ, _BEPI_MIDPOINT_EL))
    angular_error_arcsec = np.degrees(np.arctan2(np.linalg.norm(np.cross(actual, reference)), actual @ reference)) * 3600
    assert angular_error_arcsec < 0.5
    assert abs(midpoint.distance_au - _BEPI_MIDPOINT_RANGE_AU) * AU_KM < 0.045
    assert abs(midpoint.range_rate_km_s - _BEPI_MIDPOINT_RATE_KM_S) < 0.00003
    before = START - timedelta(seconds=1)
    after = END + timedelta(seconds=1)
    assert cache.samples_at("BepiColombo", (before, MIDPOINT, after)) == [None, midpoint, None]
    cache.queue_refresh("BepiColombo", MIDPOINT, submit)
    assert not jobs

    filename, = client.cache_dir.glob("precision_*.csv")
    recorded = filename.read_bytes()
    reloaded = HorizonsPrecisionCache(client, window, RIO)
    reloaded.queue_refresh("BepiColombo", MIDPOINT, submit)
    work, target_id = jobs.pop()
    work(target_id)
    assert len(requests) == 1
    assert reloaded.sample_at("Bepi alias", MIDPOINT) == midpoint
    reloaded_table = reloaded.diagnostics().table
    assert reloaded_table.source == "Local cache"
    assert reloaded_table.samples == loaded.table.samples
    assert filename.read_bytes() == recorded
    alternate = HorizonsPrecisionCache(client, window, ObserverSite(-43.1729, -22.9068, 500.0))
    assert alternate._cache_path("-121") != filename
    assert alternate.sample_at("BepiColombo", MIDPOINT) is None


def test_precision_wraps_azimuth_and_leaves_missing_ephemeris_gaps(tmp_path, monkeypatch):
    client = _client(tmp_path)
    end = START + timedelta(seconds=40)
    cache = HorizonsPrecisionCache(client, PrecisionWindow("-121", START, end), RIO)

    rows = [
        f"{_datetime_to_jd(START + timedelta(seconds=seconds))}, , ,{angle},0,{angle},30,0.01,-2,"
        for seconds, angle in ((0, 359), (10, 1), (30, 1), (40, 3))
    ]
    monkeypatch.setattr(client, "_request", lambda _: "\n".join(["$$SOE", *rows, "$$EOE"]))
    cache.queue_refresh("BepiColombo", START, lambda fn, *args: fn(*args))

    midpoint = cache.sample_at("BepiColombo", MIDPOINT)
    assert min(midpoint.az_deg, 360.0 - midpoint.az_deg) < 0.00002
    assert min(midpoint.ra_hours, 24.0 - midpoint.ra_hours) < 0.000002
    gap = START + timedelta(seconds=20)
    assert cache.sample_at("BepiColombo", gap) is None
    assert cache.status("BepiColombo", gap) is PrecisionStatus.UNAVAILABLE
    assert cache.status("BepiColombo", MIDPOINT) is PrecisionStatus.READY
    assert cache.coverage("BepiColombo") == (START, end)
    partial = cache.diagnostics()
    assert partial.state == "partial"
    assert partial.table.times_utc == (START, START + timedelta(seconds=10), START + timedelta(seconds=30), end)
    assert (len(partial.table.samples), partial.table.gap_count, partial.table.largest_interval_s) == (4, 1, 20.0)


def test_precision_requests_back_off_and_leave_missing_data_without_files(tmp_path, monkeypatch):
    client = _client(tmp_path)
    window = PrecisionWindow("BepiColombo", START, END)
    cache = HorizonsPrecisionCache(client, window, RIO)
    unavailable_site = HorizonsPrecisionCache(client, window, None)
    assert unavailable_site.diagnostics().detail == "An observer location is required."
    assert unavailable_site.status("BepiColombo", START) is PrecisionStatus.UNAVAILABLE
    assert unavailable_site.sample_at("BepiColombo", START) is None
    calls = []
    clock = [100.0]

    def request(_):
        calls.append(None)
        raise TimeoutError("transient test error")

    monkeypatch.setattr(horizons_precision, "monotonic", lambda: clock[0])
    monkeypatch.setattr(client, "_request", request)
    for _ in range(20):
        cache.queue_refresh("BepiColombo", MIDPOINT, lambda fn, *args: fn(*args))
    assert len(calls) == 1
    failed = cache.diagnostics()
    assert (failed.state, failed.loading, failed.table) == ("unavailable", False, None)
    assert failed.detail == "The Horizons request failed."
    assert cache.status("BepiColombo", MIDPOINT) is PrecisionStatus.COOLDOWN
    assert cache.sample_at("BepiColombo", MIDPOINT) is None
    assert list(client.cache_dir.iterdir()) == []
    clock[0] += 901.0
    cache.queue_refresh("BepiColombo", MIDPOINT, lambda fn, *args: fn(*args))
    assert len(calls) == 2
