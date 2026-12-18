"""Persistent choices for the quick-pick target cards."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json

from PyQt5.QtCore import QObject, QSettings, pyqtSignal

from antrack.gui.target_categories import SOLAR_SYSTEM_BODIES, TARGET_CATEGORIES
from antrack.tracking.hipparcos_catalog import hipparcos_star_id
from antrack.utils.qt_settings import open_qt_preferences


_SETTINGS_KEY = "Target/FavoritesV1"
_READ_SAVED = object()
_SUPPORTED_TYPES = frozenset(kind for kind, _ in TARGET_CATEGORIES) | {"Reference"}
_DEFAULTS = {
    "Solar System": SOLAR_SYSTEM_BODIES,
    "Artificial Satellite": (
        ("25544", "ISS"), ("43013", "NOAA 20"), ("54234", "NOAA 21"),
        ("27848", "CUBESAT"), ("43700", "ES'HAIL 2"),
    ),
    "Star": ("Sirius", "Polaris", "Betelgeuse"),
    "Spacecraft": ("Voyager 1", "Voyager 2", "New Horizons", "JUICE", "BepiColombo (MPO + Mio)"),
}


def _query_key(object_type: str, query: str) -> str:
    if object_type == "Star" and (hip_id := hipparcos_star_id(query)) is not None:
        return f"hip {hip_id}"
    return query.strip().casefold()


@dataclass(frozen=True, slots=True)
class FavoriteTarget:
    object_type: str
    query: str
    label: str


class FavoriteTargets(QObject):
    """Store both the selection identity and the label presented on its card."""

    settings_key = _SETTINGS_KEY
    changed = pyqtSignal(str, str, bool)
    save_failed = pyqtSignal(str)

    def __init__(
        self,
        settings: QSettings | None = None,
        *,
        defaults: Mapping[str, Iterable[str | tuple[str, str]]] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self._settings = open_qt_preferences() if settings is None else settings
        self._defaults = defaults or {}
        self._targets = self._load(self._defaults)

    @staticmethod
    def supports(object_type: str) -> bool:
        return object_type in _SUPPORTED_TYPES

    def entries(self, object_type: str) -> tuple[FavoriteTarget, ...]:
        return tuple(self._targets.get(object_type, {}).values())

    def settings_records(self) -> dict[str, list[list[str]]]:
        return {
            kind: [[favorite.query, favorite.label] for favorite in favorites.values()]
            for kind, favorites in self._targets.items()
        }

    def reload_preferences(self) -> None:
        self._settings.sync()
        self.apply_profile_records(self._settings.value(_SETTINGS_KEY))

    def apply_profile_records(self, records) -> None:
        previous = self._targets
        self._targets = self._load(self._defaults, raw=records)
        for object_type in previous.keys() | self._targets.keys():
            before = tuple(previous.get(object_type, {}).values())
            after = self.entries(object_type)
            if before != after:
                self.changed.emit(object_type, "", bool(after))

    def update_reference_defaults(self, names) -> None:
        self._defaults = {**self._defaults, "Reference": tuple(names)}
        self.reload_preferences()

    def _load(self, defaults: Mapping, raw=_READ_SAVED) -> dict[str, dict[str, FavoriteTarget]]:
        if raw is _READ_SAVED:
            raw = self._settings.value(_SETTINGS_KEY)
        try:
            records = json.loads(raw) if isinstance(raw, str) else None
        except ValueError:
            records = None
        seeded = {
            kind: [[value, value] if isinstance(value, str) else list(value) for value in values]
            for kind, values in {**_DEFAULTS, **defaults}.items()
        }
        if not isinstance(records, dict):
            records = seeded
        else:
            # Profiles from before the Solar System checklist have an implicit full set.
            records.setdefault("Solar System", seeded["Solar System"])
        targets = {}
        for kind, values in records.items():
            if not self.supports(kind) or not isinstance(values, list):
                continue
            targets[kind] = {}
            for record in values:
                if isinstance(record, list) and len(record) == 2 and all(isinstance(field, str) and field for field in record):
                    query, label = record
                    targets[kind][_query_key(kind, query)] = FavoriteTarget(kind, query, label)
        return targets

    def _find_key(self, object_type: str, query: str, label: str | None) -> str | None:
        group = self._targets.get(object_type, {})
        key = _query_key(object_type, query)
        if key in group:
            return key
        # Match settings saved with a satellite name before its NORAD ID was known.
        if object_type == "Artificial Satellite" and key.isdecimal() and label:
            alias = label.strip().casefold()
            if alias in group:
                return alias
        return None

    def contains(self, object_type: str, query: str, *, label: str | None = None) -> bool:
        return self._find_key(object_type, query, label) is not None

    def set_favorite(self, object_type: str, query: str, enabled: bool, *, label: str | None = None) -> None:
        query = query.strip()
        if not query or not self.supports(object_type):
            return
        group = self._targets.setdefault(object_type, {})
        original = dict(group)
        previous = self._find_key(object_type, query, label)
        label = label.strip() if label else ""
        entry = FavoriteTarget(object_type, query, label or query)
        key = _query_key(object_type, query)
        if enabled:
            if previous == key and group[previous] == entry:
                return
            if previous is not None:
                group.pop(previous)
            group[key] = entry
        elif previous is not None:
            group.pop(previous)
        else:
            return

        try:
            self._settings.setValue(_SETTINGS_KEY, json.dumps(self.settings_records(), ensure_ascii=False))
            self._settings.sync()
        except (OSError, RuntimeError, ValueError) as exc:
            self._targets[object_type] = original
            self.save_failed.emit(str(exc))
            self.changed.emit(object_type, query, self.contains(object_type, query))
            return
        self.changed.emit(object_type, query, bool(enabled))
