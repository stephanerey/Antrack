from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pytest
from skyfield.constants import AU_KM, DAY_S

from antrack.tracking.doppler import LIGHT_SPEED_KM_S
from antrack.tracking.ephemeris_service import EphemerisService
from antrack.tracking.horizons_doppler import HORIZONS_DOPPLER_TERMS_SOURCE, HorizonsDopplerCache
from antrack.tracking.horizons_precision import PrecisionSample


_RECEPTION_TDB = 2460604.0
_RANGE_KM = 150_000_000.0
_EMISSION_TDB = _RECEPTION_TDB - _RANGE_KM / (LIGHT_SPEED_KM_S * DAY_S)
_STATION_POSITION = np.array((10_000.0, 20_000.0, 100.0))
_STATION_VELOCITY = np.array((1.0, 5.0, 7.0))


class SyntheticHorizons:
    def __init__(self):
        self.requests = []
        self.aliases = {"MRO": "-74", "Odyssey": "-53", "Unbound": "-121"}

    def target_id(self, name):
        return self.aliases.get(name)

    def _request(self, params):
        self.requests.append(params)
        target = params["COMMAND"]
        position = _STATION_POSITION + (_RANGE_KM, 0.0, 0.0)
        velocity = np.array((25.0, 9.0, 3.0))
        if target == "499":
            # A radial rate measured along the planet-to-probe ray would differ.
            position = position - (0.0, 3700.0, 0.0)
            velocity = np.array((20.0, 9.0, 0.0))
        first, last = [float(params[key][2:]) for key in ("START_TIME", "STOP_TIME")]
        epochs = np.linspace(first, last, int(params["STEP_SIZE"]) + 1)
        rows = [f"Target body name: Synthetic ({target}) {{source: fixture}}",
                "Center body name: Solar System Barycenter (0)",
                "Output units     : KM-S",
                "Output type      : GEOMETRIC cartesian states",
                "Reference frame  : ICRF",
                "$$SOE"]
        for epoch in epochs:
            p = position + velocity * ((epoch - _EMISSION_TDB) * DAY_S)
            rows.append(",".join(map(str, (epoch, "TDB", *p, *velocity))))
        return "\n".join([*rows, "$$EOE"])


def _station(position=_STATION_POSITION):
    return SimpleNamespace(at=lambda _time: SimpleNamespace(
        position=SimpleNamespace(km=position),
        velocity=SimpleNamespace(km_per_s=_STATION_VELOCITY),
    ))


@pytest.fixture
def scenario():
    receive = SimpleNamespace(tdb=_RECEPTION_TDB)
    site_sample = PrecisionSample(0.0, 0.0, 180.0, 45.0, _RANGE_KM / AU_KM, 24.0)
    client = SyntheticHorizons()
    return receive, site_sample, client, HorizonsDopplerCache(client)


def test_split_uses_barycentric_emission_states_and_the_station_to_probe_sightline(scenario):
    receive, sample, client, cache = scenario
    jobs = []
    queue = lambda task, *args: jobs.append((task, args))
    cache.queue_refresh("MRO", receive.tdb, sample.distance_au, queue)
    cache.queue_refresh("MRO", receive.tdb, sample.distance_au, queue)
    assert cache.terms_at("MRO", receive, sample, _station()) is None
    assert not client.requests
    (worker, args), = jobs
    worker(*args)
    assert {request["COMMAND"] for request in client.requests} == {"499", "-74"}
    assert all(params["CENTER"] == "500@0" and params["REF_SYSTEM"] == "ICRF"
               and params["VEC_CORR"] == "NONE" and params["TIME_TYPE"] == "TDB"
               for params in client.requests)
    assert all(float(params["START_TIME"][2:]) < _EMISSION_TDB < float(params["STOP_TIME"][2:])
               for params in client.requests)
    terms = cache.terms_at("MRO", receive, sample, _station())
    assert terms.primary_name == "Mars"
    assert (terms.planet_km_s, terms.spacecraft_km_s) == pytest.approx((19.0, 5.0))
    assert cache.terms_at("MRO", receive, sample, _station(_STATION_POSITION + (0, 500, 0))) is None
    assert cache.terms_at("MRO", receive, replace(sample, range_rate_km_s=24.002), _station()) is None
    assert cache.terms_at("MRO", SimpleNamespace(tdb=receive.tdb + 1), sample, _station()) is None
    cache.queue_refresh("Odyssey", receive.tdb, sample.distance_au, lambda fn, *args: fn(*args))
    assert [params["COMMAND"] for params in client.requests] == ["-74", "499", "-53"]
    cache.close()
    assert cache.terms_at("MRO", receive, sample, _station()) is None


def test_horizons_keeps_authoritative_total_and_marks_optional_term_source(scenario):
    receive, sample, client, cache = scenario
    service = EphemerisService.__new__(EphemerisService)
    service._horizons_doppler_cache = cache
    service._live_range_rate_cache = SimpleNamespace(sample_at=lambda *_: sample)
    service.observer = SimpleNamespace(topocentric=None)
    service._sc_repo = None
    service._vantage = _station
    when = datetime(2024, 10, 20, 12, tzinfo=UTC)

    before = service._spacecraft_doppler("MRO", receive, when)
    assert before["planet"]["factor"] is None
    assert before["factor"] == pytest.approx(1.0 - 24.0 / LIGHT_SPEED_KM_S)
    cache.queue_refresh("Unbound", receive.tdb, sample.distance_au, lambda fn, *args: fn(*args))
    assert not client.requests
    cache.queue_refresh("MRO", receive.tdb, sample.distance_au, lambda fn, *args: fn(*args))
    after = service._spacecraft_doppler("MRO", receive, when)
    assert after["factor"] == before["factor"]
    assert after["source"] == before["source"]
    assert after["planet"]["body"] == "Mars"
    assert after["planet"]["radial_velocity_km_s"] == pytest.approx(19.0)
    assert after["spacecraft"]["radial_velocity_km_s"] == pytest.approx(5.0)
    assert after["spacecraft"]["source"] == HORIZONS_DOPPLER_TERMS_SOURCE


def test_horizons_rejects_vectors_in_the_wrong_frame_and_backs_off(scenario, monkeypatch):
    receive, sample, client, cache = scenario
    original_request = client._request
    monkeypatch.setattr(client, "_request", lambda params: original_request(params).replace("ICRF", "Ecliptic"))
    submit = lambda fn, *args: fn(*args)
    cache.queue_refresh("MRO", receive.tdb, sample.distance_au, submit)
    assert cache.terms_at("MRO", receive, sample, _station()) is None
    cache.queue_refresh("MRO", receive.tdb, sample.distance_au, submit)
    assert len(client.requests) == 2
