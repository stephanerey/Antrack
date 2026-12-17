"""Read and update Antrack configuration files."""

from __future__ import annotations

import configparser
import io
import json
import logging
import os
import stat
import tempfile
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Union

from antrack.utils.paths import SettingsProfilePath, get_config_path, get_settings_profile
from antrack.utils.settings_json import (
    LEGACY_FAVORITES_KEY, LEGACY_NOISE_KEYS, SettingsJsonError, _section_key, apply_changes,
    encode_document, native_value, new_document, option_key, read_document, settings_views,
)

logger = logging.getLogger("settings_loader")
_SAVE_LOCK = threading.RLock()
SettingsChanges = Mapping[str, Mapping[str, object]]
_MISSING = object()


class SettingsConflictError(RuntimeError):
    """The settings file changed after it was opened for editing."""


@dataclass(frozen=True, slots=True)
class SettingsSnapshot:
    path: Path
    text: str
    settings: dict[str, dict[str, Any]]
    raw_settings: dict[str, dict[str, str]]
    _exists: bool = True
    document: dict | None = None

    @property
    def migration_notices(self) -> tuple[str, ...]:
        notices = (self.document or {}).get("_migration", {}).get("notices", [])
        return tuple(notice for notice in notices if isinstance(notice, str)) if isinstance(notices, list) else ()


@dataclass(slots=True)
class _OptionLocation:
    name: str
    line: int
    value_start: int
    indent: int
    continuation_lines: list[int] = field(default_factory=list)


@dataclass(slots=True)
class _SectionLocation:
    insert_at: int
    options: dict[str, _OptionLocation] = field(default_factory=dict)


def resolve_settings_path(explicit_path: Optional[Union[str, Path]] = None) -> Path:
    """Resolve an active path or an explicitly opened legacy document."""
    requested = explicit_path or os.getenv("ANTRACK_CONFIG_PATH")
    return Path(requested).expanduser().resolve() if requested else get_config_path()


def load_settings(filepath: Optional[Union[str, Path]] = None) -> Dict[str, Dict[str, Any]]:
    """Load settings from a config file into a nested dictionary.

    Args:
        filepath: Optional path to the settings file. If omitted, uses
            ANTRACK_CONFIG_PATH or the current runtime's default settings file.

    Returns:
        A nested dict of settings: {section: {key: value}}.

    Raises:
        FileNotFoundError: If the settings file does not exist.
        configparser.Error: If the file is not readable as config.
    """
    path = resolve_settings_path(filepath)
    text = _read_text(path)
    if text is None:
        raise FileNotFoundError(f"Settings file not found: {path}")
    if path.suffix.casefold() == ".json":
        return _make_snapshot(path, text).settings
    return _runtime_values(_parse_config(path, text))


def _read_text(path: Path) -> str | None:
    data = _read_bytes(path)
    try:
        return data.decode("utf-8") if data is not None else None
    except UnicodeDecodeError as exc:
        raise SettingsJsonError(f"{path}: invalid UTF-8 at byte {exc.start}.") from exc


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _parse_config(path: Path, text: str) -> configparser.ConfigParser:
    config = configparser.ConfigParser()
    config.read_file(io.StringIO(text.removeprefix("\ufeff"), newline=None), source=str(path))
    return config


def _runtime_values(config: configparser.ConfigParser) -> dict[str, dict[str, Any]]:
    settings: Dict[str, Dict[str, Any]] = {}
    for section in config.sections():
        settings[section] = {}
        for key, value in config.items(section):
            try:
                settings[section][key] = int(value)
            except ValueError:
                try:
                    settings[section][key] = float(value)
                except ValueError:
                    settings[section][key] = value.strip()
    return settings


