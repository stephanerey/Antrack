"""Dated Horizons topocentric pointing for one configured spacecraft flyby."""

from __future__ import annotations

import csv
import hashlib
import math
import re
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from threading import Lock
from time import monotonic

from antrack.tracking.horizons import HorizonsSpacecraftClient, _datetime_to_jd


PRECISION_SECTION = "SPACECRAFT_PRECISION"
MAX_PRECISION_WINDOW = timedelta(hours=24)
PRECISION_STEP_S = 10
_PREFETCH_LEAD = timedelta(hours=2)
_EPOCH_TOLERANCE_DAYS = 0.001 / 86400.0
_MAX_GAP_DAYS = (PRECISION_STEP_S + 0.002) / 86400.0
_RETRY_S = 15 * 60.0
_NO_COVERAGE_RETRY_S = 3600.0
_COLUMNS = ("JD_UTC", "RA_hours", "DEC_deg", "AZ_deg", "EL_deg", "Delta_AU", "Deldot_km_s")
_LIVE_RATE_WINDOW = timedelta(minutes=20)
_LIVE_RATE_MARGIN = timedelta(minutes=2)


def _utc_iso(value: object, key: str) -> datetime:
    try:
        date = datetime.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise ValueError(f"{key} must be an ISO 8601 UTC datetime ending in Z or +00:00.") from exc
    if date.utcoffset() != timedelta(0):
        raise ValueError(f"{key} must specify UTC with Z or +00:00.")
    return date.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class PrecisionWindow:
    target: str
    start_utc: datetime
    end_utc: datetime

    def __post_init__(self) -> None:
        if not self.target.strip():
            raise ValueError("Flyby precision requires a spacecraft target.")
        if any(value.utcoffset() != timedelta(0) for value in (self.start_utc, self.end_utc)):
            raise ValueError("Flyby precision requires a UTC time window.")
        duration = self.end_utc - self.start_utc
        if not timedelta(0) < duration <= MAX_PRECISION_WINDOW:
            raise ValueError("The flyby precision window must have a positive duration of at most 24 hours.")


def load_precision_window(settings: Mapping[str, Mapping[str, object]]) -> PrecisionWindow | None:
    """Read an optional precision window from the nested file settings."""
    raw = next((values for key, values in settings.items() if key.upper() == PRECISION_SECTION), {})
    options = {key.upper(): value for key, value in raw.items()}
    enabled = str(options.get("ENABLED", "false")).strip().casefold()
    if enabled in {"false", "off", "no", "0", "0.0"}:
        return None
    if enabled not in {"true", "on", "yes", "1", "1.0"}:
        raise ValueError("Flyby precision ENABLED must be true or false.")
    return PrecisionWindow(
        str(options.get("TARGET") or "").strip(),
        _utc_iso(options.get("START_UTC"), "START_UTC"),
        _utc_iso(options.get("END_UTC"), "END_UTC"),
    )


@dataclass(frozen=True, slots=True)
class ObserverSite:
    longitude_deg: float
    latitude_deg: float
    elevation_m: float

    def __post_init__(self) -> None:
        if not (-180.0 <= self.longitude_deg <= 180.0 and -90.0 <= self.latitude_deg <= 90.0
                and math.isfinite(self.elevation_m)):
            raise ValueError("Invalid WGS84 flyby observer coordinates.")

    @property
    def horizons_coordinates(self) -> str:
        # Horizons accepts east longitude, geodetic latitude, and height in km.
        longitude = 0.0 if self.longitude_deg == 0.0 else self.longitude_deg
        latitude = 0.0 if self.latitude_deg == 0.0 else self.latitude_deg
        elevation_km = 0.0 if self.elevation_m == 0.0 else self.elevation_m / 1000.0
        return f"{longitude:.9f},{latitude:.9f},{elevation_km:.9f}"


@dataclass(frozen=True, slots=True)
class PrecisionSample:
    ra_hours: float
    dec_deg: float
    az_deg: float
    el_deg: float
    distance_au: float
    range_rate_km_s: float


@dataclass(frozen=True, slots=True)
class FlybyTable:
    """Raw, validated Horizons samples and the spacing between them."""

    source: str
    times_utc: tuple[datetime, ...]
    samples: tuple[PrecisionSample, ...]
    gap_count: int
    largest_interval_s: float | None


@dataclass(frozen=True, slots=True)
class FlybyDiagnostics:
    window: PrecisionWindow
    site: ObserverSite | None
    target_id: str | None
    state: str
    detail: str | None
    loading: bool
    nominal_step_s: int
    table: FlybyTable | None


