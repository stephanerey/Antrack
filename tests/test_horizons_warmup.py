import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event, Lock
from urllib.error import HTTPError

import pytest

from antrack.tracking import horizons
from antrack.tracking.horizons import HorizonsEphemerisUnavailable, HorizonsSpacecraftClient


START = datetime(2026, 12, 9, 12, 3, 21, tzinfo=timezone.utc)


def _row(when, ra=0.0):
    return (when.timestamp() / 86400.0 + 2440587.5, ra, 10.0)


def test_warmup_prioritizes_active_target_and_eventually_reaches_all_visible_rows(tmp_path, monkeypatch):
    names = [f"Probe {index}" for index in range(23)]
    aliases = {name: str(-index - 1) for index, name in enumerate(names)}
    aliases["First probe alias"] = aliases[names[0]]
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases=aliases)
    workers = []
    requests = []
    monkeypatch.setattr(client, "_track_for_time", lambda target_id, when, **kwargs: requests.append(target_id))

    client.queue_tracks(names, workers.append)
    client.queue_tracks(["First probe alias"], workers.append)
    client.queue_tracks([names[-1]], workers.append, priority=100)
    assert len(workers) == 1
    assert client.track_refresh_status(names[-1]) == "queued"
    workers.pop()()
    assert len(requests) == 12
    assert requests[0] == aliases[names[-1]]

    client.queue_tracks(names, workers.append)
    workers.pop()()
    assert len(requests) == len(names)
    assert set(requests) == {aliases[name] for name in names}
    client.queue_tracks(names, workers.append)
    assert workers == []


def test_warmup_respects_negative_cache_and_closes_pending_work(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"Historical": "-31", "Other": "-32"})
    workers = []
    requests = []

    def unavailable(target_id, _when):
        requests.append(target_id)
        raise HorizonsEphemerisUnavailable("No ephemeris for target")

    monkeypatch.setattr(client, "_download_track", unavailable)
    client.queue_tracks(["Historical"], workers.append)
    workers.pop()()
    assert client.track_refresh_status("Historical") == "unavailable"
    client.queue_tracks(["Historical"], workers.append)
    assert workers == []
    client.queue_tracks(["Other"], workers.append)
    client.close_track_queue()
    workers.pop()()
    assert requests == ["-31"]


@pytest.mark.parametrize(("days", "step"), [(7, 5), (30, 15), (365, 60)])
def test_forecast_uses_bounded_steps_and_reuses_coverage_without_replacing_live_cache(tmp_path, monkeypatch, days, step):
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"Probe": "-31"})
    primary_path = client._track_path("-31")
    original_rows = [_row(START - timedelta(hours=1)), _row(START + timedelta(hours=1))]
    client._atomic_write_rows(primary_path, ["JD_UTC", "RA_deg", "DEC_deg"], original_rows)
    original_contents = primary_path.read_bytes()
    requests = []

    def trajectory(target_id, begin, stop, step_minutes):
        requests.append((target_id, begin, stop, step_minutes))
        return [_row(begin, 12.0), _row(stop, 18.0)]

    monkeypatch.setattr(client, "_request_trajectory", trajectory)
    stop = START + timedelta(days=days)
    assert client.ensure_forecast("Probe", START, stop)
    assert client.ensure_forecast("Probe", START + timedelta(hours=1), stop + timedelta(hours=1))
    assert len(requests) == 1
    target_id, begin, end, step_minutes = requests[0]
    assert (target_id, step_minutes) == ("-31", step)
    assert begin <= START - timedelta(days=1)
    assert end >= stop + timedelta(hours=12)
    assert primary_path.read_bytes() == original_contents
    assert client.cached_forecasts("Probe") == [[_row(begin, 12.0), _row(end, 18.0)]]