def _find_sections(lines: list[str]) -> dict[str, _SectionLocation]:
    sections: dict[str, _SectionLocation] = {}
    section = option = None
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        content = body.lstrip()
        if not content or content.startswith(("#", ";")):
            continue
        indent = len(body) - len(content)
        if option is not None and indent > option.indent:
            option.continuation_lines.append(index)
        elif header := configparser.ConfigParser.SECTCRE.match(content):
            name = header.group("header")
            section = sections[name] = _SectionLocation(index + 1)
            option = None
        elif section is not None and (match := configparser.ConfigParser.OPTCRE.match(content)):
            name = match.group("option").rstrip()
            option = _OptionLocation(name, index, indent + match.start("value"), indent)
            section.options[name.lower()] = option
        if section is not None:
            section.insert_at = index + 1
    return sections


def _make_snapshot(
    path: Path, text: str | None, *, validate_json: bool = True, require_site: bool = False,
) -> SettingsSnapshot:
    if path.suffix.casefold() == ".json":
        document = new_document() if text is None else read_document(path, text)
        try:
            runtime, raw = settings_views(document)
        except (ValueError, TypeError, OverflowError) as exc:
            raise SettingsJsonError(f"{path}: {exc}") from exc
        snapshot = SettingsSnapshot(path, text or "", runtime, raw, text is not None, document)
        if validate_json:
            _validate_snapshot(snapshot, require_site=require_site)
        return snapshot
    config = _parse_config(path, text or "")
    lines = list(io.StringIO((text or "").removeprefix("\ufeff"), newline=""))
    return SettingsSnapshot(
        path,
        text or "",
        _runtime_values(config),
        {
            name: {option.name: config.get(name, option.name, raw=True) for option in section.options.values()}
            for name, section in _find_sections(lines).items()
        },
        _exists=text is not None,
    )


def _validate_snapshot(snapshot: SettingsSnapshot, *, require_site: bool = False) -> None:
    from antrack.utils.settings_schema import validate_settings_document

    metadata = (snapshot.document or {}).get("_migration", {})
    quarantined = {
        section: {key: value for key, value in options.items()
                  if key not in (snapshot.document or {}).get(section, {})}
        for section, options in metadata.get("unconverted", {}).items()
    }
    errors = validate_settings_document(snapshot.settings, quarantined=quarantined, require_site=require_site)
    if errors:
        (section, key), message = next(iter(errors.items()))
        count = f" ({len(errors) - 1} more invalid settings)" if len(errors) > 1 else ""
        raise SettingsJsonError(f"{snapshot.path}: {section.lower()}.{key.lower()}: {message}{count}")


def open_settings_snapshot(filepath: str | Path | None = None) -> SettingsSnapshot:
    """Open the source text and both the application and editor views of its values."""
    path = resolve_settings_path(filepath)
    text = _read_text(path)
    if text is None:
        raise FileNotFoundError(f"Settings file not found: {path}")
    return _make_snapshot(path, text)


def _legacy_document(source: Path, text: str, notices: list[str]) -> dict:
    config = _parse_config(source, text)
    locations = _find_sections(list(io.StringIO(text.removeprefix("\ufeff"), newline="")))
    document = new_document()
    quarantined: dict[str, dict[str, str]] = {}

    def convert(section: str, key: str, value: str) -> object:
        try:
            return native_value(section, key, value)
        except (ValueError, TypeError) as exc:
            notices.append(f"{section}.{key}: {exc}")
            quarantined.setdefault(section, {})[key] = value
            return _MISSING

    defaults = {}
    for original, raw in config.defaults().items():
        key = option_key("default", original)
        if key in defaults:
            raise SettingsJsonError(f"{source}: duplicate DEFAULT option {original!r} after normalization.")
        try:
            defaults[key] = config.get(config.default_section, original)
        except configparser.InterpolationError:
            # A DEFAULT interpolation may need a value supplied by an individual section.
            # Its effective value is copied into each section below.
            defaults[key] = raw
    if defaults:
        document["default"] = defaults
    for name in config.sections():
        section = _section_key(name)
        if section in document or section == "_migration":
            raise SettingsJsonError(f"{source}: duplicate section {name!r} after normalization.")
        values = {}
        seen = set()
        for name_key, value in config.items(name):
            key = option_key(section, name_key)
            if key in seen:
                raise SettingsJsonError(f"{source}: duplicate option {name}.{name_key} after normalization.")
            seen.add(key)
            effective = convert(section, key, value)
            explicit = name in locations and name_key in locations[name].options
            if effective is not _MISSING and (explicit or effective != defaults.get(key, _MISSING)):
                values[key] = effective
        document[section] = values
    if quarantined:
        document["_migration"] = {"unconverted": quarantined}
    return document


