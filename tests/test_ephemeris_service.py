import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from PyQt5.QtWidgets import QApplication
from skyfield.constants import AU_KM

from antrack.gui.ephemeris_qt import EphemerisQtAdapter
from antrack.tracking.ephemeris_service import EphemerisService, SimpleSignal
from antrack.tracking.horizon import ArtificialHorizon


class RecordingThreadManager:
    def __init__(self):
        self.started = []
        self.start_calls = []
        self.stopped = []
        self._running = set()
        self.worker = SimpleNamespace(abort=False)

    def start_thread(self, name, func, *args, **kwargs):
        self.start_calls.append(name)
        if name not in self._running:
            self._running.add(name)
            self.started.append(name)
        return None

    def stop_thread(self, name):
        self._running.discard(name)
        self.stopped.append(name)

    def get_worker(self, name):
        return self.worker if name in self._running else None


def _lightweight_ephem_service(thread_manager):
    service = EphemerisService.__new__(EphemerisService)
    service.thread_manager = thread_manager
    service.observer = SimpleNamespace(timescale=SimpleNamespace(now=lambda: SimpleNamespace(tt=1.0)))
    service.planets = object()
    service.logger = None
    service.pose_updated = SimpleSignal()
    service._thread_name = "EphemerisLoop"
    service._state_lock = threading.RLock()
    service._wakeup = threading.Event()
    service._workers = {}
    service._targets = {}
    service._target_revision = 0
    service._next_run_at = {}
    service._data_refresh_lock = threading.Lock()
    service._next_data_refresh_check = 0.0
    service._hip_df = None
    service._hip_lock = threading.Lock()
    service._star_cache = {}
    service._radio_cache = {}
    service._pass_cache = {}
    service._primary_pass_job = None
    service._tle_repo = None
    service._rs_catalog = None
    service._sc_repo = None
    return service


def test_ephemeris_service_throttles_background_data_refresh_checks():
    thread_manager = RecordingThreadManager()
    service = _lightweight_ephem_service(thread_manager)

    assert service.schedule_data_refresh() is True
    assert service.schedule_data_refresh() is False
    assert thread_manager.start_calls == ["EphemerisDataRefresh"]


def test_ephemeris_service_reuses_single_worker_for_multiple_objects():
    thread_manager = RecordingThreadManager()
    service = _lightweight_ephem_service(thread_manager)

    service.start_object("one", "Solar System", "Sun", interval=0.5)
    service.start_object("two", "Star", "Polaris", interval=0.5)
    service.start_object("three", "Artificial Satellite", "ISS", interval=0.5)

    assert thread_manager.started == ["EphemerisLoop"]
    assert sorted(service._targets.keys()) == ["one", "three", "two"]


def test_ephemeris_service_stop_all_keeps_shared_worker_alive():
    thread_manager = RecordingThreadManager()
    service = _lightweight_ephem_service(thread_manager)

    service.start_object("primary", "Solar System", "Sun", interval=0.1)
    service.start_object("secondary", "Star", "Sirius", interval=0.5)
    service.stop_all()

    assert service._targets == {}
    assert service._workers == {}
    assert thread_manager.stopped == []
    assert thread_manager._running == {"EphemerisLoop"}


def test_ephemeris_service_same_target_always_ensures_loop_is_running():
    thread_manager = RecordingThreadManager()
    service = _lightweight_ephem_service(thread_manager)

    service.start_object("primary", "Solar System", "Sun", interval=0.1)
    revision = service._snapshot_active_targets()["primary"]["revision"]
    service._pass_cache["primary"]["last_tt"] = 10.0
    thread_manager._running.clear()
    service.start_object("primary", "Solar System", "Sun", interval=0.1)

    assert thread_manager.start_calls == ["EphemerisLoop", "EphemerisLoop"]
    assert thread_manager.started == ["EphemerisLoop", "EphemerisLoop"]
    assert service.is_current_target("primary", revision)
    assert service._pass_cache["primary"]["last_tt"] == 10.0


