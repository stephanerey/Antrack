"""Read and update Antrack configuration files."""

from __future__ import annotations

import configparser
import io
import logging
import os
import stat
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Union

from antrack.utils.paths import get_config_path

logger = logging.getLogger("settings_loader")
_SAVE_LOCK = threading.RLock()
SettingsValue = str | int | float | bool
SettingsChanges = Mapping[str, Mapping[str, SettingsValue]]


class SettingsConflictError(RuntimeError):
    """The settings file changed after it was opened for editing."""


@dataclass(frozen=True, slots=True)
class SettingsSnapshot:
    path: Path
    text: str
    settings: dict[str, dict[str, Any]]
    raw_settings: dict[str, dict[str, str]]
    _exists: bool = True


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
    """Resolve settings.txt path, honoring ANTRACK_CONFIG_PATH if set.

    Args:
        explicit_path: Optional explicit path to use instead of defaults.

    Returns:
        A resolved Path to the settings file.
    """
    if explicit_path:
        return Path(explicit_path).expanduser().resolve()
    return get_config_path()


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
    return _runtime_values(_parse_config(path, text))


def _read_text(path: Path) -> str | None:
    data = _read_bytes(path)
    return data.decode("utf-8") if data is not None else None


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


def _make_snapshot(path: Path, text: str | None) -> SettingsSnapshot:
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


def open_settings_snapshot(filepath: str | Path | None = None) -> SettingsSnapshot:
    """Open the source text and both the application and editor views of its values."""
    path = resolve_settings_path(filepath)
    text = _read_text(path)
    if text is None:
        raise FileNotFoundError(f"Settings file not found: {path}")
    return _make_snapshot(path, text)


def _section_name(name: str, sections: Mapping) -> str:
    if name in sections:
        return name
    matches = [section for section in sections if section.casefold() == name.casefold()]
    if len(matches) > 1:
        raise ValueError(f"Use the exact spelling of the settings section {name!r}")
    return matches[0] if matches else name


def _render_value(value: SettingsValue) -> str:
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


def save_settings_batch(snapshot: SettingsSnapshot, changes: SettingsChanges) -> SettingsSnapshot:
    """Save all changes together if the file still matches the editor snapshot."""
    with _SAVE_LOCK:
        _assert_current(snapshot)
        result = preview_settings_batch(snapshot, changes)
        if result.text == snapshot.text:
            return snapshot

        path = snapshot.path
        try:
            mode = stat.S_IMODE(path.stat().st_mode) if snapshot._exists else None
        except FileNotFoundError as exc:
            raise SettingsConflictError(f"Settings changed on disk: {path}") from exc
        staged = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
            ) as handle:
                staged = Path(handle.name)
                handle.write(result.text.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                staged.chmod(mode)
            _assert_current(snapshot)
            os.replace(staged, path)
        finally:
            if staged is not None:
                try:
                    staged.unlink(missing_ok=True)
                except PermissionError:
                    staged.chmod(stat.S_IREAD | stat.S_IWRITE)
                    staged.unlink(missing_ok=True)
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
    rendered = value if isinstance(value, (str, int, float, bool)) else str(value)
    with _SAVE_LOCK:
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
        update_setting_value(settings, _section_name(section_name, snapshot.raw_settings), key_name, value)
        return snapshot.path
