"""User-defined pointing targets stored independently from distributed catalogues."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
import json
import math
from pathlib import Path
import re
from threading import RLock
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from antrack.utils.settings_loader import SettingsConflictError, _atomic_replace, _profile_lock


_CATEGORIES = {"Solar System", "Artificial Satellite", "Spacecraft", "Star", "Radio Source"}
_DECIMAL = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
_HMS = re.compile(r"([0-9]+)(?:\s*[:h]\s*|\s+)([0-9]+)(?:\s*[:m]\s*|\s+)([0-9]+(?:\.[0-9]+)?)s?", re.I)
_DMS = re.compile(r"""([0-9]+)(?:\s*[:°d]\s*|\s+)([0-9]+)(?:\s*[:'′]\s*|\s+)([0-9]+(?:\.[0-9]+)?)["″]?""", re.I)


def _check_angle(value: float | None, limit: int) -> None:
    if type(value) not in (float, int) or not (
        -90 <= value <= 90 if limit == 90 else 0 <= value < limit
    ):
        if limit == 90:
            raise ValueError("Declination and elevation must be between −90° and +90°.")
        if limit == 24:
            raise ValueError("Right ascension must be in the range 0 to less than 24 hours.")
        raise ValueError("Azimuth must be in the range 0 to less than 360°.")


def _parse(text: str, limit: int) -> float:
    if not isinstance(text, str) or len(text) > 100:
        raise ValueError("Invalid coordinate.")
    value = text.strip().replace("−", "-").replace(",", ".")
    negative = value.startswith("-")
    if value.startswith(("-", "+")):
        value = value[1:]
    if limit != 24:
        value = value.removesuffix("°").rstrip()
    if _DECIMAL.fullmatch(value):
        number = float(value)
    elif parts := (_HMS if limit == 24 else _DMS).fullmatch(value):
        units, minutes, seconds = map(float, parts.groups())
        if minutes >= 60 or seconds >= 60:
            raise ValueError("Minutes and seconds must be less than 60.")
        number = units + minutes / 60 + seconds / 3600
    else:
        pattern = "hh:mm:ss.s or decimal hours" if limit == 24 else "dd:mm:ss.s or decimal degrees"
        raise ValueError(f"Enter a coordinate in {pattern}.")
    number = -number if negative else number
    _check_angle(number, limit)
    return number


def parse_ra(text: str) -> float:
    """Parse right ascension in hours, including sexagesimal input."""
    return _parse(text, 24)


def parse_angle(text: str, *, azimuth: bool = False) -> float:
    """Parse degrees, preserving the sign of a negative zero degree field."""
    return _parse(text, 360 if azimuth else 90)


def _format(value: float, limit: int) -> str:
    _check_angle(value, limit)
    # Round before splitting the fields so 59.99 seconds carries into the next minute.
    units, remainder = divmod(round(abs(value) * 36_000), 36_000)
    minutes, tenths = divmod(remainder, 600)
    sign = ""
    if limit == 90:
        sign = "-" if math.copysign(1, value) < 0 else "+"
    else:
        units %= limit
    width = 3 if limit == 360 else 2
    return f"{sign}{units:0{width}d}:{minutes:02d}:{tenths / 10:04.1f}"


def format_ra(value: float) -> str:
    return _format(value, 24)


def format_angle(value: float, *, azimuth: bool = False) -> str:
    return _format(value, 360 if azimuth else 90)


def _timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Enter a UTC timestamp such as 2027-04-01T00:00:00Z.") from exc
    if parsed.utcoffset() != timedelta(0) or not value.endswith(("Z", "+00:00")):
        raise ValueError("A UTC timestamp must include Z or +00:00.")
    return parsed


def _check_csv_source(path: str, url: str) -> None:
    if bool(path) == bool(url):
        raise ValueError("Choose either a local CSV file or an HTTPS URL.")
    if path:
        location = Path(path)
        if not location.is_absolute() or location.drive.startswith("\\\\") or path.startswith("//") or "\x00" in path:
            raise ValueError("Choose an absolute local path for the CSV file.")
        return
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.fragment or parts.port == 0 or any(c.isspace() or not c.isprintable() for c in url)):
        raise ValueError("Enter a public HTTPS URL without credentials or a fragment.")
    # The downloader checks the resolved addresses too. Never perform DNS lookups in the editor.
    try:
        address = ip_address(parts.hostname)
    except ValueError:
        if parts.hostname.rstrip(".").casefold() == "localhost":
            raise ValueError("The CSV URL must point to a public host.") from None
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("The CSV URL must point to a public host.")


@dataclass(frozen=True, slots=True)
class CustomObject:
    name: str
    category: str
    source: str
    uid: str = field(default_factory=lambda: str(uuid4()))
    az_deg: float | None = None
    el_deg: float | None = None
    ra_hours: float | None = None
    dec_deg: float | None = None
    target_id: str = ""
    csv_path: str = ""
    url: str = ""
    description: str = ""
    approximate: bool = False
    automatic_update: bool = True
    expires_utc: str = ""
    created_utc: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))

    @property
    def query(self) -> str:
        return f"user:{self.uid}"

    def expired(self, when: datetime) -> bool:
        return bool(self.expires_utc) and when >= _timestamp(self.expires_utc)

    def validate(self) -> None:
        strings = (self.name, self.category, self.source, self.uid, self.target_id, self.csv_path,
                   self.url, self.description, self.expires_utc, self.created_utc)
        if not all(isinstance(item, str) for item in strings) or not all(
            isinstance(flag, bool) for flag in (self.approximate, self.automatic_update)
        ):
            raise ValueError("Invalid custom object field type.")
        if not self.name.strip() or len(self.name) > 128 or not self.name.isprintable():
            raise ValueError("Enter a name of 1 to 128 printable characters.")
        if str(UUID(self.uid)) != self.uid:
            raise ValueError("Invalid custom object identifier.")
        if self.category not in _CATEGORIES:
            raise ValueError("Unknown object category.")
        _timestamp(self.created_utc)
        if self.expires_utc:
            _timestamp(self.expires_utc)
        for source, value, limit in (
            ("azel", self.az_deg, 360), ("azel", self.el_deg, 90),
            ("radec", self.ra_hours, 24), ("radec", self.dec_deg, 90),
        ):
            if self.source == source or value is not None:
                _check_angle(value, limit)
        if self.source == "norad":
            if not re.fullmatch(r"[0-9]{1,9}", self.target_id) or not int(self.target_id):
                raise ValueError("Enter a positive NORAD catalogue number.")
        elif self.source == "horizons":
            if not re.fullmatch(r"-?[0-9]{1,12}|[0-9]{1,12};", self.target_id):
                raise ValueError("Enter a numeric Horizons ID, e.g. -31 or 469219; for an asteroid.")
        elif self.source == "csv":
            _check_csv_source(self.csv_path, self.url)
        elif self.source not in ("azel", "radec"):
            raise ValueError("Unknown position source.")