def test_ephemeris_service_compute_wakeup_timeout_uses_true_next_due():
    thread_manager = RecordingThreadManager()
    service = _lightweight_ephem_service(thread_manager)

    assert service._compute_wakeup_timeout(None, now_monotonic=10.0) == 0.5
    assert service._compute_wakeup_timeout(10.4, now_monotonic=10.0) == pytest.approx(0.4)
    assert service._compute_wakeup_timeout(12.0, now_monotonic=10.0) == 0.5


@pytest.mark.parametrize(
    ("coordinates", "horizons_range", "expected_km", "expected_au"),
    [
        ((1.0, 2.0), 2.5, 2.5 * AU_KM, 2.5),
        ((1.0, 2.0), None, None, None),
        ((1.0, 2.0), float("nan"), None, None),
        (None, None, 5.0, 5.0 / AU_KM),
    ],
)
def test_spacecraft_payload_delivers_geocentric_range_without_using_the_synthetic_star_distance(
    coordinates, horizons_range, expected_km, expected_au,
):
    service = _lightweight_ephem_service(RecordingThreadManager())
    when = datetime(2026, 12, 9, tzinfo=UTC)
    range_requests = []
    spice_requests = []

    def cached_range(name, instant):
        range_requests.append((name, instant))
        return horizons_range

    def spice_position(name, instant):
        spice_requests.append((name, instant))
        return 3.0, 4.0, 0.0

    service._sc_repo = SimpleNamespace(
        cached_radec_at=lambda name, instant: coordinates,
        horizons=SimpleNamespace(cached_range_au_at=cached_range),
        position_earth_centered_at=spice_position,
    )
    synthetic_distance = SimpleNamespace(km=1000 * AU_KM, au=1000)
    apparent = SimpleNamespace(
        altaz=lambda: (SimpleNamespace(degrees=15.0), SimpleNamespace(degrees=45.0), synthetic_distance),
        radec=lambda: (SimpleNamespace(hours=1.0), SimpleNamespace(degrees=2.0), synthetic_distance),
    )
    service._vantage = lambda: SimpleNamespace(at=lambda t: SimpleNamespace(
        observe=lambda star: SimpleNamespace(apparent=lambda: apparent),
    ))

    pose = service._compute_payload("Spacecraft", "BepiColombo", SimpleNamespace(utc_datetime=lambda: when))

    assert (pose["az"], pose["el"]) == (45.0, 15.0)
    assert (pose["dist_km"], pose["dist_au"]) == (expected_km, expected_au)
    requested = [("BepiColombo", when)]
    assert range_requests == (requested if coordinates is not None else [])
    assert spice_requests == (requested if coordinates is None else [])


def test_spacecraft_pass_does_not_link_events_across_a_coverage_gap():
    from skyfield.api import load

    service = _lightweight_ephem_service(RecordingThreadManager())
    timescale = load.timescale(builtin=True)
    service.observer.timescale = timescale
    times = timescale.utc(2026, 12, 9, range(7))
    service._build_time_array = lambda *_args: times
    service._altitude_series = lambda *_args: [-3.0, 8.0, None, 30.0, 25.0, -5.0, None]

    info = service._compute_pass_info("Spacecraft", "BepiColombo", times[3])

    assert info["visible_now"]
    assert info["aos_utc"] is None
    assert info["dur_str"] is None
    assert times[4].tt < info["los_tt"] < times[5].tt


def test_no_rise_status_requires_full_coverage_for_the_next_day():
    from skyfield.api import load

    service = _lightweight_ephem_service(RecordingThreadManager())
    timescale = load.timescale(builtin=True)
    service.observer.timescale = timescale
    times = timescale.utc(2026, 12, 9, range(30))
    service._build_time_array = lambda *_args: times
    elevations = [-20.0] * len(times)
    service._altitude_series = lambda *_args: elevations

    def forecast():
        return service._compute_pass_info("Spacecraft", "Voyager 2", times[2])

    complete = forecast()
    assert complete["pass_status"] == "below_horizon_all_day"
    assert complete["aos_utc"] is None

    elevations[8] = None
    assert forecast()["pass_status"] is None


