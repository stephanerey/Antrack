"""Shared Qt preferences with an explicit installed-profile override."""

import os

from PyQt5.QtCore import QSettings

from antrack.utils.paths import get_user_data_dir
from antrack.utils.settings_json import LEGACY_FAVORITES_KEY, LEGACY_NOISE_KEYS


def open_qt_preferences() -> QSettings:
    if os.getenv("ANTRACK_USER_DATA_DIR"):
        return QSettings(str(get_user_data_dir() / "preferences.ini"), QSettings.IniFormat)
    return QSettings("Antrack", "Antrack")


def read_legacy_qt_preferences() -> dict[str, object]:
    """Read only the old station preferences that migrate into the JSON profile."""
    source = open_qt_preferences()
    keys = (LEGACY_FAVORITES_KEY, *(f"noise_monitor/{key}" for key in LEGACY_NOISE_KEYS))
    return {key: source.value(key) for key in keys if source.contains(key)}