def test_partial_forecast_is_retained_with_retry_cooldown(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"Probe": "-31"})
    cached = [_row(START - timedelta(hours=1)), _row(START + timedelta(days=2))]
    calls = []

    def trajectory(*args):
        calls.append(args)
        return cached

    monkeypatch.setattr(client, "_request_trajectory", trajectory)
    stop = START + timedelta(days=30)
    assert not client.ensure_forecast("Probe", START, stop)
    assert not client.ensure_forecast("Probe", START, stop)
    assert len(calls) == 1
    assert client.cached_forecasts("Probe") == [cached]
    assert client.cached_radec_at("Probe", START) is None


def test_cached_pointing_does_not_extrapolate_or_fetch(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"Probe": "-31"})
    stop = START + timedelta(hours=2)
    client._atomic_write_rows(
        client._track_path("-31"), ["JD_UTC", "RA_deg", "DEC_deg"],
        [_row(START, 359), _row(stop, 1)],
    )
    monkeypatch.setattr(client, "_request", lambda *_args: pytest.fail("network request"))
    assert client.cached_radec_at("Probe", START) == pytest.approx((359 / 15, 10.0))
    mid_ra, mid_dec = client.cached_radec_at("Probe", START + timedelta(hours=1))
    assert min(abs(mid_ra), abs(mid_ra - 24.0)) < 1e-5
    assert mid_dec == pytest.approx(10.0)
    assert client.cached_radec_at("Probe", START - timedelta(seconds=1)) is None
    assert client.cached_radec_at("Probe", stop + timedelta(seconds=1)) is None


def test_live_range_upgrades_fresh_angular_cache_through_warmup(tmp_path, monkeypatch):
    aliases = {"Probe": "-31"}
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases=aliases)
    sample_times = [START + timedelta(minutes=5 * index) for index in range(6)]
    angular_rows = [_row(when, index + 10) for index, when in enumerate(sample_times)]
    client._atomic_write_rows(client._track_path("-31"), ["JD_UTC", "RA_deg", "DEC_deg"], angular_rows)
    workers = []
    requests = []

    def observer_ephemeris(params):
        requests.append(params)
        ranges = ["1.0", "2.0", "n.a.", "3.0", "nan", "-9.0"]
        rows = [
            f"{jd}, , , {ra}, {dec}, {distance}, 25.123456,"
            for (jd, ra, dec), distance in zip(angular_rows, ranges, strict=True)
        ]
        return "\n".join(["$$SOE", *rows, "$$EOE"])

    monkeypatch.setattr(client, "_request", observer_ephemeris)
    monkeypatch.setattr(horizons, "_utc_now", lambda: sample_times[0])
    midpoint = START + timedelta(minutes=2, seconds=30)
    assert client.cached_track("Probe") == angular_rows
    assert client.cached_range_au_at("Probe", midpoint) is None
    assert client.radec_at("Probe", midpoint) == pytest.approx((10.5 / 15, 10.0))

    client.queue_tracks(["Probe"], workers.append)
    assert requests == []
    assert client.cached_track("Probe") == angular_rows
    workers.pop()()
    assert [request["QUANTITIES"] for request in requests] == ["1,20"]
    assert client.cached_track("Probe") == angular_rows
    assert client.cached_range_au_at("Probe", midpoint) == pytest.approx(1.5, abs=1e-6)

    reloaded = HorizonsSpacecraftClient(str(tmp_path), target_aliases=aliases)
    monkeypatch.setattr(reloaded, "_request", lambda *_args: pytest.fail("unexpected network request"))
    assert reloaded.cached_track("Probe") == angular_rows
    assert reloaded.cached_range_au_at("Probe", midpoint) == pytest.approx(1.5, abs=1e-6)
    assert reloaded.cached_range_au_at("Probe", sample_times[1]) == 2.0
    assert reloaded.cached_range_au_at("Probe", sample_times[1] + timedelta(seconds=1)) is None
    assert reloaded.cached_range_au_at("Probe", sample_times[2]) is None
    assert reloaded.cached_range_au_at("Probe", sample_times[3]) == 3.0
    assert reloaded.cached_range_au_at("Probe", sample_times[4]) is None
    assert reloaded.cached_range_au_at("Probe", sample_times[5]) is None
    assert reloaded.cached_range_au_at("Probe", START - timedelta(seconds=1)) is None
    assert reloaded.cached_range_au_at("Probe", sample_times[-1] + timedelta(seconds=1)) is None
    assert reloaded.cached_range_au_at("Unknown", START) is None
    reloaded.queue_tracks(["Probe"], workers.append)
    workers.pop()()