def test_horizon_masks_visibility_in_live_and_catalog_pose_without_changing_angles(monkeypatch):
    from skyfield.api import load, wgs84

    service = _lightweight_ephem_service(RecordingThreadManager())
    service.observer = SimpleNamespace(timescale=load.timescale(builtin=True), topocentric=wgs84.latlon(48, 7))
    service.horizon_profile = ArtificialHorizon(((0, -5), (180, 25)))
    received = []
    service.pose_updated.connect(lambda key, payload: received.append(payload))
    monkeypatch.setattr(EphemerisService, "_compute_payload", lambda *_args: {"az": 180.0, "el": 12.0})

    service.start_object("primary", "Solar System", "Sun")
    selected = service._snapshot_active_targets()["primary"]
    service._step_object("primary", selected, t_now=SimpleNamespace(tt=0.0))
    catalog_pose = service.browse_pose("Solar System", "Sun")

    for pose in (received[0], catalog_pose):
        assert (pose["az"], pose["el"]) == (180.0, 12.0)
        assert pose["visible_now"] is False
        assert pose["horizon_el_deg"] == 25.0
        assert pose["clearance_deg"] == -13.0
    assert service.visibility_at(0.0, -1.0)["visible_now"] is False
    assert service.visibility_at(None, 12.0)["visible_now"] is None


def test_pass_info_crosses_an_azimuth_mask_and_excludes_blocked_elevation_from_peak():
    from skyfield.api import load

    service = _lightweight_ephem_service(RecordingThreadManager())
    service.horizon_profile = ArtificialHorizon(((0, 5), (90, 5), (180, 25), (270, 5)))
    timescale = load.timescale(builtin=True)
    service.observer.timescale = timescale
    times = timescale.utc(2026, 12, 9, range(6))
    service._build_time_array = lambda *_args: times
    service._az_el_series = lambda *_args: ([0, 90, 180, 270, 0, 90], [0, 15, 22, 25, 20, 1])

    info = service._compute_pass_info("Spacecraft", "Probe", times[1])

    assert info["visible_now"] is True
    assert info["max_el_deg"] == 15
    assert info["aos_tt"] == pytest.approx(times[0].tt + (1 / 3) / 24, abs=1e-8, rel=0)
    assert info["los_tt"] == pytest.approx(times[1].tt + (10 / 13) / 24, abs=1e-8, rel=0)
    assert info["next_aos_tt"] == pytest.approx(times[2].tt + (3 / 23) / 24, abs=1e-8, rel=0)
    assert info["dur_str"] is not None


def test_alternate_observer_uses_its_profile_and_requires_spice_for_spacecraft():
    from skyfield.api import load, wgs84

    service = _lightweight_ephem_service(RecordingThreadManager())
    timescale = load.timescale(builtin=True)
    service.observer = SimpleNamespace(timescale=timescale, topocentric=wgs84.latlon(48, 7))
    service.horizon_profile = ArtificialHorizon(((0, 5),))
    service._sc_repo = SimpleNamespace(
        horizons=SimpleNamespace(cached_track=lambda *_args: pytest.fail("alternate observer used angle-only Horizons")),
        cached_spice_positions=lambda name, times: [None] * len(times),
    )
    alternate = service.for_preview_observer(
        "Spacecraft", longitude_deg=12, latitude_deg=65, elevation_m=200,
        horizon_profile=ArtificialHorizon(((0, 20),)),
    )
    assert alternate.observer.topocentric.latitude.degrees == 65
    assert service.observer.topocentric.latitude.degrees == 48
    assert alternate.visibility_at(60.0, 10.0)["visible_now"] is False
    assert service.visibility_at(60.0, 10.0)["visible_now"] is True
    assert alternate.cached_spacecraft_az_el("Probe", timescale.utc(2026, 12, 9)) == ([None], [None])


