"""Cross-check custom sources through the actual ephemeris and target selection paths."""

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import skyfield
from skyfield.api import load_file

from antrack.gui.target_categories import TARGET_CATEGORIES
from antrack.gui.target_table import _catalog_rows, custom_entry
from antrack.gui.tracking_ui import TrackingUiMixin
from antrack.tracking.custom_objects import CustomObject
from antrack.tracking.custom_tracking import CustomTargets, KAMO, TIANWEN
from antrack.tracking.ephemeris_service import EphemerisService
from antrack.tracking.horizons_precision import PrecisionSample
from antrack.tracking.observer import Observer


@pytest.fixture
def service(tmp_path, monkeypatch):
    # The small test kernel included in Skyfield covers this date. Never fetch data.
    bsp = Path(skyfield.__file__).parent / "tests/data/de430-2015-03-02.bsp"
    if not bsp.exists():
        pytest.skip("Skyfield sample kernel unavailable")
    planets = load_file(str(bsp))
    observer = Observer()
    observer.create_observer("Test", 0, 45, 0, planets["earth"])
    ts = observer.timescale
    monkeypatch.setattr(ts, "now", lambda: ts.utc(2015, 3, 2, 12))
    monkeypatch.setattr(EphemerisService, "schedule_data_refresh", lambda self: False)
    manager = SimpleNamespace(start_thread=lambda *args: None)
    svc = EphemerisService(manager, observer, planets, tle_dir=tmp_path / "tle",
                           spacecraft_dir=tmp_path / "spacecraft", radiosrc_dir=tmp_path / "radio")
    svc.custom_targets = CustomTargets(tmp_path / "settings.json", svc._sc_repo)
    monkeypatch.setattr(svc, "queue_spacecraft_refresh", Mock())
    yield svc
    svc.close_spacecraft_refresh()
    planets.close()


@pytest.mark.parametrize("category", [kind for kind, _ in TARGET_CATEGORIES])
def test_category_does_not_control_direction_source(service, category, monkeypatch):
    monkeypatch.setattr(service, "star_catalog_entries", lambda: ())
    monkeypatch.setattr(service, "data_status", lambda *args: {})
    obj = CustomObject("Alignment", category, "azel", az_deg=22.7, el_deg=12.4)
    service.custom_targets.store.save(obj)
    _, _, rows, _ = _catalog_rows(service, category, "")
    assert custom_entry(obj) in rows
    preview = service.browse_pose(category, obj.query, include_pass=True)
    assert (preview["az"], preview["el"]) == (22.7, 12.4)
    assert preview["visible_now"] and preview["doppler"]["factor"] is None
    service.queue_spacecraft_refresh.assert_not_called()


def test_equatorial_motion_matches_pass_series_and_retains_negative_zero(service):
    obj = CustomObject("Direction", "Spacecraft", "radec", ra_hours=23.75, dec_deg=-0.25)
    service.custom_targets.store.save(obj)
    ts = service.observer.timescale
    t = ts.now()
    pose = service._compute_payload(obj.category, obj.query, t)
    az, el = service._az_el_series(obj.category, obj.query, ts.tt_jd([float(t.tt), float(t.tt) + 1 / 24]))
    assert pose["az"] == pytest.approx(az[0])
    assert pose["el"] == pytest.approx(el[0])
    assert abs(az[1] - az[0]) > 1
    assert pose["dec_degrees"] == -0.25
    assert pose.get("dist_km") is None
    assert service.browse_pose(obj.category, obj.query)["az"] == pytest.approx(az[0])
    assert service._compute_pass_info(obj.category, obj.query, t)["los_utc"]


def test_horizons_alias_uses_range_and_expires_without_disabling_asteroid(service, monkeypatch):
    client = service._sc_repo.horizons
    assert client.target_id(TIANWEN.query) == client.target_id(KAMO.query) == "469219;"
    t = service.observer.timescale.now()
    jd = t.utc_datetime().timestamp() / 86400 + 2440587.5
    response = f"Target body name: Kamo\n$$SOE\n{jd-1},,,190,25,0.12,0\n{jd+1},,,190,25,0.12,0\n$$EOE"
    monkeypatch.setattr(client, "_request", lambda params: response)
    assert client.check_target("469219;") == "Kamo"
    client._download_track("469219;", t.utc_datetime())
    pose = service._compute_payload("Spacecraft", TIANWEN.query, t)
    asteroid = service.browse_pose("Solar System", KAMO.query)
    assert pose["approximate"] and not asteroid["approximate"]
    assert pose["az"] == asteroid["az"]
    assert pose["distance_reference"] == "topocentric"
    az, el = service.cached_spacecraft_az_el(TIANWEN.query, t)
    assert (pose["az"], pose["el"]) == pytest.approx((az[0], el[0]))
    assert client.ensure_forecast(KAMO.query, t.utc_datetime(), t.utc_datetime() + timedelta(days=1))
    expiry = service.observer.timescale.utc(2027, 4, 1)
    expired = service._compute_payload("Spacecraft", TIANWEN.query, expiry)
    assert expired["az"] is None and "Expired" in expired["data_error"]
    assert not KAMO.expired(expiry.utc_datetime())