def _merge_legacy_preferences(document: dict, preferences: Mapping[str, object], notices: list[str]) -> None:
    fields = {LEGACY_FAVORITES_KEY: ("favorites", "targets")}
    fields.update({f"noise_monitor/{key}": ("noise_monitor", key) for key in LEGACY_NOISE_KEYS})
    for legacy_key, value in preferences.items():
        if legacy_key in fields:
            section, key = fields[legacy_key]
            try:
                document.setdefault(section, {}).setdefault(key, native_value(section, key, value))
            except (ValueError, TypeError) as exc:
                notices.append(f"{legacy_key}: {exc}")


def _write_migration_backup(target: Path, source: Path | None, original: bytes | None, preferences: Mapping) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup = target.parent / f"{target.name}.migration-{timestamp}"
    backup.mkdir()
    if source is not None and original is not None:
        _atomic_replace(backup / source.name, original)
    _atomic_replace(backup / "preferences.json", (json.dumps(dict(preferences), ensure_ascii=False, indent=2, default=str) + "\n").encode("utf-8"))
    return backup


def _open_existing_profile(profile: SettingsProfilePath) -> SettingsSnapshot | None:
    target = profile.active
    try:
        existing = _read_text(target)
        if existing is None:
            return None
        snapshot = _make_snapshot(target, existing)
    except SettingsJsonError as exc:
        backup = last_good_settings_path(target)
        if backup.is_file():
            raise SettingsJsonError(f"{exc} A recovery copy is available at {backup}.") from exc
        raise
    if not profile.default_profile and profile.legacy is not None:
        source = (snapshot.document or {}).get("_migration", {}).get("source")
        if not isinstance(source, str) or Path(source) != profile.legacy:
            raise SettingsConflictError(f"{target} belongs to a different profile. Open it explicitly to use it.")
    return snapshot


def _check_migration_effects(source: Path, text: str, candidate: SettingsSnapshot) -> None:
    """Protect effective connection, horizon and system-service settings on first launch."""
    from antrack.core.antenna.config import load_antenna_connection_config
    from antrack.core.application_config import load_application_settings
    from antrack.core.time_config import load_time_settings
    from antrack.tracking.horizon import load_artificial_horizon
    from antrack.utils.settings_schema import pointing_server_settings

    before = _runtime_values(_parse_config(source, text))

    def outcome(loader, settings):
        try:
            return loader(settings)
        except (ValueError, TypeError, OverflowError) as exc:
            # An invalid legacy setting can be repaired after migration. It must
            # still be invalid on the same field, so a service cannot start by surprise.
            return type(exc), getattr(exc, "field", None), str(exc)

    for name, loader in (
        ("Antenna connection", load_antenna_connection_config),
        ("Application", load_application_settings),
        ("Artificial horizon", load_artificial_horizon),
        ("Time Sync", load_time_settings),
        ("Pointing Server", pointing_server_settings),
    ):
        if outcome(loader, before) != outcome(loader, candidate.settings):
            raise SettingsJsonError(f"{source}: migration would change the effective configuration for {name}.")


