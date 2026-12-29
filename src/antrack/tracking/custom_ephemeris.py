"""User-supplied ICRS tables. Network requests run only in explicit refreshes."""

from __future__ import annotations

from bisect import bisect_left
import csv
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import io
from ipaddress import ip_address
import math
from pathlib import Path
import socket
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic, time
from urllib.parse import urlsplit

from antrack.tracking.custom_objects import CustomObject, parse_angle, parse_ra


_MAX_BYTES = 4 * 1024 * 1024
_MAX_SAMPLES = 50_000
_TIMEOUT_S = 15
_REFRESH_S = 3600
_RETRY_S = 300
_FILE_CHECK_S = 5


def _direction(ra_hours: float, dec_deg: float) -> tuple[float, float, float]:
    ra, dec = math.radians(15 * ra_hours), math.radians(dec_deg)
    return math.cos(dec) * math.cos(ra), math.cos(dec) * math.sin(ra), math.sin(dec)


@dataclass(frozen=True, slots=True)
class EphemerisTable:
    epochs: tuple[datetime, ...]
    samples: tuple[tuple[float, float], ...]

    @property
    def start(self) -> datetime:
        return self.epochs[0]

    @property
    def end(self) -> datetime:
        return self.epochs[-1]

    def at(self, when: datetime) -> tuple[float, float] | None:
        """Interpolate along the shorter great-circle arc. Do not extrapolate."""
        if when.utcoffset() is None:
            raise ValueError("An observation time with a UTC offset is required.")
        if not self.start <= when <= self.end:
            return None
        i = bisect_left(self.epochs, when)
        if self.epochs[i] == when:
            return self.samples[i]
        start = self.epochs[i - 1]
        fraction = (when - start) / (self.epochs[i] - start)
        a = _direction(*self.samples[i - 1])
        b = _direction(*self.samples[i])
        # Chord length is well-conditioned even for sub-arcsecond separations.
        arc = 2 * math.asin(min(1.0, math.dist(a, b) / 2))
        if arc < 1e-12:
            return self.samples[i - 1]
        left, right = math.sin((1 - fraction) * arc), math.sin(fraction * arc)
        x, y, z = (left * v + right * w for v, w in zip(a, b, strict=True))
        ra = math.degrees(math.atan2(y, x)) / 15
        # A tiny negative value can round to exactly 24 after taking the modulus.
        return (0.0 if abs(ra) < 1e-14 else ra % 24), math.degrees(math.atan2(z, math.hypot(x, y)))


def _parse_table(data: bytes) -> EphemerisTable:
    if len(data) > _MAX_BYTES:
        raise ValueError("CSV ephemeris exceeds 4 MiB.")
    try:
        reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    except UnicodeDecodeError as exc:
        raise ValueError("CSV ephemeris must use UTF-8.") from exc
    epochs, samples = [], []
    try:
        headers = [field.strip().casefold() for field in next(reader, [])]
        fields = ("utc", "ra_hms", "dec_dms")
        if any(headers.count(field) != 1 for field in fields):
            raise ValueError("Expected CSV columns UTC,RA_hms,DEC_dms.")
        t, ra, dec = (headers.index(field) for field in fields)
        for row in reader:
            if not row:
                continue
            if len(row) != len(headers):
                raise ValueError("Incorrect number of columns.")
            if len(samples) >= _MAX_SAMPLES:
                raise ValueError("CSV ephemeris exceeds 50,000 samples.")
            timestamp = row[t].strip()
            try:
                epoch = datetime.fromisoformat(timestamp)
            except ValueError as exc:
                raise ValueError("Invalid ISO 8601 timestamp.") from exc
            if epoch.utcoffset() != timedelta(0) or not timestamp.endswith(("Z", "+00:00")):
                raise ValueError("Use ISO 8601 UTC times ending in Z or +00:00.")
            if epochs and epoch <= epochs[-1]:
                raise ValueError("UTC times must be strictly increasing.")
            sample = parse_ra(row[ra]), parse_angle(row[dec])
            if samples and math.dist(_direction(*sample), _direction(*samples[-1])) >= 2 - 1e-12:
                raise ValueError("Opposite sky directions require an intermediate sample.")
            epochs.append(epoch)
            samples.append(sample)
    except (csv.Error, ValueError, OverflowError) as exc:
        raise ValueError(f"CSV line {reader.line_num}: {exc}") from exc
    if len(samples) < 2:
        raise ValueError("At least two CSV samples are required.")
    return EphemerisTable(tuple(epochs), tuple(samples))


def read_ephemeris(path: Path) -> EphemerisTable:
    """Read a bounded UTF-8 file in UTC,RA_hms,DEC_dms format."""
    try:
        if path.as_posix().startswith("//"):
            raise ValueError("Select a local CSV file, or use a public HTTPS URL.")
        if not path.is_file():
            raise ValueError(f"CSV file not found: {path.name}")
        with path.open("rb") as stream:
            return _parse_table(stream.read(_MAX_BYTES + 1))
    except OSError as exc:
        raise ValueError(f"Cannot read CSV file {path.name}: {exc.strerror}") from exc