def test_ephemeris_service_step_object_emits_single_merged_payload_when_pass_info_due():
    thread_manager = RecordingThreadManager()
    service = _lightweight_ephem_service(thread_manager)
    received = []
    service.pose_updated.connect(lambda key, payload: received.append((key, payload)))
    service._compute_payload = lambda obj_type, name, t_now: {"az": 1.0, "el": 2.0}
    service._compute_pass_info = lambda obj_type, name, t_now: {"next_event": "AOS"}
    service.start_object("primary", "Solar System", "Sun")
    selected = service._snapshot_active_targets()["primary"]
    calculated_at = datetime(2026, 12, 8, tzinfo=UTC)

    service._step_object(
        "primary",
        selected,
        t_now=SimpleNamespace(tt=10.0, utc_datetime=lambda: calculated_at),
    )

    assert received == [(
        "primary",
        {
            "az": 1.0,
            "el": 2.0,
            "name": "Sun",
            "object_type": "Solar System",
            "calculated_at": calculated_at,
            "_target_revision": selected["revision"],
            "visible_now": True,
            "horizon_el_deg": 0.0,
            "clearance_deg": 2.0,
            "el_now_deg": 2.0,
            "next_event": "AOS",
            "pass_status": None,
        },
    )]


def test_ephemeris_service_reuses_cached_pass_info_until_event_boundary():
    thread_manager = RecordingThreadManager()
    service = _lightweight_ephem_service(thread_manager)
    received = []
    compute_pass_calls = []
    service.pose_updated.connect(lambda key, payload: received.append((key, payload)))
    service._compute_payload = lambda obj_type, name, t_now: {"az": 1.0, "el": 2.0}

    def _compute_pass_info(obj_type, name, t_now):
        compute_pass_calls.append((obj_type, name, float(t_now.tt)))
        return {
            "visible_now": False,
            "el_now_deg": -1.0,
            "aos_tt": 20.0,
            "los_tt": 30.0,
            "dur_str": "10m",
            "max_el_deg": 42.0,
            "max_el_time_utc": "2026-07-07 12:00:00",
            "aos_utc": "2026-07-07 11:50:00",
            "los_utc": "2026-07-07 12:00:00",
            "max_tt": 25.0,
        }

    service._compute_pass_info = _compute_pass_info

    service.start_object("primary", "Solar System", "Sun")
    selected = service._snapshot_active_targets()["primary"]
    service._step_object("primary", selected, t_now=SimpleNamespace(tt=10.0))
    service._step_object("primary", selected, t_now=SimpleNamespace(tt=15.0))

    assert len(compute_pass_calls) == 1
    assert received[-1][1]["visible_now"] is True
    assert received[-1][1]["el_now_deg"] == 2.0
    assert received[-1][1]["los_tt"] == 30.0


def test_ephemeris_service_discards_old_pass_after_switching_back_to_same_target():
    service = _lightweight_ephem_service(RecordingThreadManager())
    service.start_object("primary", "Solar System", "Sun")
    old_selection = service._snapshot_active_targets()["primary"]
    received = []
    service.pose_updated.connect(lambda key, payload: received.append(payload))
    service._compute_payload = lambda obj_type, name, t_now: {"az": t_now.tt, "el": 2.0}

    def compute_pass_info(obj_type, name, t_now):
        if t_now.tt == 10.0:
            service.start_object("primary", "Solar System", "Moon")
            service.start_object("primary", "Solar System", "Sun")
            current = service._snapshot_active_targets()["primary"]
            service._step_object("primary", current, t_now=SimpleNamespace(tt=11.0))
            return {"next_event": "old pass"}
        return {"next_event": "current pass"}

    service._compute_pass_info = compute_pass_info
    service._step_object("primary", old_selection, t_now=SimpleNamespace(tt=10.0))

    assert not service.is_current_target("primary", old_selection["revision"])
    assert [(pose["az"], pose["next_event"]) for pose in received] == [(11.0, "current pass")]
    assert service._pass_cache["primary"]["payload"]["next_event"] == "current pass"