def initialize_settings_profile(
    explicit_path: str | Path | None = None, *, legacy_preferences: Mapping[str, object] | None = None,
) -> SettingsSnapshot:
    """Open the active JSON or migrate its own legacy profile once, under one lock."""
    profile = get_settings_profile(explicit_path)
    target = profile.active
    if (snapshot := _open_existing_profile(profile)) is not None:
        return snapshot
    with _SAVE_LOCK, _profile_lock(target):
        if (snapshot := _open_existing_profile(profile)) is not None:
            return snapshot

        source = profile.legacy or profile.seed
        if source is None and profile.legacy is None and not profile.default_profile:
            raise FileNotFoundError(f"Settings file not found: {target}")
        original = _read_bytes(source) if source is not None else None
        if source is not None and original is None:
            raise FileNotFoundError(f"Settings file not found: {source}")
        notices: list[str] = []
        preferences = dict(legacy_preferences or {}) if profile.default_profile else {}
        if original is None or source is None:
            document = new_document()
        else:
            text = _read_text(source)
            if text is None or text.encode("utf-8") != original:
                raise SettingsConflictError(f"Legacy settings changed on disk: {source}")
            if source.suffix.casefold() == ".json":
                document = read_document(source, text)
            else:
                document = _legacy_document(source, text, notices)
        _merge_legacy_preferences(document, preferences, notices)
        if profile.legacy is not None or preferences:
            patch = document.setdefault("_migration", {})
            patch["notices"] = notices
            if profile.legacy is not None:
                patch["source"] = str(profile.legacy)
            backup = _write_migration_backup(target, profile.legacy, original if profile.legacy else None, preferences)
            patch["backup"] = backup.name
        snapshot = _make_snapshot(target, encode_document(document))
        if profile.legacy is not None:
            from antrack.utils.settings_schema import validate_settings

            _check_migration_effects(profile.legacy, original.decode("utf-8"), snapshot)
            fields = [(section, key) for section, options in snapshot.raw_settings.items() for key in options]
            for (section, key), issue in validate_settings(snapshot.settings, fields).items():
                notices.append(f"{section}.{key}: {issue}")
            snapshot = _make_snapshot(target, encode_document(document))
        payload = snapshot.text.encode("utf-8")
        if profile.legacy is not None and _read_bytes(profile.legacy) != original:
            raise SettingsConflictError(f"Legacy settings changed on disk: {profile.legacy}")
        _atomic_replace(last_good_settings_path(target), payload)
        _atomic_replace(target, payload, previous=_make_snapshot(target, None))
        return snapshot


def _section_name(name: str, sections: Mapping) -> str:
    if name in sections:
        return name
    matches = [section for section in sections if section.casefold() == name.casefold()]
    if len(matches) > 1:
        raise ValueError(f"Use the exact spelling of the settings section {name!r}")
    return matches[0] if matches else name


def _render_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    raise ValueError("Settings values must be strings, numbers or booleans")


def _replace_value(line: str, start: int, value: str) -> str:
    end = max(start, len(line.rstrip(" \t\r\n")))
    return f"{line[:start]}{value}{line[end:]}"


