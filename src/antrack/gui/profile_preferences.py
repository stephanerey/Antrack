"""Expose the six historic preference keys through the shared profile."""

import json


FAVORITES_KEY = "Target/FavoritesV1"


def profile_preference_values(settings) -> dict:
    values = {f"noise_monitor/{key}": value for key, value in settings.get("NOISE_MONITOR", {}).items()}
    targets = settings.get("FAVORITES", {}).get("targets")
    if isinstance(targets, dict):
        values[FAVORITES_KEY] = json.dumps({
            kind: [[item["query"], item["label"]] for item in entries]
            for kind, entries in targets.items()
        }, ensure_ascii=False)
    return values


class ProfilePreferences:
    def __init__(self, settings, save) -> None:
        self._settings = settings
        self._save = save

    def value(self, key, defaultValue=None, type=None):
        value = profile_preference_values(self._settings()).get(key, defaultValue)
        if type is bool and isinstance(value, str):
            return value.strip().casefold() in {"1", "true", "yes", "on"}
        return type(value) if type is not None and value is not None else value

    def contains(self, key):
        return key in profile_preference_values(self._settings())

    def set_values(self, values):
        changes = {}
        for key, value in values.items():
            if key == FAVORITES_KEY:
                changes.setdefault("FAVORITES", {})["targets"] = value
            elif key.startswith("noise_monitor/"):
                changes.setdefault("NOISE_MONITOR", {})[key.partition("/")[2]] = value
        if changes:
            self._save(changes)

    def setValue(self, key, value):
        self.set_values({key: value})

    def sync(self):
        # Writes are synchronous and atomic in the common profile store.
        pass