def store_path(profile_path: Path) -> Path:
    """Keep distinct settings profiles in a shared folder isolated from one another."""
    profile = Path(profile_path)
    prefix = "" if profile.name.casefold() == "settings.json" else f"{profile.stem}."
    return profile.with_name(f"{prefix}custom_objects.json")


def _check_names(objects: dict[str, CustomObject]) -> None:
    if len({(obj.category, obj.name.strip().casefold()) for obj in objects.values()}) != len(objects):
        raise ValueError("A custom object with that name already exists in this category.")


class CustomObjectStore:
    """Share immutable entries with workers and commit user edits atomically."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = RLock()
        self._entries: dict[str, CustomObject] = {}
        self._original: bytes | None = None
        try:
            self._original = self.path.read_bytes()
        except FileNotFoundError:
            return
        try:
            data = json.loads(self._original.decode("utf-8-sig"))
            if (not isinstance(data, dict) or set(data) != {"version", "objects"}
                    or type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["objects"], list)):
                raise ValueError("Unsupported custom object catalogue format.")
            for record in data["objects"]:
                if not isinstance(record, dict) or not {"uid", "created_utc"} <= record.keys():
                    raise ValueError("Missing identity or creation date.")
                obj = CustomObject(**record)
                obj.validate()
                if obj.query in self._entries:
                    raise ValueError("Duplicate custom object identifier.")
                self._entries[obj.query] = obj
            _check_names(self._entries)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError(f"Cannot load {self.path}: {exc}") from exc

    def all(self) -> tuple[CustomObject, ...]:
        with self._lock:
            return tuple(self._entries.values())

    def get(self, query: str) -> CustomObject | None:
        with self._lock:
            return self._entries.get(query)

    def save(self, obj: CustomObject) -> None:
        obj.validate()
        with self._lock:
            entries = {**self._entries, obj.query: obj}
            _check_names(entries)
            self._commit(entries)

    def delete(self, query: str) -> None:
        with self._lock:
            if query not in self._entries:
                raise ValueError("Custom object not found.")
            entries = self._entries.copy()
            del entries[query]
            self._commit(entries)

    def _commit(self, entries: dict[str, CustomObject]) -> None:
        data = {"version": 1, "objects": [asdict(obj) for obj in entries.values()]}
        payload = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        try:
            with _profile_lock(self.path):
                _atomic_replace(self.path, payload, expected=self._original)
        except SettingsConflictError as exc:
            raise ValueError("Custom objects changed on disk. Reload the profile before editing.") from exc
        self._entries = entries
        self._original = payload
