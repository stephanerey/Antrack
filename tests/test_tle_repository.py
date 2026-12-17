from datetime import datetime, timedelta, timezone
from io import BytesIO
import os
from pathlib import Path
import threading
from types import SimpleNamespace

from antrack.tracking.ephemeris_service import EphemerisService
from antrack.tracking import satellites
from antrack.tracking.satellites import TLERepository, effective_tle_groups


SAMPLE_TLE = """ISS (ZARYA)
1 25544U 98067A   20357.54791667  .00001264  00000-0  29663-4 0  9990
2 25544  51.6463  21.3856 0002189  89.5472  41.0380 15.49314927256344
"""


def _group_file(directory, group, updated_at):
    path = directory / f"celestrak_{group}.tle"
    path.write_text(SAMPLE_TLE, encoding="utf-8")
    timestamp = updated_at.replace(tzinfo=timezone.utc).timestamp()
    os.utime(path, (timestamp, timestamp))
    return path


def _download_double(repo, calls, now):
    def download(_url, filename):
        group = filename.removeprefix("celestrak_").removesuffix(".tle")
        calls.append(group)
        return _group_file(Path(repo.tle_dir), group, now)
    return download


def test_tle_repository_uses_cache_when_download_times_out(tmp_path: Path, monkeypatch):
    cache_file = tmp_path / "celestrak_stations.tle"
    cache_file.write_text(SAMPLE_TLE, encoding="utf-8")
    observed = {}

    def fake_urlopen(_url, *, timeout, context=None):
        observed["timeout"] = timeout
        raise TimeoutError("simulated timeout")

    monkeypatch.setattr(satellites, "urlopen", fake_urlopen)
    repo = TLERepository(
        str(tmp_path),
        groups=["stations"],
        refresh_hours=6.0,
        download_timeout_s=3.5,
    )

    repo.refresh_if_due(force=True)

    assert observed["timeout"] == 3.5
    assert "ISS (ZARYA)" in repo.by_name
    assert repo.by_norad[25544].name == "ISS (ZARYA)"


def test_atnf_and_horizons_updates_keep_tle_deadline_and_loaded_indexes(tmp_path, monkeypatch):
    now = datetime(2026, 12, 17, 7)
    monkeypatch.setattr(satellites, "_utc_now", lambda: now)
    for group in effective_tle_groups(None):
        _group_file(tmp_path, group, now - timedelta(hours=2))
    repo = TLERepository(str(tmp_path))
    calls = []
    monkeypatch.setattr(repo, "_download_group", _download_double(repo, calls, now))
    service = EphemerisService.__new__(EphemerisService)
    service.logger = None
    service._tle_repo = repo
    service._rs_catalog = SimpleNamespace(refresh_remote_if_due=lambda **_: False)
    service._sc_repo = SimpleNamespace(horizons=SimpleNamespace(), refresh_remote_if_due=lambda **_: False)
    service._catalogue_configuration = None
    service._data_refresh_lock = threading.Lock()

    service.refresh_remote_data()
    assert repo._next_refresh == now + timedelta(hours=4)
    expected_indexes = repo.by_group

    service.configure_catalogues({"EPHEMERIS_DATA": {"atnf_refresh_days": 8, "horizons_catalog_refresh_hours": 12}})
    service.refresh_remote_data()

    assert calls == []
    assert repo.by_group is expected_indexes
    assert repo._next_refresh == now + timedelta(hours=4)
    assert service._rs_catalog.atnf_refresh_days == 8
    assert service._sc_repo.horizons.catalog_refresh_hours == 12


def test_group_changes_and_shorter_intervals_refresh_only_affected_groups(tmp_path, monkeypatch):
    now = datetime(2026, 12, 17, 7)
    monkeypatch.setattr(satellites, "_utc_now", lambda: now)
    _group_file(tmp_path, "stations", now - timedelta(hours=5))
    _group_file(tmp_path, "amateur", now - timedelta(hours=1))
    repo = TLERepository(str(tmp_path), groups=["stations", "amateur"])
    calls = []
    monkeypatch.setattr(repo, "_download_group", _download_double(repo, calls, now))

    repo.refresh_if_due()
    assert calls == []
    amateur = repo.by_group["amateur"]

    repo.configure({"stations": "", "amateur": "", "cubesat": "historical option"}, refresh_hours=6)
    repo.refresh_if_due()
    assert calls == ["cubesat"]
    assert repo.by_group["amateur"] is amateur

    repo.configure(["stations", "amateur", "cubesat"], refresh_hours=3)
    repo.refresh_if_due()
    assert calls == ["cubesat", "stations"]
    assert repo.by_group["amateur"] is amateur

    repo.set_groups(["cubesat", "amateur"])
    repo.refresh_if_due()
    assert list(repo.by_group) == ["cubesat", "amateur"]
    assert calls == ["cubesat", "stations"]
    repo.refresh_if_due(force=True)
    assert calls == ["cubesat", "stations", "cubesat", "amateur"]


def test_invalid_tle_download_leaves_existing_cache_and_uses_retry_delay(tmp_path, monkeypatch):
    now = datetime(2026, 12, 17, 7)
    monkeypatch.setattr(satellites, "_utc_now", lambda: now)
    original = _group_file(tmp_path, "stations", now - timedelta(hours=10))
    old_bytes = original.read_bytes()
    calls = []

    def fake_urlopen(url, **_kwargs):
        calls.append(url)
        return BytesIO(b"<!doctype html><h1>Temporary upstream error</h1>")

    monkeypatch.setattr(satellites, "urlopen", fake_urlopen)
    repo = TLERepository(str(tmp_path), groups=["stations"])
    repo.refresh_if_due()
    repo.refresh_if_due()
    assert len(calls) == 1
    assert original.read_bytes() == old_bytes
    assert repo.by_norad[25544].name == "ISS (ZARYA)"
    assert repo._next_refresh == now + timedelta(hours=1)
