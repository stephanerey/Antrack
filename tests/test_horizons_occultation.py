from datetime import datetime, timedelta, timezone

import pytest

from antrack.tracking import horizons_occultation
from antrack.tracking.horizons import HorizonsSpacecraftClient
from antrack.tracking.horizons_occultation import OccultationTrajectoryCache


UTC = timezone.utc
START = datetime(2025, 1, 15, tzinfo=UTC)
OBSERVED = datetime(2026, 12, 8, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def _response(start, samples, *, body="Mars", target="-74", site="7.5, 48, .200"):
    data = "\n".join(
        f"{(start + minutes * MINUTE).timestamp() / 86400.0 + 2440587.5:.9f}, ,m, 1.3533, {code},"
        for minutes, code in samples
    )
    return (
        f"Target body name: Mars Reconnaissance Orbiter (spacecraft) ({target}) {{source: MRO_MERGED}}\n"
        f"Target primary  : {body}\n"
        "Center body name: Earth (399) {source: DE441}\n"
        "Center-site name: (user defined site below)\n"
        f"Center geodetic : {site} {{E-lon(deg),Lat(deg),Alt(km)}}\n"
        "Date_________JDUT, , , ang-sep, vis.,\n"
        f"$$SOE\n{data}\n$$EOE\n"
    )


@pytest.fixture
def horizon_client(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"MRO": "-74", "Voyager 2": "-32"})
    monkeypatch.setattr(horizons_occultation, "_utc_now", lambda: OBSERVED)
    return client


def _cache(client, *, longitude=7.5):
    return OccultationTrajectoryCache(client, latitude_deg=48.0, longitude_deg=longitude, elevation_m=200)


def test_q12_codes_and_time_brackets_are_read_from_same_topocentric_sample(horizon_client, monkeypatch):
    requests = []

    def request(params):
        requests.append(params)
        return _response(START, enumerate(("*", "/O", "U", "t", "u")))

    monkeypatch.setattr(horizon_client, "_request", request)
    cache = _cache(horizon_client)
    assert cache.state_at("MRO", START).status == "unknown"
    assert cache.state_at("Voyager 2", START).status == "unsupported"
    assert not requests
    assert cache.ensure_forecast("MRO", START, START + 4 * MINUTE)
    [query] = requests
    assert query["COMMAND"] == "-74" and query["QUANTITIES"] == "12"
    assert query["CENTER"] == "coord@399" and query["TIME_TYPE"] == "UT" and query["CAL_FORMAT"] == "JD"
    assert [float(part) for part in query["SITE_COORD"].split(",")] == [7.5, 48, 0.2]
    states = cache.states_at("MRO", (START + f * MINUTE for f in (-1, 0, 0.5, 1, 1.5, 2.5, 3, 4, 5)))
    assert [entry.status for entry in states] == [
        "unknown", "clear", "transition", "occulted", "occulted", "transition", "clear", "clear", "unknown",
    ]
    first = states[1]
    assert first.body == "Mars" and first.orbit_source == "MRO_MERGED"
    assert first.visibility_code == "*" and first.separation_arcsec == 1.3533
    assert first.coverage_start == START and first.coverage_end == START + 4 * MINUTE
    assert first.fetched_at == OBSERVED and first.step_s == 60
    assert (states[2].transition_start, states[2].transition_end) == (START, START + MINUTE)
    assert cache.next_transition("MRO", START + MINUTE / 2) == (START + MINUTE / 2, START + MINUTE, "ingress")
    assert cache.next_transition("MRO", START + MINUTE) == (START + 2 * MINUTE, START + 3 * MINUTE, "egress")
    assert cache.next_transition("MRO", START + 3 * MINUTE) is None

    tt_round_trip_error = timedelta(microseconds=20)
    assert cache.state_at("MRO", START + tt_round_trip_error).status == "clear"
    assert cache.state_at("MRO", START + MINUTE - tt_round_trip_error).status == "occulted"
    assert cache.state_at("MRO", START + 4 * MINUTE + tt_round_trip_error).status == "clear"
    assert cache.ensure_forecast("MRO", START, START + 4 * MINUTE + tt_round_trip_error)
    assert len(requests) == 1


