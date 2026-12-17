import json

import pytest

from antrack.core.application_config import load_application_settings
from antrack.core.time_config import TimeSettingsError, load_time_settings
from antrack.tracking.horizon import load_artificial_horizon
from antrack.utils import paths, settings_loader
from antrack.utils.settings_schema import observer_site_config
from antrack.utils.settings_loader import (
    SettingsConflictError,
    SettingsJsonError,
    initialize_settings_profile,
    last_good_settings_path,
    load_settings,
    open_settings_snapshot,
    rebase_settings_changes,
    repair_settings_profile,
    restore_last_good_profile,
    save_settings_batch,
    update_and_persist_setting,
)


def test_default_ini_and_qt_preferences_migrate_once_without_editing_legacy(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTRACK_CONFIG_PATH", raising=False)
    monkeypatch.setattr(paths, "get_repo_root", lambda: tmp_path)
    old = tmp_path / "settings.txt"
    original = (
        "# Site à préserver\n[DEFAULT]\nSITE = Genève\n[OBSERVER]\nNAME = %(SITE)s\n"
        "[TLE_GROUPS]\nWeather-Local = custom.tle\n[REFERENCES]\nREFERENCE_1_NAME = 007\n"
        "REFERENCE_1_AZIMUTH = 10\nREFERENCE_1_ELEVATION = 30\n"
        "[ARTIFICIAL_HORIZON]\nENABLED = yes\nPOINTS = 0,10\n  90,12\n"
        "[TIME_SYNC]\nSTART_WITH_WINDOWS = true\nSERVERS = [{\"address\": \"time.example.org\"}]\n"
        "[APPLICATION]\nSTART_WITH_WINDOWS = false\n[Site extension]\nPATH = %(SITE)s/data\n"
    ).encode("utf-8")
    old.write_bytes(original)
    preferences = {"Target/FavoritesV1": '{"Artificial Satellite": [["025544", "ISS"]], "Spacecraft": []}',
                   "noise_monitor/audio_device_id": "007", "noise_monitor/auto_scale_y": "false"}
    loaded = initialize_settings_profile(legacy_preferences=preferences)
    assert loaded.path == tmp_path / "config/settings.json"
    document = json.loads(loaded.path.read_bytes())
    assert document["observer"]["name"] == "Genève"
    assert document["references"]["reference_1_name"] == "007"
    assert document["tle_groups"] == {"weather-local": "custom.tle"}
    assert document["artificial_horizon"]["points"] == [[0, 10], [90, 12]]
    assert document["time_sync"]["servers"] == [{"address": "time.example.org"}]
    assert document["favorites"]["targets"]["Spacecraft"] == []
    assert document["favorites"]["targets"]["Artificial Satellite"][0]["query"] == "025544"
    assert document["noise_monitor"] == {"audio_device_id": "007", "auto_scale_y": False}
    before = load_settings(old)
    assert load_time_settings(loaded.settings) == load_time_settings(before)
    assert load_artificial_horizon(loaded.settings) == load_artificial_horizon(before)
    assert load_application_settings(loaded.settings) == load_application_settings(before)
    assert loaded.settings["SITE_EXTENSION"] == {"site": "Genève", "path": "Genève/data"}
    assert old.read_bytes() == original
    backup = loaded.path.parent / document["_migration"]["backup"]
    assert (backup / "settings.txt").read_bytes() == original
    assert json.loads((backup / "preferences.json").read_bytes()) == preferences
    assert initialize_settings_profile(legacy_preferences={"Target/FavoritesV1": "{}"}) == loaded


def test_explicit_ini_profiles_are_isolated_and_target_provenance_is_checked(tmp_path):
    old = tmp_path / "portable.ini"
    other = tmp_path / "portable.cfg"
    for path in (old, other):
        path.write_text("[OBSERVER]\nNAME=Portable\n", encoding="utf-8")
    snapshot = initialize_settings_profile(old, legacy_preferences={"Target/FavoritesV1": "{}"})
    assert snapshot.path == tmp_path / "config/portable.json"
    assert "FAVORITES" not in snapshot.settings
    assert initialize_settings_profile(snapshot.path) == snapshot
    with pytest.raises(SettingsConflictError, match="different profile"):
        initialize_settings_profile(other)


def test_opening_prepared_json_does_not_create_write_artifacts(tmp_path):
    path = tmp_path / "station.json"
    path.write_text('{"schema_version":1}', encoding="utf-8")
    assert initialize_settings_profile(path).path == path
    assert list(tmp_path.iterdir()) == [path]


def test_invalid_legacy_server_is_isolated_without_activating_time_sync(tmp_path):
    old = tmp_path / "station.ini"
    old.write_text("[TIME_SYNC]\nENABLED=true\nSERVERS=old malformed list\n", encoding="utf-8")
    migrated = initialize_settings_profile(old)
    assert migrated.document["time_sync"] == {"enabled": True}
    assert migrated.document["_migration"]["unconverted"] == {"time_sync": {"servers": "old malformed list"}}
    assert migrated.migration_notices
    with pytest.raises(TimeSettingsError):
        load_time_settings(migrated.settings)
    fixed = save_settings_batch(migrated, {"TIME_SYNC": {"SERVERS": [{"address": "time.example.org"}]}})
    assert "unconverted" not in fixed.document["_migration"]
    assert load_time_settings(fixed.settings).options.enabled


def test_migration_refuses_an_unintended_change_to_antenna_connection(tmp_path):
    old = tmp_path / "station.ini"
    original = b"[Axis_Driver]\nCOMPORT = COM999\n"
    old.write_bytes(original)
    with pytest.raises(SettingsJsonError, match="effective configuration for Antenna connection"):
        initialize_settings_profile(old)
    assert old.read_bytes() == original
    assert not (tmp_path / "config/station.json").exists()


@pytest.mark.parametrize("contents", [
    '{"schema_version":2}', '{"schema_version": 1, "observer": {"name": NaN}}',
    '{"schema_version":1, "POINTING_SERVER": {"port": 1e400}}',
    '{"schema_version":1, "observer": {"name": "one", "NAME": "two"}}',
    '{"schema_version":1, "observer": {"name": "one", "name": "two"}}',
    '{"schema_version":1, "observer": ',
])
def test_invalid_json_remains_untouched_and_is_never_reimported(tmp_path, contents):
    legacy = tmp_path / "station.ini"
    legacy.write_text("[OBSERVER]\nNAME=Old\n", encoding="utf-8")
    target = tmp_path / "config/station.json"
    target.parent.mkdir()
    target.write_text(contents, encoding="utf-8")
    with pytest.raises(SettingsJsonError, match="station.json"):
        initialize_settings_profile(legacy)
    assert target.read_text(encoding="utf-8") == contents


def test_json_three_way_merge_conflict_reset_and_last_good(tmp_path):
    path = tmp_path / "local.json"
    seed = ('{"schema_version":1,"default":{"altitude":8},'
            '"observer":{"latitude":0,"longitude":-1,"altitude":0,"name":"Old"}}')
    path.write_text(seed, encoding="utf-8")
    base = open_settings_snapshot(path)
    assert save_settings_batch(base, {}) is base
    assert path.read_text(encoding="utf-8") == seed

    runtime = load_settings(path)
    update_and_persist_setting(runtime, "OBSERVER", "NAME", "New", path)
    newest = open_settings_snapshot(path)
    assert runtime == newest.settings
    assert last_good_settings_path(path).read_text(encoding="utf-8") == seed
    with pytest.raises(SettingsConflictError, match="OBSERVER.NAME"):
        rebase_settings_changes(base, newest, {"OBSERVER": {"NAME": "Draft"}})
    edits = rebase_settings_changes(base, newest, {"OBSERVER": {"NAME": "New", "ALTITUDE": None}})
    assert edits == {"OBSERVER": {"ALTITUDE": None}}
    committed = save_settings_batch(newest, edits)
    assert committed.settings["OBSERVER"] == {"name": "New", "latitude": 0, "longitude": -1, "altitude": 8}
    assert committed.raw_settings["OBSERVER"] == {"name": "New", "latitude": "0", "longitude": "-1"}
    assert last_good_settings_path(path).read_text(encoding="utf-8") == newest.text


def test_three_way_merge_distinguishes_native_values_and_updates_to_inheritance(tmp_path):
    path = tmp_path / "local.json"
    path.write_text('{"schema_version":1,"default":{"altitude":0},"observer":{"latitude":0,"longitude":-1},'
                    '"extension":{"key":"false"}}', encoding="utf-8")
    base = open_settings_snapshot(path)
    external = save_settings_batch(base, {"DEFAULT": {"ALTITUDE": 10}, "EXTENSION": {"KEY": False}})
    with pytest.raises(SettingsConflictError, match="EXTENSION.KEY"):
        rebase_settings_changes(base, external, {"EXTENSION": {"KEY": "text"}})
    with pytest.raises(SettingsConflictError, match="OBSERVER.ALTITUDE"):
        rebase_settings_changes(base, external, {"OBSERVER": {"ALTITUDE": 12}})


def test_interrupted_json_migration_can_retry(monkeypatch, tmp_path):
    legacy = tmp_path / "station.txt"
    legacy.write_bytes(b"[OBSERVER]\nNAME = Station\n")
    target = tmp_path / "config/station.json"
    replace = settings_loader.os.replace

    def interrupt(staged, destination):
        if destination == target:
            raise OSError("transaction interrupted")
        replace(staged, destination)

    with monkeypatch.context() as failing:
        failing.setattr(settings_loader.os, "replace", interrupt)
        with pytest.raises(OSError, match="transaction interrupted"):
            initialize_settings_profile(legacy)
    assert not target.exists()
    assert legacy.read_bytes() == b"[OBSERVER]\nNAME = Station\n"
    assert initialize_settings_profile(legacy).settings["OBSERVER"]["name"] == "Station"


def test_rebase_keeps_an_independent_external_motion_setting_saved(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version":1,"antenna":{"az_speed_far_tracking":500,"el_tracking_error_threshold":0.05}}',
                    encoding="utf-8")
    base = open_settings_snapshot(path)
    path.write_text(base.text.replace("0.05", "0.03"), encoding="utf-8")
    latest = open_settings_snapshot(path)
    merged = rebase_settings_changes(base, latest, {"ANTENNA": {"AZ_SPEED_FAR_TRACKING": 450}})
    assert merged == {"ANTENNA": {"AZ_SPEED_FAR_TRACKING": 450}}
    assert save_settings_batch(latest, merged).settings["ANTENNA"] == {
        "az_speed_far_tracking": 450, "el_tracking_error_threshold": 0.03,
    }


def test_reset_of_last_effective_observer_coordinates_is_rejected_before_writing(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version":1,"observer":{"latitude":0,"longitude":-1,"altitude":0}}', encoding="utf-8")
    base = open_settings_snapshot(path)
    with pytest.raises(SettingsJsonError, match=r"observer\.latitude"):
        save_settings_batch(base, {"OBSERVER": {"LATITUDE": None, "LONGITUDE": None, "ALTITUDE": None}})
    with pytest.raises(SettingsJsonError, match=r"observer\.longitude"):
        save_settings_batch(base, {"OBSERVER": {"LONGITUDE": None}})
    assert path.read_text(encoding="utf-8") == base.text
    assert not last_good_settings_path(path).exists()


def test_upgrade_preserves_partial_legacy_observer_until_site_is_completed(tmp_path):
    old = tmp_path / "settings.ini"
    original = "[OBSERVER]\nNAME = Station\nLATITUDE = 45.5\n"
    old.write_text(original, encoding="utf-8")
    migrated = initialize_settings_profile(old)
    assert migrated.settings["OBSERVER"] == {"name": "Station", "latitude": 45.5}
    assert observer_site_config(migrated.settings) is None
    assert old.read_text(encoding="utf-8") == original

    reopened = open_settings_snapshot(migrated.path)
    saved = save_settings_batch(reopened, {"OBSERVER": {"NAME": "Station renamed"}})
    assert saved.settings["OBSERVER"] == {"name": "Station renamed", "latitude": 45.5}
    with pytest.raises(SettingsJsonError, match=r"observer\.altitude"):
        save_settings_batch(saved, {"OBSERVER": {"LONGITUDE": -1.5}})
    assert open_settings_snapshot(saved.path).text == saved.text
    completed = save_settings_batch(saved, {"OBSERVER": {"LONGITUDE": -1.5, "ALTITUDE": 0}})
    assert observer_site_config(completed.settings) == (45.5, -1.5, 0)


def test_invalid_present_coordinate_is_rejected_on_an_incomplete_site(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version":1,"observer":{"latitude":95}}', encoding="utf-8")
    with pytest.raises(SettingsJsonError, match=r"observer\.latitude"):
        open_settings_snapshot(path)


def test_invalid_external_threshold_cannot_replace_last_good_even_when_repaired(tmp_path):
    source = tmp_path / "station.ini"
    source.write_text("[ANTENNA]\nAZ_TRACKING_ERROR_THRESHOLD = 0.05\n", encoding="utf-8")
    initial = initialize_settings_profile(source)
    backup = last_good_settings_path(initial.path)
    initial_valid = backup.read_bytes()
    invalid = initial.path.read_text(encoding="utf-8").replace("0.05", '"oops"')
    initial.path.write_text(invalid, encoding="utf-8")
    for read in (open_settings_snapshot, load_settings, initialize_settings_profile):
        with pytest.raises(SettingsJsonError, match=r"antenna\.az_tracking_error_threshold.*finite"):
            read(initial.path)
    with pytest.raises(SettingsJsonError, match=r"antenna\.az_tracking_error_threshold"):
        update_and_persist_setting(initial.settings, "OBSERVER", "NAME", "New name", initial.path)
    assert initial.path.read_text(encoding="utf-8") == invalid
    assert backup.read_bytes() == initial_valid

    fixed = repair_settings_profile(initial.path, {"ANTENNA": {"AZ_TRACKING_ERROR_THRESHOLD": 0.06}})
    assert fixed.settings["ANTENNA"]["az_tracking_error_threshold"] == 0.06
    assert backup.read_bytes() == initial_valid
    assert next(initial.path.parent.glob("station.json.damaged-*")).read_text(encoding="utf-8") == invalid


def test_restore_after_unreadable_json_preserves_the_damaged_file(tmp_path):
    source = tmp_path / "station.ini"
    source.write_text("[ANTENNA]\nAZ_TRACKING_ERROR_THRESHOLD = 0.05\n", encoding="utf-8")
    initial = initialize_settings_profile(source)
    original = initial.path.read_bytes()
    damaged = b"\xff\x00invalid encoding"
    initial.path.write_bytes(damaged)
    with pytest.raises(SettingsJsonError, match="recovery copy"):
        initialize_settings_profile(source)
    assert initial.path.read_bytes() == damaged
    archive = restore_last_good_profile(initial.path)
    assert archive.read_bytes() == damaged
    assert initial.path.read_bytes() == original
    assert initialize_settings_profile(source) == initial


def test_json_save_detects_external_replacement_during_atomic_write(monkeypatch, tmp_path):
    path = tmp_path / "settings.json"
    original = b'{"schema_version":1,"observer":{"name":"Station"}}\n'
    later = b'{"schema_version":1,"observer":{"name":"External"}}\n'
    path.write_bytes(original)
    snapshot = open_settings_snapshot(path)
    sync = settings_loader.os.fsync

    def external_update(descriptor):
        sync(descriptor)
        path.write_bytes(later)

    monkeypatch.setattr(settings_loader.os, "fsync", external_update)
    with pytest.raises(SettingsConflictError, match="changed on disk"):
        save_settings_batch(snapshot, {"OBSERVER": {"NAME": "Local edit"}})
    assert path.read_bytes() == later
    assert last_good_settings_path(path).read_bytes() == original


def test_startup_offers_profile_recovery_before_opening_services(monkeypatch, tmp_path):
    from antrack import main

    path = tmp_path / "settings.json"
    path.write_text('{"schema_version":1,"antenna":{"az_tracking_error_threshold":"oops"}}', encoding="utf-8")
    monkeypatch.setattr(main.sys, "argv", ["antrack", "--settings", str(path)])
    monkeypatch.setattr(main, "initialize_user_profile", lambda: None)
    monkeypatch.setattr(main, "_configure_logging", lambda: None)

    def unexpected(*_args, **_kwargs):
        pytest.fail("Startup attempted to initialize the antenna or workers during recovery")

    monkeypatch.setattr(main, "load_antenna_connection_config", unexpected)
    monkeypatch.setattr(main, "ThreadManager", unexpected)
    offers = []
    monkeypatch.setattr(main, "_offer_profile_recovery", lambda *args: offers.append(args))
    assert main.main() == 1
    [(offered_path, message, qt_args)] = offers
    assert offered_path == path
    assert "antenna.az_tracking_error_threshold" in message
    assert qt_args == []