class PrecisionStatus(StrEnum):
    OUTSIDE_WINDOW = "outside_window"
    PENDING = "pending"
    READY = "ready"
    UNAVAILABLE = "unavailable"
    COOLDOWN = "cooldown"


def _direction(longitude_deg: float, latitude_deg: float) -> tuple[float, float, float]:
    longitude = math.radians(longitude_deg)
    latitude = math.radians(latitude_deg)
    cos_latitude = math.cos(latitude)
    return cos_latitude * math.cos(longitude), cos_latitude * math.sin(longitude), math.sin(latitude)


def _interpolate_direction(left, right, weight: float) -> tuple[float, float] | None:
    x, y, z = (a + weight * (b - a) for a, b in zip(left, right, strict=True))
    horizontal = math.hypot(x, y)
    if math.hypot(horizontal, z) < 1e-6:
        return None
    return math.degrees(math.atan2(y, x)) % 360.0, math.degrees(math.atan2(z, horizontal))


@dataclass(frozen=True, slots=True)
class _Trajectory:
    epochs: tuple[float, ...]
    samples: tuple[PrecisionSample, ...]

    def covers(self, start: float, end: float) -> bool:
        return bool(
            len(self.epochs) >= 2
            and self.epochs[0] <= start + _EPOCH_TOLERANCE_DAYS
            and self.epochs[-1] >= end - _EPOCH_TOLERANCE_DAYS
            and all(right - left <= _MAX_GAP_DAYS for left, right in zip(self.epochs, self.epochs[1:]))
        )

    def at(self, epoch: float) -> PrecisionSample | None:
        index = bisect_left(self.epochs, epoch)
        if index < len(self.epochs) and abs(self.epochs[index] - epoch) <= _EPOCH_TOLERANCE_DAYS:
            return self.samples[index]
        if index and abs(self.epochs[index - 1] - epoch) <= _EPOCH_TOLERANCE_DAYS:
            return self.samples[index - 1]
        if index == 0 or index == len(self.epochs):
            return None
        interval = self.epochs[index] - self.epochs[index - 1]
        if interval > _MAX_GAP_DAYS:
            return None
        weight = (epoch - self.epochs[index - 1]) / interval
        left, right = self.samples[index - 1:index + 1]
        horizontal = _interpolate_direction(
            _direction(left.az_deg, left.el_deg), _direction(right.az_deg, right.el_deg), weight,
        )
        equatorial = _interpolate_direction(
            _direction(15.0 * left.ra_hours, left.dec_deg), _direction(15.0 * right.ra_hours, right.dec_deg), weight,
        )
        if horizontal is None or equatorial is None:
            return None
        return PrecisionSample(
            equatorial[0] / 15.0, equatorial[1], *horizontal,
            left.distance_au + weight * (right.distance_au - left.distance_au),
            left.range_rate_km_s + weight * (right.range_rate_km_s - left.range_rate_km_s),
        )


def _parse_rows(lines: Iterable[list[str]], *, observer_result: bool) -> _Trajectory:
    rows: dict[float, PrecisionSample] = {}
    for fields in lines:
        try:
            if observer_result:
                # Time, solar and lunar presence, then quantities 1, 4, and 20.
                epoch = float(fields[0])
                ra, dec, az, el, distance, velocity = map(float, fields[3:9])
                ra /= 15.0
            else:
                epoch, ra, dec, az, el, distance, velocity = map(float, fields)
        except (IndexError, ValueError):
            continue
        if (all(map(math.isfinite, (epoch, ra, dec, az, el, distance, velocity))) and distance > 0.0
                and 0.0 <= ra <= 24.0 and -90.0 <= dec <= 90.0 and 0.0 <= az <= 360.0 and -90.0 <= el <= 90.0):
            rows[epoch] = PrecisionSample(ra % 24.0, dec, az % 360.0, el, distance, velocity)
    epochs = tuple(sorted(rows))
    return _Trajectory(epochs, tuple(rows[epoch] for epoch in epochs))