def test_missing_samples_do_not_imply_visibility_or_transitions(horizon_client, monkeypatch):
    monkeypatch.setattr(horizon_client, "_request", lambda _: _response(START, [(0, "*"), (1, "n.a."), (3, "U"), (4, "U")]))
    cache = _cache(horizon_client)
    assert not cache.ensure_forecast("MRO", START, START + 4 * MINUTE)
    assert cache.state_at("MRO", START + MINUTE).status == "unknown"
    assert cache.state_at("MRO", START + 2 * MINUTE).status == "unknown"
    assert cache.state_at("MRO", START + 3.5 * MINUTE).status == "occulted"
    assert cache.next_transition("MRO", START) is None


@pytest.mark.parametrize("mismatch", [{"site": "7.6, 48, .200"}, {"body": "Jupiter"}, {"target": "-53"}])
def test_wrong_site_probe_or_primary_cannot_populate_cache(horizon_client, monkeypatch, mismatch):
    monkeypatch.setattr(horizon_client, "_request", lambda _: _response(START, [(0, "U"), (1, "U")], **mismatch))
    cache = _cache(horizon_client)
    assert not cache.ensure_forecast("MRO", START, START + MINUTE)
    assert cache.state_at("MRO", START).status == "unknown"
    assert not list(horizon_client.cache_dir.glob("occultation_*.csv"))


def test_cache_requires_matching_site_and_freshness(horizon_client, monkeypatch):
    cache = _cache(horizon_client)
    monkeypatch.setattr(horizon_client, "_request", lambda _: _response(START, [(0, "U"), (1, "U")]))
    assert cache.ensure_forecast("MRO", START, START + MINUTE)
    restarted = _cache(horizon_client)
    requests = []

    def unavailable(params):
        requests.append(params)
        raise TimeoutError("offline")

    monkeypatch.setattr(horizon_client, "_request", unavailable)
    assert restarted.state_at("MRO", START).status == "unknown"
    assert restarted.ensure_forecast("MRO", START, START + MINUTE)
    assert restarted.state_at("MRO", START).status == "occulted"
    assert not requests
    other_site = _cache(horizon_client, longitude=8.0)
    assert not other_site.ensure_forecast("MRO", START, START + MINUTE)
    assert other_site.state_at("MRO", START).status == "unknown"
    assert len(requests) == 1
    monkeypatch.setattr(horizons_occultation, "_utc_now", lambda: OBSERVED + timedelta(hours=7))
    assert restarted.state_at("MRO", START).status == "unknown"
    assert restarted.next_transition("MRO", START) is None


def test_live_refresh_is_queued_deduplicated_and_can_be_closed_before_start(horizon_client, monkeypatch):
    pending = []
    requests = []
    monkeypatch.setattr(horizon_client, "_request", requests.append)
    cache = _cache(horizon_client)

    def submit(func, *args):
        pending.append((func, args))

    assert not cache.queue_refresh("Voyager 2", START, submit)
    assert cache.queue_refresh("MRO", START, submit)
    assert not cache.queue_refresh("MRO", START + MINUTE, submit)
    assert cache.state_at("MRO", START).status == "unknown"
    [(func, args)] = pending
    cache.close()
    assert not func(*args)
    assert not requests
    assert not cache.queue_refresh("MRO", START, submit)


def test_long_preview_reports_partial_coverage_without_requesting_beyond_limit(horizon_client, monkeypatch):
    requests = []

    def request(params):
        requests.append(params)
        return _response(START, [(index, "*") for index in range(2881)])

    monkeypatch.setattr(horizon_client, "_request", request)
    cache = _cache(horizon_client)
    assert not cache.ensure_forecast("MRO", START, START + timedelta(days=30))
    assert cache.ensure_forecast("MRO", START, START + timedelta(days=2))
    [query] = requests
    assert query["STOP_TIME"] == "2025-01-17 00:00"
    assert cache.state_at("MRO", START + timedelta(days=2)).status == "clear"
    assert cache.state_at("MRO", START + timedelta(days=3)).status == "unknown"