def test_failed_range_upgrade_keeps_legacy_pointing_and_backoff(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(str(tmp_path), target_aliases={"Probe": "-31"})
    path = client._track_path("-31")
    angular_rows = [_row(START - timedelta(minutes=5)), _row(START + timedelta(minutes=5))]
    client._atomic_write_rows(path, ["JD_UTC", "RA_deg", "DEC_deg"], angular_rows)
    original = path.read_bytes()
    workers = []
    monkeypatch.setattr(horizons, "_utc_now", lambda: START)
    monkeypatch.setattr(client, "_request", lambda _params: "No ephemeris for target Probe")

    client.queue_tracks(["Probe"], workers.append)
    workers.pop()()
    assert path.read_bytes() == original
    assert client.cached_range_au_at("Probe", START) is None
    assert client.cached_track("Probe") == angular_rows
    assert client.availability_status("-31") == "active"
    assert client.last_error("Probe") == "No ephemeris for target Probe"
    client.queue_tracks(["Probe"], workers.append)
    assert workers == []


def test_two_clients_share_one_http_lane_and_identify_the_application(tmp_path, monkeypatch):
    entered = Event()
    second_started = Event()
    release = Event()
    state_lock = Lock()
    request_headers = []
    states = {"active": 0, "max_active": 0}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            with state_lock:
                states["active"] -= 1

        def read(self):
            assert release.wait(3)
            return json.dumps({"result": "ok"}).encode()

    def urlopen(request, **_options):
        with state_lock:
            states["active"] += 1
            states["max_active"] = max(states["max_active"], states["active"])
            request_headers.append(request.get_header("User-agent"))
        entered.set()
        return Response()

    def second(client):
        second_started.set()
        return client._request({"COMMAND": "-31"})

    monkeypatch.setattr(horizons, "urlopen", urlopen)
    monkeypatch.setattr(horizons, "_NEXT_REQUEST", 0.0)
    monkeypatch.setattr(horizons, "_REQUEST_GAP_S", 0.0)
    first_client = HorizonsSpacecraftClient(str(tmp_path / "first"))
    second_client = HorizonsSpacecraftClient(str(tmp_path / "second"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_request = pool.submit(first_client._request, {"COMMAND": "MB"})
        try:
            assert entered.wait(3)
            second_request = pool.submit(second, second_client)
            assert second_started.wait(3)
            assert not second_request.done()
        finally:
            release.set()
        assert first_request.result(timeout=3) == second_request.result(timeout=3) == "ok"

    assert states["max_active"] == 1
    assert all("Antrack/" in value and "Antrack/issues" in value for value in request_headers)


def test_http_backoff_avoids_another_request_after_server_rate_limit(tmp_path, monkeypatch):
    calls = []

    def rate_limited(request, **_options):
        calls.append(request)
        raise HTTPError(request.full_url, 429, "rate limited", {"Retry-After": "120"}, None)

    monkeypatch.setattr(horizons, "urlopen", rate_limited)
    monkeypatch.setattr(horizons, "_NEXT_REQUEST", 0.0)
    client = HorizonsSpacecraftClient(str(tmp_path))
    with pytest.raises(HTTPError):
        client._request({"COMMAND": "MB"})
    with pytest.raises(TimeoutError):
        client._request({"COMMAND": "-31"})
    assert len(calls) == 1
