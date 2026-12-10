"""Shared Qt preferences with an explicit installed-profile override."""

import os

from PyQt5.QtCore import QSettings

from antrack.utils.paths import get_user_data_dir


def open_qt_preferences() -> QSettings:
    if os.getenv("ANTRACK_USER_DATA_DIR"):
        return QSettings(str(get_user_data_dir() / "preferences.ini"), QSettings.IniFormat)
    return QSettings("Antrack", "Antrack")
