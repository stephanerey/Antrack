import json

import pytest

from antrack.core.application_config import load_application_settings
from antrack.core.time_config import TimeSettingsError, load_time_settings
from antrack.tracking.horizon import load_artificial_horizon
from antrack.utils import paths, settings_loader
from antrack.utils.settings_loader import (
    SettingsConflictError,
    SettingsJsonError,
    initialize_settings_profile,
    last_good_settings_path,
    load_settings,
    open_settings_snapshot,
    rebase_settings_changes,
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
    seed = '{"schema_version":1,"default":{"altitude":8},"observer":{"altitude":0,"name":"Old"}}'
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
    assert committed.settings["OBSERVER"] == {"name": "New", "altitude": 8}
    assert committed.raw_settings["OBSERVER"] == {"name": "New"}
    assert last_good_settings_path(path).read_text(encoding="utf-8") == newest.text


def test_three_way_merge_distinguishes_native_values_and_updates_to_inheritance(tmp_path):
    path = tmp_path / "local.json"
    path.write_text('{"schema_version":1,"default":{"altitude":0},"observer":{},"extension":{"key":"false"}}', encoding="utf-8")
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