def _request_site_trajectory(
    client: HorizonsSpacecraftClient, site: ObserverSite, target_id: str, first: datetime, last: datetime,
) -> _Trajectory:
    intervals = math.ceil((last - first).total_seconds() / PRECISION_STEP_S)
    result = client._request({
        "format": "json", "COMMAND": target_id, "OBJ_DATA": "NO", "MAKE_EPHEM": "YES",
        "EPHEM_TYPE": "OBSERVER", "CENTER": "coord@399", "COORD_TYPE": "GEODETIC",
        "SITE_COORD": site.horizons_coordinates,
        "START_TIME": first.strftime("%Y-%m-%d %H:%M:%S.%f"),
        "STOP_TIME": last.strftime("%Y-%m-%d %H:%M:%S.%f"),
        "STEP_SIZE": str(intervals), "TIME_TYPE": "UT", "TIME_DIGITS": "FRACSEC",
        "CAL_FORMAT": "JD", "ANG_FORMAT": "DEG", "EXTRA_PREC": "YES", "CSV_FORMAT": "YES",
        "APPARENT": "AIRLESS", "QUANTITIES": "1,4,20", "REF_SYSTEM": "ICRF",
    })
    _, start, tail = result.partition("$$SOE")
    text, end, _ = tail.partition("$$EOE")
    return _parse_rows(csv.reader(text.strip().splitlines()), observer_result=True) if start and end else _Trajectory((), ())


class HorizonsLiveRangeRateCache:
    """Hold a short station trajectory for the selected spacecraft, refreshed only in a worker."""

    def __init__(self, client: HorizonsSpacecraftClient, site: ObserverSite, *, logger=None) -> None:
        self._client = client
        self._site = site
        self._logger = logger
        self._lock = Lock()
        self._target_id: str | None = None
        self._trajectory: _Trajectory | None = None
        self._pending = False
        self._closed = False
        self._retry_after: dict[str, float] = {}

    def queue_refresh(self, name: str, when: datetime, submit_task) -> None:
        target_id = self._client.target_id(name)
        if target_id is None or when.utcoffset() is None:
            return
        epoch = _datetime_to_jd(when)
        renew_epoch = _datetime_to_jd(when + _LIVE_RATE_MARGIN)
        with self._lock:
            trajectory = self._trajectory if self._target_id == target_id else None
            if self._closed or self._pending or monotonic() < self._retry_after.get(target_id, 0.0):
                return
            if trajectory is not None and trajectory.epochs[-1] > renew_epoch and trajectory.at(epoch) is not None:
                return
            self._pending = True
        try:
            submit_task(self._refresh, target_id, when.astimezone(UTC))
        except RuntimeError:
            with self._lock:
                self._pending = False
                self._retry_after[target_id] = monotonic() + _RETRY_S

    def _refresh(self, target_id: str, when: datetime) -> None:
        with self._lock:
            if self._closed:
                self._pending = False
                return
        trajectory = _Trajectory((), ())
        first = when.replace(second=0, microsecond=0) - _LIVE_RATE_MARGIN
        try:
            trajectory = _request_site_trajectory(self._client, self._site, target_id, first, first + _LIVE_RATE_WINDOW)
        except (OSError, RuntimeError, ValueError, csv.Error) as exc:
            if self._logger is not None:
                self._logger.warning("Horizons station Doppler unavailable for target %s: %s", target_id, exc)
        finally:
            epoch = _datetime_to_jd(when)
            with self._lock:
                self._pending = False
                if not self._closed and trajectory.at(epoch) is not None:
                    self._trajectory = trajectory
                    self._target_id = target_id
                    self._retry_after.pop(target_id, None)
                else:
                    self._retry_after[target_id] = monotonic() + _RETRY_S

    def sample_at(self, name: str, when: datetime) -> PrecisionSample | None:
        if when.utcoffset() is None:
            return None
        target_id = self._client.target_id(name)
        with self._lock:
            trajectory = self._trajectory if target_id is not None and target_id == self._target_id else None
        return trajectory.at(_datetime_to_jd(when)) if trajectory is not None else None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._trajectory = None
            self._target_id = None


