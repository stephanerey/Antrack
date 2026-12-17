from pathlib import Path
import sys

import pytest

from antrack.utils import paths
from antrack.utils.settings_loader import initialize_settings_profile, load_settings, save_settings_batch


def _write(path: Path, contents: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


@pytest.fixture
def installed(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    executable = tmp_path / "Programs" / "Antrack" / "Antrack.exe"
    bundle = executable.parent / "_internal"
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("ANTRACK_USER_DATA_DIR", raising=False)
    monkeypatch.delenv("ANTRACK_CONFIG_PATH", raising=False)
    return bundle / "antrack_resources", tmp_path / "Antrack"


def test_frozen_startup_uses_external_profile_and_only_bundled_seed_files(installed, monkeypatch, tmp_path):
    bundle, profile = installed
    template = b"[OBSERVER]\nNAME = Bundled station\n"
    _write(bundle / "settings.txt", template)
    _write(bundle / "data/ephemeris/de440s.bsp", b"planet kernel fixture")
    _write(bundle / "data/tle/celestrak_active.tle", b"bundled cache")
    _write(bundle / "data/ephemeris/horizons_cache/local-only.json", b"a cache to leave behind")
    monkeypatch.chdir(tmp_path)

    result = paths.initialize_user_profile()

    assert result == paths.ProfileCopyResult(profile, copied=2, preserved=0)
    snapshot = initialize_settings_profile()
    assert paths.get_config_path() == profile / "config/settings.json"
    assert not (profile / "settings.txt").exists()
    assert load_settings()["OBSERVER"]["name"] == "Bundled station"
    assert paths.get_ephemeris_dir() / "de440s.bsp" == profile / "data/ephemeris/de440s.bsp"
    assert paths.get_logs_dir() / "sessions" == profile / "logs/sessions"
    assert not (profile / "data/ephemeris/horizons_cache").exists()

    snapshot = save_settings_batch(snapshot, {
        "OBSERVER": {"NAME": "My station"},
        "ANTENNA": {"AZ_FORBIDDEN_RANGES": "325-352", "AZ_SPEED_MANUAL": 135},
        "STATION_EXTENSION": {"LOCAL_LABEL": "retained"},
    })
    custom_settings = snapshot.path.read_bytes()
    next_template = template + b"[ANTENNA_CONNECTION]\nMODE = axis_driver\n[SDR]\nSOURCE_MODE = simulation\n"
    _write(bundle / "settings.txt", next_template)
    (paths.get_tle_dir() / "celestrak_active.tle").write_bytes(b"newer cache")
    assert paths.initialize_user_profile() == paths.ProfileCopyResult(profile, copied=0, preserved=2)
    assert initialize_settings_profile() == snapshot
    assert paths.get_config_path().read_bytes() == custom_settings
    assert load_settings()["ANTENNA"]["az_speed_manual"] == 135
    assert (paths.get_tle_dir() / "celestrak_active.tle").read_bytes() == b"newer cache"
    assert (bundle / "settings.txt").read_bytes() == next_template


def test_frozen_profile_override_preserves_explicit_settings(installed, monkeypatch, tmp_path):
    _, profile = installed
    explicit = _write(tmp_path / "explicit.txt", b"[OBSERVER]\nNAME = Explicit setting\n")
    alternate = tmp_path / "alternate-profile"
    monkeypatch.setenv("ANTRACK_USER_DATA_DIR", str(alternate))
    monkeypatch.setenv("ANTRACK_CONFIG_PATH", str(explicit))

    assert paths.get_logs_dir() == alternate / "logs"
    assert paths.get_config_path() == explicit.parent / "config/explicit.json"
    assert not profile.exists()
    assert not alternate.exists()

    monkeypatch.setenv("ANTRACK_USER_DATA_DIR", str(Path(sys.executable).parent / "profile"))
    with pytest.raises(ValueError, match="outside its installation directory"):
        paths.get_data_dir()


def test_new_bundled_json_seed_is_used_only_without_an_existing_profile(installed):
    bundle, profile = installed
    seed = b'{"schema_version":1,"observer":{"name":"New bundled station"},"sdr":{"source_mode":"simulation"}}\n'
    modern_template = _write(bundle / "config/settings.json", seed)
    _write(bundle / "settings.txt", b"[OBSERVER]\nNAME=Previous bundled station\n")
    legacy_data = _write(profile / "settings.txt", b"[OBSERVER]\nNAME=Existing station\n")
    migrated = initialize_settings_profile()
    assert migrated.settings["OBSERVER"]["name"] == "Existing station"
    assert migrated.settings.get("SDR") is None
    assert modern_template.read_bytes() == seed
    assert b"Existing station" in legacy_data.read_bytes()


def test_new_frozen_profile_uses_only_the_json_seed(installed):
    bundle, profile = installed
    _write(bundle / "config/settings.json", b'{"schema_version":1,"observer":{"name":"New station"}}\n')
    _write(bundle / "data/ephemeris/de440s.bsp", b"planet kernel fixture")
    paths.initialize_user_profile()
    snapshot = initialize_settings_profile()
    assert snapshot.settings["OBSERVER"]["name"] == "New station"
    assert snapshot.path == profile / "config/settings.json"
    assert not (profile / "settings.txt").exists()


def test_legacy_migration_keeps_newer_files_and_does_not_change_source(installed, tmp_path):
    _, profile = installed
    source = tmp_path / "Antrack 2.1.1 copy"
    old_settings = _write(source / "src/antrack/settings.cfg", b"[OBSERVER]\r\nNAME = Legacy station\r\n")
    old_tle = _write(source / "src/data/tle/celestrak_active.tle", b"old TLE")
    station_cache = _write(source / "src/data/ephemeris/horizons_cache/track.json", b"legacy ephemeris")
    old_session = _write(source / "src/logs/sessions/previous.jsonl", b"legacy session")
    _write(source / "logs/diagnostic.json", b"legacy root log")
    _write(source / "src/data/gp.php", b"unrelated")
    newer_tle = _write(profile / "data/tle/celestrak_active.tle", b"newer TLE")

    result = paths.migrate_legacy_installation(source)

    assert result == paths.ProfileCopyResult(profile, copied=4, preserved=1)
    assert (profile / "settings.txt").read_bytes() == old_settings.read_bytes()
    assert initialize_settings_profile().settings["OBSERVER"]["name"] == "Legacy station"
    assert newer_tle.read_bytes() == b"newer TLE"
    assert old_tle.read_bytes() == b"old TLE"
    assert (paths.get_ephemeris_dir() / "horizons_cache/track.json").read_bytes() == station_cache.read_bytes()
    assert (paths.get_ephemeris_dir() / "horizons_cache/track.json").stat().st_mtime_ns == station_cache.stat().st_mtime_ns
    assert (paths.get_logs_dir() / "sessions/previous.jsonl").read_bytes() == old_session.read_bytes()
    assert not (paths.get_data_dir() / "gp.php").exists()
    assert paths.migrate_legacy_installation(source) == paths.ProfileCopyResult(profile, copied=0, preserved=5)


def test_legacy_import_refuses_unrelated_folder_before_copying(installed, tmp_path):
    _, profile = installed
    source = tmp_path / "Other app"
    _write(source / "settings.txt", b"[UNRELATED]\nNAME = Other app\n")
    _write(source / "logs/private.log", b"other app state")

    with pytest.raises(ValueError, match="does not contain Antrack settings sections"):
        paths.migrate_legacy_installation(source)

    assert not profile.exists()


def test_seed_copy_failure_leaves_resumable_profile(installed, monkeypatch):
    bundle, profile = installed
    _write(bundle / "settings.txt", b"[OBSERVER]\nNAME = Bundled station\n")
    _write(bundle / "data/ephemeris/de440s.bsp", b"planet kernel fixture")
    original_copy = paths.shutil.copyfileobj

    def interrupt_copy(source, destination, *, length):
        destination.write(b"partial copy")
        raise OSError("copy interrupted")

    monkeypatch.setattr(paths.shutil, "copyfileobj", interrupt_copy)
    with pytest.raises(OSError, match="copy interrupted"):
        paths.initialize_user_profile()

    assert not any(path.is_file() for path in profile.rglob("*"))
    monkeypatch.setattr(paths.shutil, "copyfileobj", original_copy)
    assert paths.initialize_user_profile() == paths.ProfileCopyResult(profile, copied=1, preserved=0)
    assert initialize_settings_profile().settings["OBSERVER"]["name"] == "Bundled station"
def test_qt_preferences_are_shared_inside_an_explicit_profile(tmp_path, monkeypatch):
    from antrack.utils.qt_settings import open_qt_preferences

    monkeypatch.setenv("ANTRACK_USER_DATA_DIR", str(tmp_path))
    preferences = open_qt_preferences()
    preferences.setValue("install-check/profile", "isolated")
    preferences.sync()
    assert (tmp_path / "preferences.ini").is_file()
    assert open_qt_preferences().value("install-check/profile") == "isolated"
