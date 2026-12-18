import json

from PyQt5.QtCore import QSettings

from antrack.gui.favorites import FavoriteTargets
from antrack.gui.target_categories import SOLAR_SYSTEM_BODIES


def test_favorites_store_stable_satellite_identity_and_reopen(tmp_path):
    settings = QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat)
    favorites = FavoriteTargets(settings)
    assert favorites.contains("Artificial Satellite", "25544", label="ISS (ZARYA)")
    assert not settings.allKeys()
    changes = []
    favorites.changed.connect(lambda *change: changes.append(change))

    favorites.set_favorite("Artificial Satellite", "25544", False, label="ISS (ZARYA)")
    favorites.set_favorite("Artificial Satellite", "25544", True, label="ISS (ZARYA)")
    favorites.set_favorite("Artificial Satellite", "25544", True, label="ISS (ZARYA)")
    favorites.set_favorite("Solar System", "Sun", True)
    assert changes == [("Artificial Satellite", "25544", False), ("Artificial Satellite", "25544", True)]

    stored = FavoriteTargets(QSettings(settings.fileName(), QSettings.IniFormat))
    iss = next(entry for entry in stored.entries("Artificial Satellite") if entry.query == "25544")
    assert iss.label == "ISS (ZARYA)"
    assert tuple(entry.query for entry in stored.entries("Solar System")) == SOLAR_SYSTEM_BODIES


def test_removed_defaults_do_not_reappear_and_legacy_names_can_be_unchecked(tmp_path):
    settings = QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat)
    favorites = FavoriteTargets(
        settings, defaults={"Artificial Satellite": ["Legacy satellite"], "Reference": ["Check position"]},
    )
    assert favorites.contains("Artificial Satellite", "12345", label="Legacy satellite")
    favorites.set_favorite("Artificial Satellite", "12345", False, label="Legacy satellite")
    favorites.set_favorite("Reference", "Check position", False)
    reopened = FavoriteTargets(settings, defaults={"Reference": ["Check position"]})
    assert not reopened.entries("Artificial Satellite")
    assert not reopened.entries("Reference")


def test_older_profiles_keep_their_favorites_and_gain_the_solar_system_checklist(tmp_path):
    settings = QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat)
    stored = {"Star": [["Polaris", "North Star"]], "Radio Source": [["Cas A", "Cassiopeia A"]]}
    settings.setValue(FavoriteTargets.settings_key, json.dumps(stored))
    favorites = FavoriteTargets(settings)

    assert favorites.contains("Solar System", "Sun")
    assert favorites.contains("Star", "Polaris")
    assert not favorites.contains("Star", "Cas A")
    assert favorites.contains("Radio Source", "Cas A")
    assert not favorites.entries("Artificial Satellite")
    assert json.loads(settings.value(FavoriteTargets.settings_key)) == stored

    for body in SOLAR_SYSTEM_BODIES:
        favorites.set_favorite("Solar System", body, False)
    reopened = FavoriteTargets(QSettings(settings.fileName(), QSettings.IniFormat))
    assert reopened.settings_records() == {**stored, "Solar System": []}
    reopened.set_favorite("Solar System", "Moon", True)
    reopened.reload_preferences()
    assert reopened.settings_records()["Solar System"] == [["Moon", "Moon"]]


def test_hipparcos_favorite_queries_match_old_ids_and_names(tmp_path):
    settings = QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat)
    stored = {"Star": [["11767", "North Star"], ["Sirius", "Sirius"]]}
    settings.setValue(FavoriteTargets.settings_key, json.dumps(stored))
    favorites = FavoriteTargets(settings)

    assert favorites.contains("Star", "Polaris")
    assert favorites.contains("Star", "HIP 32349")
    favorites.set_favorite("Star", "HIP 11767", False)
    favorites.set_favorite("Star", "HIP 32349", True, label="Sirius (HIP 32349)")
    assert favorites.settings_records()["Star"] == [["HIP 32349", "Sirius (HIP 32349)"]]