class HorizonsPrecisionCache:
    """Queue one site/window request and provide non-blocking cache-only samples."""

    def __init__(
        self, client: HorizonsSpacecraftClient | None, window: PrecisionWindow, site: ObserverSite | None, *, logger=None
    ) -> None:
        self.window = window
        self.site = site
        self._client = client
        self._logger = logger
        self._start = _datetime_to_jd(window.start_utc)
        self._end = _datetime_to_jd(window.end_utc)
        self._lock = Lock()
        self._pending = False
        self._retry_after = 0.0
        self._status = PrecisionStatus.PENDING
        self._target_with_data: str | None = None
        self._trajectory: _Trajectory | None = None
        self._table: FlybyTable | None = None
        self._complete = False

    def _target_id(self, name: str) -> str | None:
        if self._client is None:
            return None
        configured = self.window.target.strip()
        configured_id = configured if re.fullmatch(r"-\d+", configured) else self._client.target_id(configured)
        if name.strip().casefold() == configured.casefold():
            return configured_id
        return configured_id if configured_id and self._client.target_id(name) == configured_id else None

    def _contains(self, when: datetime) -> bool:
        return when.utcoffset() is not None and self.window.start_utc <= when <= self.window.end_utc

    def window_for(self, name: str) -> PrecisionWindow | None:
        if name.strip().casefold() == self.window.target.casefold() or self._target_id(name) is not None:
            return self.window
        return None

    def _cache_path(self, target_id: str) -> Path:
        # The schema tag and full parameter identity prevent mixing observers or windows.
        key = "|".join(("v1", target_id, self.site.horizons_coordinates, self.window.start_utc.isoformat(),
                        self.window.end_utc.isoformat(), str(PRECISION_STEP_S)))
        identity = hashlib.sha256(key.encode("ascii")).hexdigest()[:24]
        return self._client.cache_dir / f"precision_{identity}.csv"

    def queue_refresh(self, name: str, when: datetime, submit_task) -> None:
        """Load or request the configured trajectory in the shared background request lane."""
        if self._client is None or self.site is None or when.utcoffset() is None:
            return
        if not self.window.start_utc - _PREFETCH_LEAD <= when <= self.window.end_utc:
            return
        target_id = self._target_id(name)
        if target_id is None:
            return
        with self._lock:
            if self._pending or (self._complete and target_id == self._target_with_data) or monotonic() < self._retry_after:
                return
            self._pending = True
            self._status = PrecisionStatus.PENDING
        try:
            submit_task(self._refresh, target_id)
        except RuntimeError:
            self._finish(PrecisionStatus.UNAVAILABLE, _RETRY_S)

    def _load(self, path: Path) -> _Trajectory:
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                records = csv.reader(handle)
                if tuple(next(records, ())) == _COLUMNS:
                    return self._clip(_parse_rows(records, observer_result=False))
        except (OSError, UnicodeError, csv.Error):
            pass
        return _Trajectory((), ())

    def _clip(self, trajectory: _Trajectory) -> _Trajectory:
        first = bisect_left(trajectory.epochs, self._start - _EPOCH_TOLERANCE_DAYS)
        last = bisect_left(trajectory.epochs, self._end + _EPOCH_TOLERANCE_DAYS)
        return _Trajectory(trajectory.epochs[first:last], trajectory.samples[first:last])

    def _request(self, target_id: str) -> _Trajectory:
        trajectory = _request_site_trajectory(
            self._client, self.site, target_id, self.window.start_utc, self.window.end_utc,
        )
        return self._clip(trajectory)

    def _accept(self, target_id: str, trajectory: _Trajectory, source: str) -> bool:
        complete = trajectory.covers(self._start, self._end)
        intervals = tuple(right - left for left, right in zip(trajectory.epochs, trajectory.epochs[1:]))
        longest = max(intervals, default=None)
        table = FlybyTable(
            source=source,
            times_utc=tuple(self._epoch_utc(epoch) for epoch in trajectory.epochs),
            samples=trajectory.samples,
            gap_count=sum(interval > _MAX_GAP_DAYS for interval in intervals),
            largest_interval_s=round(longest * 86400.0, 3) if longest is not None else None,
        )
        with self._lock:
            self._target_with_data = target_id
            self._trajectory = trajectory
            self._table = table
            self._complete = complete
        return complete

    def _finish(self, status: PrecisionStatus, cooldown_s: float = 0.0) -> None:
        with self._lock:
            self._pending = False
            self._status = status
            self._retry_after = monotonic() + cooldown_s

    def _refresh(self, target_id: str) -> None:
        status, retry = PrecisionStatus.COOLDOWN, _RETRY_S
        try:
            path = self._cache_path(target_id)
            local = self._load(path)
            if local.epochs and self._accept(target_id, local, "Local cache"):
                status, retry = PrecisionStatus.READY, 0.0
                return
            remote = self._request(target_id)
            if remote.epochs and len(remote.epochs) >= len(local.epochs):
                complete = self._accept(target_id, remote, "Horizons")
                status, retry = ((PrecisionStatus.READY, 0.0) if complete
                                 else (PrecisionStatus.UNAVAILABLE, _NO_COVERAGE_RETRY_S))
                rows = [
                    (epoch, sample.ra_hours, sample.dec_deg, sample.az_deg, sample.el_deg,
                     sample.distance_au, sample.range_rate_km_s)
                    for epoch, sample in zip(remote.epochs, remote.samples, strict=True)
                ]
                self._client._atomic_write_rows(path, list(_COLUMNS), rows)
            else:
                status, retry = PrecisionStatus.UNAVAILABLE, _NO_COVERAGE_RETRY_S
        except (OSError, RuntimeError, ValueError, csv.Error) as exc:
            if self._logger is not None:
                self._logger.warning("Horizons flyby precision unavailable for target %s: %s", target_id, exc)
        finally:
            self._finish(status, retry)

    def _series(self, name: str) -> _Trajectory | None:
        target_id = self._target_id(name)
        with self._lock:
            return self._trajectory if target_id is not None and target_id == self._target_with_data else None

    def sample_at(self, name: str, when: datetime) -> PrecisionSample | None:
        """Return a topocentric sample without I/O, or None outside valid coverage."""
        if self._contains(when) and (trajectory := self._series(name)) is not None:
            return trajectory.at(_datetime_to_jd(when))
        return None

    def samples_at(self, name: str, times: Iterable[datetime]) -> list[PrecisionSample | None]:
        """Read a coherent cache snapshot for a batch, retaining missing samples."""
        trajectory = self._series(name)
        return [trajectory.at(_datetime_to_jd(when)) if trajectory is not None and self._contains(when) else None
                for when in times]

    def coverage(self, name: str) -> tuple[datetime, datetime] | None:
        """Return the inclusive bounds of cached samples, which may contain gaps."""
        trajectory = self._series(name)
        if trajectory is None or not trajectory.epochs:
            return None
        return self._epoch_utc(trajectory.epochs[0]), self._epoch_utc(trajectory.epochs[-1])

    def _epoch_utc(self, epoch: float) -> datetime:
        if abs(epoch - self._start) <= _EPOCH_TOLERANCE_DAYS:
            return self.window.start_utc
        if abs(epoch - self._end) <= _EPOCH_TOLERANCE_DAYS:
            return self.window.end_utc
        # Julian-date roundoff can place a whole-second sample just before its UTC tick.
        unix_seconds = round((epoch - 2440587.5) * 86400.0, 3)
        return datetime.fromtimestamp(unix_seconds, tz=UTC)

    def diagnostics(self) -> FlybyDiagnostics:
        """Describe the active in-memory table independently of the current UTC time."""
        target_id = self._target_id(self.window.target)
        with self._lock:
            loading, status = self._pending, self._status
            table = self._table if target_id is not None and target_id == self._target_with_data else None
            complete = self._complete

        detail = None
        if self._client is None:
            state, detail = "unavailable", "Horizons is unavailable."
        elif self.site is None:
            state, detail = "unavailable", "An observer location is required."
        elif target_id is None:
            state, detail = "unavailable", "The configured spacecraft is missing from the Horizons catalog."
        elif loading:
            state = "loading"
        elif table is not None:
            state = "ready" if complete else "partial"
        elif status is PrecisionStatus.PENDING:
            state = "idle"
            hours = _PREFETCH_LEAD.total_seconds() / 3600.0
            detail = f"Select the configured spacecraft to load its table from {hours:g} hours before the UTC window."
        else:
            state = "unavailable"
            detail = ("The Horizons request failed." if status is PrecisionStatus.COOLDOWN
                      else "Horizons did not return usable data for the configured window.")
        return FlybyDiagnostics(self.window, self.site, target_id, state, detail, loading, PRECISION_STEP_S, table)

    def status(self, name: str, when: datetime) -> PrecisionStatus:
        if not self._contains(when):
            return PrecisionStatus.OUTSIDE_WINDOW
        target_id = self._target_id(name)
        if target_id is None:
            configured = name.strip().casefold() == self.window.target.strip().casefold()
            return PrecisionStatus.UNAVAILABLE if configured else PrecisionStatus.OUTSIDE_WINDOW
        if self.site is None:
            return PrecisionStatus.UNAVAILABLE
        with self._lock:
            trajectory = self._trajectory if target_id == self._target_with_data else None
            status = self._status
        if trajectory is not None and trajectory.at(_datetime_to_jd(when)) is not None:
            return PrecisionStatus.READY
        return PrecisionStatus.UNAVAILABLE if status == PrecisionStatus.READY else status