def test_station_sample_and_doppler_are_marked_approximate_without_suppressing_refresh(service):
    sample = PrecisionSample(12, 5, 28, 12, 0.1, 0.8)
    service._live_range_rate_cache = Mock()
    service._live_range_rate_cache.sample_at.return_value = sample
    service._horizons_doppler_cache = None
    service._occultation_cache = None
    service.start_object("primary", TIANWEN.category, TIANWEN.query)
    messages = []
    service.pose_updated.connect(lambda key, msg: messages.append(msg))
    service._step_object("primary", service._targets["primary"])
    assert messages[-1]["az"] == 28
    assert messages[-1]["doppler"]["quality"] == "approximate"
    service._live_range_rate_cache.queue_refresh.assert_called_once()


def test_expiry_stops_motion_and_invalidates_the_prior_target():
    ui = Mock()
    ui._manual_setpoint_mode = False
    ui._active_catalog_target = custom_entry(TIANWEN)
    ui._tracking_start_request = None
    ui.tracker.is_running.return_value = True
    ui.tracked_object.az_set, ui.tracked_object.el_set = 15, 20
    ui.telemetry = None
    ui.telemetry_ready = False
    TrackingUiMixin._on_pose_updated(ui, "primary", {
        "name": TIANWEN.query, "object_type": TIANWEN.category, "custom_source": "horizons",
        "data_error": "Expired ephemeris", "el": None, "az": None,
    })
    ui._stop_tracking_loop_from_ui.assert_called_once()
    assert ui.tracked_object.az_set is None and ui.tracked_object.el_set is None
    ui.logger.error.assert_not_called()


def test_unexpected_error_is_reported_instead_of_retaining_a_valid_setpoint(service, monkeypatch):
    obj = CustomObject("Alignment", "Star", "azel", az_deg=15, el_deg=25)
    service.custom_targets.store.save(obj)
    service.start_object("primary", obj.category, obj.query)
    messages = []
    service.pose_updated.connect(lambda key, msg: messages.append(msg))
    monkeypatch.setattr(service.custom_targets, "pose", Mock(side_effect=RuntimeError("source error")))
    service._step_object("primary", service._targets["primary"])
    assert messages[-1]["data_error"] and messages[-1]["az"] is None
    assert messages[-1]["_target_revision"] == service._targets["primary"]["revision"]


def test_corrupt_profile_keeps_builtins_and_preserves_input(tmp_path):
    path = tmp_path / "custom_objects.json"
    path.write_text("invalid", encoding="utf-8")
    targets = CustomTargets(tmp_path / "settings.json", None)
    assert targets.get(TIANWEN.query) == TIANWEN
    assert targets.load_error and targets.store is None
    assert path.read_text(encoding="utf-8") == "invalid"


def test_solar_map_uses_display_names_and_only_current_vector_sources(service):
    sky = service.solar_system_ephemeris()
    targets = service.custom_targets
    direction = CustomObject("Beam", "Spacecraft", "radec", ra_hours=12, dec_deg=30)
    targets.store.save(direction)
    when = service.observer.timescale.now().utc_datetime()
    labels = targets.map_labels(when)
    assert direction.query not in labels
    assert "Tianwen-2" in labels[TIANWEN.query]
    assert sky._target_id(labels[TIANWEN.query], when) == "469219;"
    assert sky._target_id(labels[KAMO.query], when) == "469219;"
    assert TIANWEN.query not in targets.map_labels(when.replace(year=2028))


def test_manual_horizons_reads_cache_without_requesting_automatic_updates(service, monkeypatch):
    obj = CustomObject("Manual", "Spacecraft", "horizons", target_id="-31", automatic_update=False)
    service.custom_targets.store.save(obj)
    service.custom_targets.sync()
    client = service._sc_repo.horizons
    queue = Mock()
    monkeypatch.setattr(client, "queue_tracks", queue)
    EphemerisService.queue_spacecraft_refresh(service, [obj.query])
    queue.assert_not_called()
    service.browse_pose("Spacecraft", obj.query)
    service.queue_spacecraft_refresh.assert_not_called()
    assert client.target_id(obj.query) == "-31"
    monkeypatch.setattr(client, "check_target", lambda uid: "Voyager 1")
    refresh = Mock()
    monkeypatch.setattr(client, "refresh_target", refresh)
    assert "Voyager 1" in service.custom_targets.check(service, obj)
    refresh.assert_called_once_with("-31")
