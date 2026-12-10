from PyQt5.QtCore import QSettings

from antrack.gui.favorites import FavoriteTargets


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
    assert not stored.entries("Solar System")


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
