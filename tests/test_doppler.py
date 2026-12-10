from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import spiceypy as spice
from skyfield.api import EarthSatellite, load, wgs84

from antrack.tracking.doppler import LIGHT_SPEED_KM_S, doppler_payload, projected_range_rate
from antrack.tracking.ephemeris_service import EphemerisService
from antrack.tracking.horizons import HorizonsSpacecraftClient, _datetime_to_jd
from antrack.tracking.horizons_precision import HorizonsLiveRangeRateCache, ObserverSite
from antrack.tracking.spacecrafts import SpacecraftRepo


def test_doppler_sign_and_missing_values():
    when = datetime(2026, 12, 9, 8, tzinfo=UTC)
    for rate in (-7.5, 0.0, 7.5):
        doppler = doppler_payload(when, rate)
        assert doppler["factor"] == 1.0 - rate / LIGHT_SPEED_KM_S
        assert doppler["radial_velocity_km_s"] == rate
        assert doppler["sample_utc"] == "2026-12-09T08:00:00Z"
    unknown = doppler_payload(when, float("nan"), is_spacecraft=True)
    assert unknown["factor"] is None
    assert unknown["quality"] == "unavailable"
    assert unknown["planet"]["reason"] == "common_sightline_unavailable"
    assert projected_range_rate((0, 0, 0), (0, 1, 0)) is None
    assert projected_range_rate((1, 0, 0), (0, 3, 0)) == 0.0


def test_satellite_doppler_matches_rate_of_change_of_topocentric_range():
    ts = load.timescale(builtin=True)
    satellite = EarthSatellite(
        "1 25544U 98067A   14368.06366335  .00016717  00000-0  10270-3 0  9000",
        "2 25544  51.6456  32.6618 0007235  74.5322  28.7350 15.50688538985317",
        "ISS", ts,
    )
    site = wgs84.latlon(47.0, 8.0, 550.0)
    utc = datetime(2015, 1, 3, 2, tzinfo=UTC)
    t = ts.from_datetime(utc)
    service = EphemerisService.__new__(EphemerisService)
    service.observer = SimpleNamespace(topocentric=site)
    service.logger = None
    service._resolve_sat = lambda _: satellite

    payload = service._compute_payload("Artificial Satellite", "ISS", t)

    earlier, later = [ts.from_datetime(utc + timedelta(seconds=offset)) for offset in (-0.2, 0.2)]
    relative = satellite - site
    reference = (relative.at(later).distance().km - relative.at(earlier).distance().km) / 0.4
    assert payload["doppler"]["radial_velocity_km_s"] == pytest.approx(reference, abs=1e-4)
    assert payload["doppler"]["source"] == "Skyfield · SGP4"


def test_selected_spacecraft_uses_station_rate_from_worker_cache(tmp_path, monkeypatch):
    ts = load.timescale(builtin=True)
    utc = datetime(2020, 4, 10, 4, 25, 55, tzinfo=UTC)
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"BepiColombo": "-121", "Other probe": "-74"})
    cache = HorizonsLiveRangeRateCache(client, ObserverSite(-43.1729, -22.9068, 2.0))
    jobs, requests = [], []

    def request(params):
        requests.append(params)
        rows = [
            f"{_datetime_to_jd(utc + timedelta(seconds=offset))}, ,m,270,-16,91,44,0.00009,{rate},"
            for offset, rate in ((-5, -2.0347926), (5, -2.0031905), (15, -1.9715))
        ]
        return "\n".join(["$$SOE", *rows, "$$EOE"])

    monkeypatch.setattr(client, "_request", request)
    service = EphemerisService.__new__(EphemerisService)
    service.observer = SimpleNamespace(topocentric=None)
    service._sc_repo = SimpleNamespace(last_error=lambda _: None)
    service._live_range_rate_cache = cache
    service._spacecraft_spice_star = lambda *_: (None, None)
    service._vantage = lambda: None
    service.logger = None

    submit = lambda *args: jobs.append(args)
    cache.queue_refresh("BepiColombo", utc, submit)
    cache.queue_refresh("BepiColombo", utc, submit)
    assert len(jobs) == 1
    assert not requests
    work, *args = jobs.pop()
    assert service._spacecraft_doppler("BepiColombo", ts.from_datetime(utc), utc)["factor"] is None
    work(*args)

    params, = requests
    assert params["CENTER"] == "coord@399" and params["QUANTITIES"] == "1,4,20"
    assert params["COMMAND"] == "-121" and params["STEP_SIZE"] == "120"
    result = service._spacecraft_doppler("BepiColombo", ts.from_datetime(utc), utc)
    assert result["radial_velocity_km_s"] == pytest.approx(-2.0190100, abs=0.00003)
    assert result["factor"] > 1.0 and result["quality"] == "interpolated"
    assert result["planet"]["factor"] is None
    assert cache.sample_at("Other probe", utc) is None
    assert cache.sample_at("BepiColombo", utc + timedelta(seconds=16)) is None
    assert not list(client.cache_dir.glob("*"))
    cache.close()
    assert cache.sample_at("BepiColombo", utc) is None


def test_spice_primary_and_probe_rates_share_the_retarded_probe_sightline(tmp_path):
    path = str(tmp_path / "test-doppler.bsp")
    handle = spice.spkopn(path, "Synthetic coherent spacecraft Doppler", 0)
    try:
        for body_id, (distance, speed) in {399: (0, 3), 499: (150_000_000, 20), -74: (150_004_000, 25)}.items():
            states = [[distance + t * speed, 0, 0, speed, 0, 0] for t in (-1000.0, 1000.0)]
            spice.spkw08(handle, body_id, 0, "J2000", -1000.0, 1000.0, str(body_id), 1, 2, states, -1000.0, 2000.0)
    finally:
        spice.spkcls(handle)
    repo = SpacecraftRepo(str(tmp_path))
    when = datetime(2000, 1, 1, 11, 58, 56, tzinfo=UTC)
    receive_speed = 3.4
    assert repo.has_spice_kernels()
    try:
        rate = repo.cached_spice_site_range_rate("-74", when, (6378, 0, 0), (0.4, 0, 0))
    finally:
        spice.unload(path)
    expected = (25.0 - receive_speed) / (1.0 + 25.0 / LIGHT_SPEED_KM_S)
    assert rate.total_km_s == pytest.approx(expected, abs=1e-9)
    emission_rate = 1.0 - expected / LIGHT_SPEED_KM_S
    assert rate.primary_name == "Mars"
    assert rate.planet_km_s == pytest.approx(20.0 * emission_rate - receive_speed)
    assert rate.spacecraft_km_s == pytest.approx(5.0 * emission_rate)
    assert rate.total_km_s == pytest.approx(rate.planet_km_s + rate.spacecraft_km_s)
