"""Read Windows startup and window preferences independently of time sync."""

from collections.abc import Mapping
from dataclasses import dataclass


APPLICATION_SECTION = "APPLICATION"
LEGACY_APPLICATION_SECTION = "TIME_SYNC"
APPLICATION_SETTING_KEYS = frozenset(("START_WITH_WINDOWS", "START_MINIMIZED", "TRAY_ICON", "MINIMIZE_TO_TRAY"))


class ApplicationSettingsError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True, slots=True)
class ApplicationSettings:
    start_with_windows: bool = False
    start_minimized: bool = False
    tray_icon: bool = False
    minimize_to_tray: bool = False


def load_application_settings(settings: Mapping[str, Mapping[str, object]]) -> ApplicationSettings:
    values = {
        key.upper(): value
        for expected in (LEGACY_APPLICATION_SECTION, APPLICATION_SECTION)
        for section, options in settings.items() if section.upper() == expected
        for key, value in options.items() if key.upper() in APPLICATION_SETTING_KEYS
    }

    def boolean(key: str) -> bool:
        token = str(values.get(key, False)).strip().casefold()
        if token in {"true", "yes", "on", "1", "1.0"}:
            return True
        if token in {"false", "no", "off", "0", "0.0"}:
            return False
        raise ApplicationSettingsError(key, "Enter true or false.")

    tray_icon = boolean("TRAY_ICON")
    minimize_to_tray = boolean("MINIMIZE_TO_TRAY")
    if minimize_to_tray and not tray_icon:
        raise ApplicationSettingsError("MINIMIZE_TO_TRAY", "Enable the tray icon to restore a hidden window.")
    return ApplicationSettings(
        start_with_windows=boolean("START_WITH_WINDOWS"),
        start_minimized=boolean("START_MINIMIZED"),
        tray_icon=tray_icon,
        minimize_to_tray=minimize_to_tray,
    )