def test_live_pose_does_not_wait_for_forecast_and_ignores_superseded_result():
    from concurrent.futures import Future

    manager = RecordingThreadManager()
    service = _lightweight_ephem_service(manager)
    jobs = []
    poses = []
    service._compute_payload = lambda obj_type, name, t_now: {"az": t_now.tt, "el": 42.0}
    service.pose_updated.connect(lambda _, payload: poses.append(payload))

    def submit(func, obj_type, name, *, include_pass):
        assert func == service.browse_pose and include_pass
        future = Future()
        future.set_running_or_notify_cancel()
        jobs.append((name, future))
        return future

    manager.submit_task = submit

    def step(tt):
        current = service._snapshot_active_targets()["primary"]
        service._step_object("primary", current, t_now=SimpleNamespace(tt=tt), defer_pass=True)

    service.start_object("primary", "Solar System", "Sun")
    step(10.0)
    step(10.1)
    assert [pose["az"] for pose in poses] == [10.0, 10.1]
    assert len(jobs) == 1

    service.start_object("primary", "Solar System", "Moon")
    step(10.2)
    jobs[0][1].set_result({"los_tt": 20.0})
    step(10.3)
    assert poses[-1]["name"] == "Moon"
    assert "los_tt" not in poses[-1]
    assert [name for name, _ in jobs] == ["Sun", "Moon"]

    jobs[1][1].set_result({"los_tt": 30.0, "az": -10.0, "el": -20.0, "data_error": "old pose"})
    step(10.4)
    assert poses[-1]["los_tt"] == 30.0
    assert poses[-1]["az"] == 10.4
    assert poses[-1]["el"] == 42.0 and "data_error" not in poses[-1]


def test_ephemeris_qt_adapter_discards_pose_superseded_while_queued(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    service = _lightweight_ephem_service(RecordingThreadManager())
    adapter = EphemerisQtAdapter(service)
    received = []
    adapter.pose_updated.connect(lambda key, payload: received.append((key, payload)))

    service.start_object("primary", "Solar System", "Sun")
    old_selection = service._snapshot_active_targets()["primary"]
    service.pose_updated.emit("primary", {"az": 1.0, "_target_revision": old_selection["revision"]})
    service.start_object("primary", "Solar System", "Moon")
    service.start_object("primary", "Solar System", "Sun")
    current = service._snapshot_active_targets()["primary"]
    service.pose_updated.emit("primary", {"az": 2.0, "_target_revision": current["revision"]})
    app.processEvents()

    assert received == [("primary", {"az": 2.0})]


def test_ephemeris_clock_jump_keeps_targets_and_discards_queued_poses_and_pass(monkeypatch):
    from concurrent.futures import Future

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    manager = RecordingThreadManager()
    service = _lightweight_ephem_service(manager)
    adapter = EphemerisQtAdapter(service)
    received = []
    adapter.pose_updated.connect(lambda key, payload: received.append((key, payload)))
    service._compute_payload = lambda obj_type, name, t_now: {"az": t_now.tt, "el": 42.0}

    service.start_object("primary", "Solar System", "Sun", interval=0.1)
    service.start_object("secondary", "Solar System", "Moon", interval=0.5)
    old = service._snapshot_active_targets()
    old_forecast = Future()
    old_forecast.set_running_or_notify_cancel()
    new_forecast = Future()
    manager.submit_task = lambda *_, **__: new_forecast
    service._primary_pass_job = (old["primary"]["revision"], None, 10.0, old_forecast)
    service._pass_cache["primary"].update(last_tt=10.0, refresh_after_tt=30.0, payload={"los_tt": 30.0})
    service._next_run_at["primary"] = 60.0
    precision_cache = object()
    service._precision_cache = precision_cache
    for key, selection in old.items():
        service.pose_updated.emit(key, {"az": -1.0, "_target_revision": selection["revision"]})

    service.invalidate_clock()
    app.processEvents()
    assert not received
    assert service._precision_cache is precision_cache
    assert service._next_run_at == {"primary": 0.0, "secondary": 0.0}
    current = service._snapshot_active_targets()
    for key, selection in old.items():
        assert not service.is_current_target(key, selection["revision"])
        assert current[key]["name"] == selection["name"]
        assert current[key]["interval"] == selection["interval"]
        assert service._pass_cache[key]["last_tt"] == 0.0

    old_forecast.set_result({"los_tt": 30.0})
    service._step_object("primary", current["primary"], t_now=SimpleNamespace(tt=5.0), defer_pass=True)
    new_forecast.set_result({"los_tt": 7.0})
    service._step_object("primary", current["primary"], t_now=SimpleNamespace(tt=5.1), defer_pass=True)
    app.processEvents()
    assert [(payload["az"], payload.get("los_tt")) for _, payload in received] == [(5.0, None), (5.1, 7.0)]