def preview_settings_batch(snapshot: SettingsSnapshot, changes: SettingsChanges) -> SettingsSnapshot:
    """Validate a candidate configuration and preserve untouched source text."""
    if snapshot.document is not None:
        document = apply_changes(snapshot.document, changes)
        if snapshot._exists and encode_document(document) == encode_document(snapshot.document):
            _validate_snapshot(snapshot)
            return snapshot
        result = _make_snapshot(snapshot.path, encode_document(document), validate_json=False)
        before, after = (profile.settings.get("OBSERVER", {}) for profile in (snapshot, result))
        require_site = any(before.get(key) != after.get(key) for key in ("latitude", "longitude", "altitude"))
        _validate_snapshot(result, require_site=require_site)
        return result
    original = _parse_config(snapshot.path, snapshot.text)
    bom = "\ufeff" if snapshot.text.startswith("\ufeff") else ""
    lines = list(io.StringIO(snapshot.text.removeprefix(bom), newline=""))
    newline = next((line[len(line.rstrip("\r\n")):] for line in lines if line.endswith(("\n", "\r"))), "\n")
    sections = _find_sections(lines)
    section_names = dict.fromkeys(sections)
    patches: dict[int, str] = {}
    insertions: dict[int, list[str]] = {}
    new_sections: dict[str, list[str]] = {}
    expected: dict[tuple[str, str], str] = {}

    for requested_section, options in changes.items():
        requested_section = requested_section.strip()
        if not requested_section or any(char in requested_section for char in "[]\r\n\x00"):
            raise ValueError("Invalid settings section name")
        name = _section_name(requested_section, section_names)
        section_names[name] = None
        section = sections.get(name)
        for key, value in options.items():
            key = key.strip()
            if not key or key.startswith(("[", "#", ";")) or any(char in key for char in "=:\r\n\x00"):
                raise ValueError("Invalid settings option name")
            rendered = _render_value(value).replace("\r\n", "\n").replace("\r", "\n")
            if "\x00" in rendered:
                raise ValueError("Settings values cannot contain NUL characters")
            canonical = (name, key.lower())
            if canonical in expected:
                raise ValueError(f"Setting {name}.{key} is listed more than once")
            expected[canonical] = "\n".join(part.strip() for part in rendered.split("\n")).rstrip()
            first, *continuations = rendered.split("\n")
            option = section.options.get(key.lower()) if section is not None else None
            if option is None:
                added = [f"{key} = {first}{newline}", *(f"    {part}{newline}" for part in continuations)]
                if section is None:
                    new_sections.setdefault(name, []).extend(added)
                else:
                    insertions.setdefault(section.insert_at, []).extend(added)
            elif original.get(name, option.name, raw=True) != expected[canonical]:
                patches[option.line] = _replace_value(lines[option.line], option.value_start, first)
                for offset, index in enumerate(option.continuation_lines):
                    line = lines[index]
                    start = len(line) - len(line.lstrip())
                    patches[index] = _replace_value(line, start, continuations[offset]) if offset < len(continuations) else ""
                extra = continuations[len(option.continuation_lines):]
                if extra:
                    last = option.continuation_lines[-1] if option.continuation_lines else option.line
                    insertions.setdefault(last + 1, [])[:0] = [
                        f"{' ' * (option.indent + 4)}{part}{newline}" for part in extra
                    ]

    output: list[str] = []
    for index in range(len(lines) + 1):
        if added := insertions.get(index):
            if output and not output[-1].endswith(("\n", "\r")):
                output[-1] += newline
            output.extend(added)
        if index < len(lines) and (line := patches.get(index, lines[index])):
            output.append(line)
    for name, options in new_sections.items():
        if output and output[-1].strip():
            if not output[-1].endswith(("\n", "\r")):
                output[-1] += newline
            output.append(newline)
        output.extend([f"[{name}]{newline}", *options])

    result = _make_snapshot(snapshot.path, bom + "".join(output))
    actual = {(name, option.lower()): raw for name, values in result.raw_settings.items() for option, raw in values.items()}
    for (name, key), value in expected.items():
        if actual.get((name, key)) != value:
            raise ValueError(f"Value for {name}.{key} cannot be represented in the settings file")
    return result


def _assert_current(snapshot: SettingsSnapshot) -> None:
    expected = snapshot.text.encode("utf-8") if snapshot._exists else None
    if _read_bytes(snapshot.path) != expected:
        raise SettingsConflictError(f"Settings changed on disk: {snapshot.path}")


