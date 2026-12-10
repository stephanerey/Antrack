import configparser

import pytest

from antrack.utils import settings_loader
from antrack.utils.settings_loader import (
    SettingsConflictError,
    load_settings,
    open_settings_snapshot,
    persist_setting_value,
    preview_settings_batch,
    save_settings_batch,
    update_and_persist_setting,
)


def test_batch_preserves_comments_sections_case_and_newline_format(tmp_path, monkeypatch):
    path = tmp_path / "operator-settings.txt"
    original = (
        "\ufeff# Station options\r\n"
        "[DEFAULT]\r\n"
        "Base = station\r\n\r\n"
        "[Observer]\r\n"
        "# In decimal degrees\r\n"
        "Latitude_Deg :  49.12  \r\n"
        "Longitude_Deg= 12\r\n\r\n"
        "[Extension]\r\n"
        "; Keep unknown options and interpolation\r\n"
        "LocalPath = %(Base)s/data\r\n"
        "Notes=first\r\n"
        "    second\r\n"
    )
    path.write_bytes(original.encode("utf-8"))
    monkeypatch.setenv("ANTRACK_CONFIG_PATH", str(path))
    snapshot = open_settings_snapshot()
    assert snapshot.path == path.resolve()
    assert snapshot.raw_settings["Extension"] == {"LocalPath": "%(Base)s/data", "Notes": "first\nsecond"}
    assert snapshot.settings == load_settings()
    assert snapshot.settings["Extension"]["localpath"] == "station/data"

    changes = {"observer": {"LATITUDE_DEG": 48.42, "longitude_deg": 13}}
    preview = preview_settings_batch(snapshot, changes)
    assert path.read_bytes() == original.encode("utf-8")
    saved = save_settings_batch(snapshot, changes)

    assert saved == preview == open_settings_snapshot()
    assert saved.settings["Observer"]["latitude_deg"] == 48.42
    assert saved.settings["Observer"]["longitude_deg"] == 13
    expected = original.replace("49.12", "48.42").replace("Longitude_Deg= 12", "Longitude_Deg= 13")
    assert path.read_bytes() == expected.encode("utf-8")


def test_batch_adds_settings_and_keeps_comments_around_multiline_value(tmp_path):
    path = tmp_path / "settings.txt"
    path.write_bytes(
        b"[Existing]\nNotes = first\n; preserve this annotation\n  second\n\n"
        b"# Kept between sections\n[Library]\nPort=9000"
    )
    snapshot = open_settings_snapshot(path)
    updated = save_settings_batch(
        snapshot, {"Existing": {"notes": "revised\nfollowing", "NewSetting": True}, "New section": {"Limit": 42}}
    )

    assert updated.raw_settings["Existing"] == {"Notes": "revised\nfollowing", "NewSetting": "true"}
    assert updated.settings["Existing"]["newsetting"] == "true"
    assert updated.settings["New section"]["limit"] == 42
    assert b"; preserve this annotation\n  following\nNewSetting = true\n\n# Kept between sections" in path.read_bytes()
    assert b"[Library]\nPort=9000\n\n[New section]\nLimit = 42\n" in path.read_bytes()


def test_quick_save_reuses_writer_and_updates_memory_after_disk_success(tmp_path, monkeypatch):
    path = tmp_path / "settings.txt"
    original = b"[Sdr]\n# Keep gain explanation\nRf_Gain = 5\nOther = keep\n"
    path.write_bytes(original)
    runtime = load_settings(path)
    monkeypatch.setenv("ANTRACK_CONFIG_PATH", str(path))

    def fail_replace(_staged, _target):
        raise PermissionError("settings file is busy")

    with monkeypatch.context() as failing:
        failing.setattr(settings_loader.os, "replace", fail_replace)
        with pytest.raises(PermissionError, match="busy"):
            update_and_persist_setting(runtime, "SDR", "RF_GAIN", 12)
    assert runtime["Sdr"]["rf_gain"] == 5
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]

    assert update_and_persist_setting(runtime, "SDR", "RF_GAIN", 12) == path.resolve()
    assert runtime["Sdr"]["rf_gain"] == 12
    assert path.read_bytes() == original.replace(b"Rf_Gain = 5", b"Rf_Gain = 12")
    assert runtime == load_settings()


def test_failed_batch_validation_keeps_every_original_value(tmp_path):
    path = tmp_path / "settings.txt"
    original = b"[Observer]\nLatitude=42\n[SDR]\nLabel=receiver\n"
    path.write_bytes(original)
    snapshot = open_settings_snapshot(path)

    with pytest.raises(configparser.Error):
        save_settings_batch(snapshot, {"Observer": {"LATITUDE": 43}, "SDR": {"LABEL": "missing %(unknown)s"}})

    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


def test_editor_detects_external_changes_before_and_during_the_transaction(tmp_path, monkeypatch):
    path = tmp_path / "settings.txt"
    path.write_bytes(b"[Observer]\nLat=42\n")
    snapshot = open_settings_snapshot(path)
    external = b"[Observer]\nLat=44\n# updated outside Antrack\n"
    path.write_bytes(external)
    with pytest.raises(SettingsConflictError):
        save_settings_batch(snapshot, {"Observer": {"Lat": 45}})
    assert path.read_bytes() == external

    snapshot = open_settings_snapshot(path)
    later = b"[Observer]\nLat=46\n# changed during the save\n"
    fsync = settings_loader.os.fsync

    def external_update(descriptor):
        fsync(descriptor)
        path.write_bytes(later)

    monkeypatch.setattr(settings_loader.os, "fsync", external_update)
    with pytest.raises(SettingsConflictError):
        save_settings_batch(snapshot, {"Observer": {"Lat": 45}})
    assert path.read_bytes() == later
    assert list(tmp_path.iterdir()) == [path]


def test_quick_save_can_create_missing_config_with_default_section(tmp_path):
    path = tmp_path / "settings.txt"
    assert persist_setting_value("", "Label", "station", path) == path.resolve()
    snapshot = open_settings_snapshot(path)
    assert snapshot.text == "[DEFAULT]\nLabel = station\n"
    assert snapshot.raw_settings == {"DEFAULT": {"Label": "station"}}