class _PublicHTTPSConnection(HTTPSConnection):
    """Validate all DNS results, then connect to the vetted address with original SNI."""

    def connect(self) -> None:
        addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        for _, _, _, _, address in addresses:
            ip = ip_address(address[0])
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise ValueError("Only public HTTPS addresses are allowed for CSV updates.")
        deadline = monotonic() + _TIMEOUT_S
        for family, socktype, proto, _, address in addresses:
            if monotonic() >= deadline:
                break
            with socket.socket(family, socktype, proto) as sock:
                sock.settimeout(max(0.1, deadline - monotonic()))
                try:
                    sock.connect(address)
                except OSError:
                    continue
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
        raise ValueError("Could not connect to the CSV server.")


def _download(url: str) -> bytes:
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.fragment or any(ord(char) < 32 for char in url)):
        raise ValueError("Use a public HTTPS URL without credentials or a fragment.")
    connection = _PublicHTTPSConnection(parts.hostname, parts.port or 443, timeout=_TIMEOUT_S)
    path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    try:
        connection.request("GET", path, headers={"Accept": "text/csv", "Connection": "close"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError(f"CSV download returned HTTP {response.status}. Use a direct link.")
            length = response.length
            if length is not None and length > _MAX_BYTES:
                raise ValueError("CSV ephemeris exceeds 4 MiB.")
            deadline = monotonic() + _TIMEOUT_S
            data = bytearray()
            while len(data) <= _MAX_BYTES:
                if monotonic() >= deadline:
                    raise ValueError("CSV download timed out.")
                chunk = response.read1(min(65536, _MAX_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            if length is not None and len(data) != length:
                raise ValueError("Incomplete CSV download.")
            return bytes(data)
    except (OSError, HTTPException, UnicodeError) as exc:
        raise ValueError(f"CSV download failed ({type(exc).__name__}).") from exc
    finally:
        connection.close()


def _replace_cache(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as handle:
        handle.write(data)
        handle.close()
        Path(handle.name).replace(path)


@dataclass(slots=True)
class _Entry:
    table: EphemerisTable | None = None
    error: str = ""
    next_check: float = 0.0
    modified_ns: int | None = None
    refreshing: bool = False


class CsvEphemerisCache:
    """Keep immutable samples available to tracking while a worker updates a source."""

    def __init__(self, cache_dir: Path):
        self._directory = cache_dir
        self._entries: dict[str, _Entry] = {}
        self._lock = Lock()

    def _path(self, obj: CustomObject) -> Path:
        if obj.url:
            return self._directory / (sha256(obj.url.encode()).hexdigest() + ".csv")
        return Path(obj.csv_path)

    def _entry(self, obj: CustomObject) -> _Entry:
        key = obj.url or obj.csv_path
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                return entry
        # Never hold the cache lock while accessing the filesystem.
        entry = _Entry()
        path = self._path(obj)
        try:
            if not obj.url or path.exists():
                stat = path.stat()
                entry.table = read_ephemeris(path)
                entry.modified_ns = stat.st_mtime_ns
                age = max(0.0, time() - stat.st_mtime)
                entry.next_check = monotonic() + (_REFRESH_S - age if obj.url else _FILE_CHECK_S)
        except (OSError, ValueError) as exc:
            entry.error = str(exc)
            entry.next_check = 0 if obj.url else monotonic() + _FILE_CHECK_S
        with self._lock:
            return self._entries.setdefault(key, entry)

    def get(self, obj: CustomObject) -> EphemerisTable | None:
        return self._entry(obj).table

    def error(self, obj: CustomObject) -> str:
        return self._entry(obj).error

    def due(self, obj: CustomObject) -> bool:
        entry = self._entry(obj)
        with self._lock:
            return not entry.refreshing and monotonic() >= entry.next_check

    def refresh(self, obj: CustomObject, force: bool = False) -> EphemerisTable:
        """Synchronous worker operation. A failed transfer never replaces valid data."""
        entry = self._entry(obj)
        with self._lock:
            if entry.refreshing or (not force and monotonic() < entry.next_check):
                if entry.table is not None:
                    return entry.table
                raise ValueError(entry.error or "CSV refresh in progress.")
            entry.refreshing = True
        path = self._path(obj)
        try:
            modified_ns = None
            if obj.url:
                data = _download(obj.url)
                table = _parse_table(data)
                _replace_cache(path, data)
            else:
                modified_ns = path.stat().st_mtime_ns
                table = entry.table
                if force or table is None or modified_ns != entry.modified_ns:
                    table = read_ephemeris(path)
            with self._lock:
                entry.table = table
                entry.modified_ns = modified_ns
                entry.error = ""
                entry.next_check = monotonic() + (_REFRESH_S if obj.url else _FILE_CHECK_S)
            return table
        except (OSError, ValueError) as exc:
            with self._lock:
                entry.error = str(exc)
                entry.next_check = monotonic() + (_RETRY_S if obj.url else _FILE_CHECK_S)
            raise ValueError(str(exc)) from exc
        finally:
            with self._lock:
                entry.refreshing = False