@contextmanager
def _profile_lock(path: Path):
    """Serialize JSON transactions between processes, including during migration."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.lock")
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_replace(
    path: Path, data: bytes, *, previous: SettingsSnapshot | None = None,
    expected: object = _MISSING, mode: int | None = None,
) -> None:
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w+b", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            staged = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            handle.seek(0)
            if handle.read() != data:
                raise OSError(f"The staged settings could not be read back: {path}")
        if mode is not None:
            staged.chmod(mode)
        if previous is not None:
            _assert_current(previous)
        if expected is not _MISSING and _read_bytes(path) != expected:
            raise SettingsConflictError(f"Settings changed on disk: {path}")
        os.replace(staged, path)
    finally:
        if staged is not None:
            try:
                staged.unlink(missing_ok=True)
            except PermissionError:
                staged.chmod(stat.S_IREAD | stat.S_IWRITE)
                staged.unlink(missing_ok=True)


def last_good_settings_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.last-good")


def _save_snapshot(snapshot: SettingsSnapshot, result: SettingsSnapshot) -> SettingsSnapshot:
    _assert_current(snapshot)
    if result.text == snapshot.text:
        return snapshot
    path = snapshot.path
    try:
        mode = stat.S_IMODE(path.stat().st_mode) if snapshot._exists else None
    except FileNotFoundError as exc:
        raise SettingsConflictError(f"Settings changed on disk: {path}") from exc
    if snapshot.document is not None and snapshot._exists:
        previous = snapshot.text.encode("utf-8")
        backup = last_good_settings_path(path)
        try:
            _make_snapshot(path, snapshot.text)
        except SettingsJsonError:
            _archive_damaged_profile(path, previous)
            if not backup.exists():
                _atomic_replace(backup, result.text.encode("utf-8"), expected=None)
        else:
            _atomic_replace(backup, previous)
    _atomic_replace(path, result.text.encode("utf-8"), previous=snapshot, mode=mode)
    return result


def save_settings_batch(snapshot: SettingsSnapshot, changes: SettingsChanges) -> SettingsSnapshot:
    """Save all changes together if the file still matches the editor snapshot."""
    result = preview_settings_batch(snapshot, changes)
    with _SAVE_LOCK:
        if result is snapshot or result.text == snapshot.text:
            _assert_current(snapshot)
            return snapshot
        if snapshot.document is not None:
            with _profile_lock(snapshot.path):
                return _save_snapshot(snapshot, result)
        return _save_snapshot(snapshot, result)


def _archive_damaged_profile(path: Path, previous: bytes) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    archive = path.with_name(f"{path.name}.damaged-{timestamp}")
    _atomic_replace(archive, previous, expected=None)
    return archive


def repair_settings_profile(path: Path, changes: SettingsChanges) -> SettingsSnapshot:
    """Explicitly correct a parseable JSON document while retaining the previous valid backup."""
    path = path.resolve()
    if path.suffix.casefold() != ".json":
        raise SettingsJsonError(f"{path}: choose the active JSON profile to repair.")
    with _SAVE_LOCK, _profile_lock(path):
        text = _read_text(path)
        if text is None:
            raise FileNotFoundError(f"Settings file not found: {path}")
        snapshot = _make_snapshot(path, text, validate_json=False)
        result = preview_settings_batch(snapshot, changes)
        return _save_snapshot(snapshot, result)


def restore_last_good_profile(path: Path) -> Path | None:
    """Validate and restore a previous profile, retaining the replaced file for recovery."""
    path = path.resolve()
    if path.suffix.casefold() != ".json":
        raise SettingsJsonError(f"{path}: choose the active JSON profile to restore.")
    with _SAVE_LOCK, _profile_lock(path):
        backup = last_good_settings_path(path)
        text = _read_text(backup)
        if text is None:
            raise FileNotFoundError(f"Recovery copy not found: {backup}")
        try:
            _make_snapshot(path, text)
        except SettingsJsonError as exc:
            raise SettingsJsonError(f"Recovery copy {backup} cannot be restored. {exc}") from exc
        previous = _read_bytes(path)
        archive = _archive_damaged_profile(path, previous) if previous is not None else None
        _atomic_replace(path, text.encode("utf-8"), expected=previous)
        return archive


def rebase_settings_changes(base: SettingsSnapshot, latest: SettingsSnapshot, changes: SettingsChanges) -> dict:
    """Merge independent edits against a newer file and report conflicting fields."""
    if base.path != latest.path:
        raise SettingsConflictError("Cannot merge settings from different profiles.")
    desired = preview_settings_batch(base, changes)

    def fields(snapshot: SettingsSnapshot) -> dict:
        document = snapshot.document
        if document is not None:
            values = {
                (section.casefold(), key): ("inherited", json.dumps(value, ensure_ascii=False))
                for section, options in snapshot.settings.items() for key, value in options.items()
            }
            unconverted = document.get("_migration", {}).get("unconverted", {})
            for section, options in snapshot.raw_settings.items():
                name = section.casefold()
                explicit = {**unconverted.get(name, {}), **document.get(name, {})}
                values.update({(name, key): ("explicit", json.dumps(explicit[key], ensure_ascii=False)) for key in options})
            return values
        return {(section.casefold(), key.casefold()): value
                for section, options in snapshot.raw_settings.items() for key, value in options.items()}

    before, current, wanted = map(fields, (base, latest, desired))
    result = {}
    conflicts = []
    for section, options in changes.items():
        normalized = _section_key(section) if base.document is not None else section.strip().casefold()
        for key, value in options.items():
            identity = (normalized, option_key(normalized, key) if base.document is not None else key.strip().casefold())
            newest, proposal = current.get(identity, _MISSING), wanted.get(identity, _MISSING)
            if newest == proposal:
                continue
            if newest != before.get(identity, _MISSING):
                conflicts.append(f"{section}.{key}")
            else:
                result.setdefault(section, {})[key] = value
    if conflicts:
        raise SettingsConflictError(f"Settings changed in both the editor and on disk: {', '.join(conflicts)}")
    return result


def update_setting_value(
    settings: Dict[str, Dict[str, Any]],
    section: str,
    key: str,
    value: Any,
) -> None:
    """Update the in-memory settings dictionary using the loader's lowercase key convention."""
    if not isinstance(settings, dict):
        return
    section_name = str(section or "").strip() or "DEFAULT"
    key_name = str(key or "").strip() or "value"
    settings.setdefault(section_name, {})[key_name.lower()] = value


