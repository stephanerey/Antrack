"""Versioned JSON representation and the compatibility view for existing consumers."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal
from pathlib import Path


SCHEMA_VERSION = 1
LEGACY_FAVORITES_KEY = "Target/FavoritesV1"
LEGACY_NOISE_KEYS = ("audio_device_id", "audio_device_label", "auto_scale_y", "y_min", "y_max")
_METADATA = frozenset(("schema_version", "_migration"))
_TRUE = frozenset(("1", "1.0", "true", "yes", "on"))
_FALSE = frozenset(("0", "0.0", "false", "no", "off"))


class SettingsJsonError(ValueError):
    """A settings document is unreadable or has an unsupported format."""


def _section_key(value: str) -> str:
    key = re.sub(r"[\s-]+", "_", value.strip().casefold())
    if not key or "\x00" in key:
        raise ValueError("Empty or invalid settings name.")
    return key


def option_key(section: str, value: str) -> str:
    return value.strip().lower() if section == "tle_groups" else _section_key(value)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key {key!r}.")
        result[key] = value
    return result


def _finite_number(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"Expected a finite number, got {token!r}.")
    return value


def _loads(text: str):
    return json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_finite_number, parse_float=_finite_number)


def new_document() -> dict:
    return {"schema_version": SCHEMA_VERSION}


def _canonical_items(source: dict, normalize) -> dict:
    result = {}
    for name, value in source.items():
        key = normalize(name)
        if not key or key in result:
            raise ValueError(f"Duplicate or invalid settings name {name!r} after normalization.")
        result[key] = value
    return result


def read_document(path: Path, text: str) -> dict:
    try:
        root = _loads(text.removeprefix("\ufeff"))
        if not isinstance(root, dict):
            raise ValueError("Expected a settings object.")
        root = _canonical_items(root, _section_key)
        version = root.get("schema_version")
        if type(version) is not int or version != SCHEMA_VERSION:
            raise ValueError(f"Unsupported settings schema version {version!r}. Expected {SCHEMA_VERSION}.")
        for section, values in root.items():
            if section == "schema_version":
                continue
            if not isinstance(values, dict):
                raise ValueError(f"Section {section!r} must be a JSON object.")
            if section not in _METADATA:
                root[section] = _canonical_items(values, lambda key: option_key(section, key))
        return root
    except ValueError as exc:
        raise SettingsJsonError(f"{path}: {exc}") from exc


def encode_document(document: dict) -> str:
    return json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


def _favorite_record(record: object) -> dict[str, str]:
    if isinstance(record, list) and len(record) == 2:
        record = dict(zip(("query", "label"), record, strict=True))
    if not isinstance(record, dict) or not all(isinstance(record.get(key), str) and record[key] for key in ("query", "label")):
        raise ValueError("Favorite records need a text query and label.")
    return record


def _favorites(value: object) -> dict:
    decoded = _loads(value) if isinstance(value, str) else value
    if not isinstance(decoded, dict) or not all(isinstance(group, list) for group in decoded.values()):
        raise ValueError("Favorite targets must be groups of query and label pairs.")
    return {group: [_favorite_record(entry) for entry in entries] for group, entries in decoded.items()}


def _pairs(value: object, name: str) -> list:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} requires a list of angle pairs.")
    result = []
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError(f"Invalid angle pair in {name}.")
        if any(type(angle) not in (int, float) or not math.isfinite(angle) for angle in pair):
            raise ValueError(f"Invalid angle in {name}.")
        result.append(list(pair))
    return result


def native_value(section: str, key: str, value: object) -> object:
    """Translate old editor values while keeping the disk representation typed."""
    from antrack.core.application_config import APPLICATION_SETTING_KEYS
    from antrack.tracking.horizon import parse_horizon_points
    from antrack.tracking.motion_constraints import parse_forbidden_ranges
    from antrack.utils.settings_schema import get_setting_spec

    if (section, key) == ("favorites", "targets"):
        return _favorites(value)
    if (section, key) == ("time_sync", "servers"):
        decoded = _loads(value) if isinstance(value, str) else value
        if not isinstance(decoded, list):
            raise ValueError("Time servers must be a JSON list.")
        return decoded
    if (section, key) == ("artificial_horizon", "points"):
        if value == "" or value == []:
            return []
        if isinstance(value, str):
            return [list(pair) for pair in parse_horizon_points(value).points]
        return _pairs(value, key)

    spec = get_setting_spec(section.upper(), key.upper())
    kind = spec.kind if spec is not None else None
    if section == "time_sync" and key.upper() in APPLICATION_SETTING_KEYS:
        kind = "bool"
    if section == "noise_monitor":
        kind = {"auto_scale_y": "bool", "y_min": "float", "y_max": "float"}.get(key, "text")
    if kind == "ranges":
        if value == "":
            return []
        if isinstance(value, str):
            ranges = parse_forbidden_ranges(value)
            if len(ranges) != len(value.split(",")):
                raise ValueError("Expected comma-separated angle ranges.")
            value = ranges
        return _pairs(value, key)
    if kind == "bool":
        token = str(value).strip().casefold()
        if token in _TRUE | _FALSE:
            return token in _TRUE
        raise ValueError("Choose true or false.")
    if kind in ("int", "float") and not (value == "" and spec is not None and spec.allow_empty):
        if type(value) is bool:
            raise ValueError("Enter a number.")
        number = _finite_number(str(value))
        if kind == "int":
            if not number.is_integer():
                raise ValueError("Enter a whole number.")
            return int(value) if isinstance(value, int) or str(value).lstrip("+-").isdecimal() else int(number)
        return number
    if kind in ("text", "enum") and not isinstance(value, str):
        if type(value) not in (int, float):
            raise ValueError("Enter text.")
        return str(value)
    return value


def _display_value(section: str, key: str, value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if (section, key) == ("artificial_horizon", "points") and isinstance(value, list):
        return "\n".join(f"{az}, {el}" for az, el in _pairs(value, key))
    if key.endswith("forbidden_ranges") and isinstance(value, list):
        def decimal(angle: float) -> str:
            return format(Decimal(str(angle)), "f")
        return ", ".join(f"{decimal(lo)}-{decimal(hi)}" for lo, hi in _pairs(value, key))
    if (section, key) == ("favorites", "targets") and isinstance(value, dict):
        value = {group: [[entry["query"], entry["label"]] for entry in entries] for group, entries in _favorites(value).items()}
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _legacy_scalar(value: str) -> str | int | float:
    try:
        return int(value)
    except ValueError:
        try:
            return _finite_number(value)
        except ValueError:
            return value


def settings_views(document: dict) -> tuple[dict, dict]:
    from antrack.utils.settings_schema import get_setting_spec

    runtime = {}
    raw = {}
    defaults = document.get("default", {})
    quarantined = document.get("_migration", {}).get("unconverted", {})
    if not isinstance(quarantined, dict):
        raise ValueError("Invalid migration quarantine.")
    for section in dict.fromkeys((*document, *quarantined)):
        if section in _METADATA:
            continue
        old = quarantined.get(section, {})
        if not isinstance(old, dict) or not all(isinstance(value, str) for value in old.values()):
            raise ValueError(f"Invalid migration quarantine for {section!r}.")
        # Keep the legacy loader's safe fallback until the operator fixes the isolated value.
        options = {**old, **document.get(section, {})}
        raw[section.upper()] = {key: _display_value(section, key, value) for key, value in options.items()}
        if section != "default":
            effective = options if section in ("favorites", "noise_monitor") else {**defaults, **options}
            used = {}
            for key, value in effective.items():
                if (section, key) in (("artificial_horizon", "points"), ("time_sync", "servers")):
                    used[key] = _display_value(section, key, value)
                elif key in old and key not in document.get(section, {}):
                    used[key] = _legacy_scalar(value)
                elif (section, key) == ("favorites", "targets") and isinstance(value, dict):
                    used[key] = _favorites(value)
                elif (isinstance(value, str)
                      and (spec := get_setting_spec(section.upper(), key.upper())) is not None
                      and spec.kind in {"int", "float"}):
                    try:
                        used[key] = native_value(section, key, value)
                    except ValueError:
                        used[key] = value
                else:
                    used[key] = deepcopy(value)
            runtime[section.upper()] = used
    return runtime, raw


def apply_changes(document: dict, changes: Mapping[str, Mapping[str, object]]) -> dict:
    candidate = {key: value.copy() if isinstance(value, dict) else value for key, value in document.items()}
    migration = candidate.get("_migration", {})
    quarantined = deepcopy(migration.get("unconverted", {}))
    incoming = _canonical_items(dict(changes), _section_key)
    for section, options in incoming.items():
        if section in _METADATA:
            raise ValueError(f"Cannot edit settings metadata {section!r}.")
        values = candidate.get(section, {}).copy()
        for key, value in _canonical_items(dict(options), lambda name: option_key(section, name)).items():
            if section in quarantined:
                quarantined[section].pop(key, None)
                if not quarantined[section]:
                    del quarantined[section]
            if value is None:
                values.pop(key, None)
            else:
                try:
                    values[key] = native_value(section, key, value)
                except (ValueError, TypeError) as exc:
                    raise ValueError(f"{section}.{key}: {exc}") from exc
        if values or section in candidate:
            candidate[section] = values
    if "unconverted" in migration:
        if quarantined:
            migration["unconverted"] = quarantined
        else:
            del migration["unconverted"]
    return candidate