def persist_setting_value(
    section: str,
    key: str,
    value: Any,
    filepath: Optional[Union[str, Path]] = None,
) -> Path:
    """Persist a single settings value to the config file while preserving existing keys."""
    section_name = str(section or "").strip() or "DEFAULT"
    key_name = str(key or "").strip() or "VALUE"
    return _persist_single(section_name, key_name, value, filepath).path


def _persist_single(section: str, key: str, value: Any, filepath: str | Path | None) -> SettingsSnapshot:
    path = resolve_settings_path(filepath)
    with _SAVE_LOCK:
        if path.suffix.casefold() == ".json":
            with _profile_lock(path):
                snapshot = _make_snapshot(path, _read_text(path))
                result = preview_settings_batch(snapshot, {section: {key: value}})
                return _save_snapshot(snapshot, result)
        rendered = value if isinstance(value, (str, int, float, bool)) else str(value)
        snapshot = _make_snapshot(path, _read_text(path))
        return save_settings_batch(snapshot, {section: {key: rendered}})


def update_and_persist_setting(
    settings: Dict[str, Dict[str, Any]],
    section: str,
    key: str,
    value: Any,
    filepath: Optional[Union[str, Path]] = None,
) -> Path:
    """Keep in-memory settings and the underlying file in sync."""
    section_name = str(section or "").strip() or "DEFAULT"
    key_name = str(key or "").strip() or "VALUE"
    with _SAVE_LOCK:
        snapshot = _persist_single(section_name, key_name, value, filepath)
        if snapshot.document is None:
            update_setting_value(settings, _section_name(section_name, snapshot.raw_settings), key_name, value)
        elif isinstance(settings, dict):
            section_key = _section_key(section_name)
            key = option_key(section_key, key_name)
            name = section_key.upper()
            options = dict(settings.get(name, {}))
            saved = snapshot.settings.get(name, {})
            if key in saved:
                options[key] = saved[key]
            else:
                options.pop(key, None)
            settings[name] = options
        return snapshot.path
