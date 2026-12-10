"""Cache JPL Horizons primary-body visibility at the observing site."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from itertools import islice
import math
from pathlib import Path
import re
import threading
import time
from typing import Literal

from antrack.tracking.horizons import HorizonsSpacecraftClient, _utc_now
from antrack.tracking.occultation import HORIZONS_VISIBILITY_SOURCE, classify_horizons_visibility, primary_occulting_body


_STEP_S = 60
_FORECAST_LIMIT = timedelta(hours=48)
_MAX_ROWS = 48 * 60 + 3
_WINDOWS = ("live", "forecast")
_CACHE_VERSION = "Antrack-Horizons-Occultation-v1"
_CACHE_COLUMNS = ["UTC_Unix_s", "Visibility", "Separation_arcsec"]
_SITE_RE = re.compile(r"^Center geodetic\s*:\s*([^\s,]+),\s*([^\s,]+),\s*([^\s,]+)", re.MULTILINE)
_TARGET_RE = re.compile(r"^Target body name:\s*.+?\((-\d+)\)\s*\{source:\s*([^}]+)\}", re.MULTILINE)
_PRIMARY_RE = re.compile(r"^Target primary\s*:\s*([^\r\n]+)", re.MULTILINE)
_EARTH_RE = re.compile(r"^Center body name:\s*Earth\s*\(399\)", re.MULTILINE)

OccultationStatus = Literal["clear", "occulted", "transition", "unknown", "unsupported"]


@dataclass(frozen=True, slots=True)
class OccultationState:
    status: OccultationStatus
    body: str | None = None
    source: str | None = None
    coverage_start: datetime | None = None
    coverage_end: datetime | None = None
    step_s: int = _STEP_S
    visibility_code: str | None = None
    separation_arcsec: float | None = None
    transition_start: datetime | None = None
    transition_end: datetime | None = None
    orbit_source: str | None = None
    fetched_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class _Sample:
    epoch: int
    code: str | None
    separation: float | None
    status: Literal["clear", "occulted"] | None


@dataclass(frozen=True, slots=True)
class _Track:
    rows: tuple[_Sample, ...]
    orbit_source: str
    fetched_at: datetime
    coverage: tuple[tuple[int, int], ...]
    transitions: tuple[tuple[int, int, Literal["ingress", "egress"]], ...]


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _time(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _epoch(value: datetime) -> float:
    # A round trip through float TT can move an exact sample by tens of microseconds.
    return round(_utc(value).timestamp(), 3)


def _minute(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0)


def _sample(epoch: int, code: str, separation: str, body: str) -> _Sample:
    try:
        angle = float(separation)
    except ValueError:
        angle = math.nan
    visibility = classify_horizons_visibility(code, body, separation_arcsec=angle)
    status = visibility.state if visibility.state != "indeterminate" else None
    return _Sample(epoch, visibility.primary_code if status else None,
                   angle if visibility.separation_deg is not None else None, status)


def _track(rows: tuple[_Sample, ...], orbit_source: str, fetched_at: datetime) -> _Track:
    if not 2 <= len(rows) <= _MAX_ROWS or not any(row.code for row in rows):
        raise ValueError("No usable primary-body visibility in Horizons response")
    if rows[-1].epoch - rows[0].epoch > _MAX_ROWS * _STEP_S:
        raise ValueError("Horizons occultation cache exceeds the supported window")
    coverage = []
    transitions = []
    for index, right in enumerate(rows):
        left = rows[index - 1] if index else None
        if left is not None and right.epoch - left.epoch < _STEP_S:
            raise ValueError("Invalid Horizons occultation sample order")
        if right.status is None:
            continue
        if left is None or left.status is None or right.epoch - left.epoch != _STEP_S:
            coverage.append((right.epoch, right.epoch))
            continue
        coverage[-1] = coverage[-1][0], right.epoch
        if left.status != right.status:
            transitions.append((left.epoch, right.epoch, "ingress" if right.status == "occulted" else "egress"))
    return _Track(rows, orbit_source, fetched_at, tuple(coverage), tuple(transitions))


class OccultationTrajectoryCache:
    """Selected-orbiter Horizons samples, independent of the live pointing trajectory."""

    def __init__(
        self, client: HorizonsSpacecraftClient, *, latitude_deg: float, longitude_deg: float, elevation_m: float,
    ) -> None:
        if not all(map(math.isfinite, (longitude_deg, latitude_deg, elevation_m))) or abs(latitude_deg) > 90:
            raise ValueError("Invalid observer coordinates for Horizons occultation")
        self._client = client
        self._site = ((longitude_deg + 180) % 360 - 180, latitude_deg, elevation_m / 1000)
        self._site_parameter = f"{self._site[0]:.8f},{self._site[1]:.8f},{self._site[2]:.6f}"
        self._site_key = sha256(self._site_parameter.encode("ascii")).hexdigest()[:16]
        self._lock = threading.RLock()
        self._tracks: dict[tuple[str, str], _Track] = {}
        self._pending: set[tuple[str, str]] = set()
        self._retry: dict[tuple[str, str], float] = {}
        self._closed = False

    def _target(self, name: str) -> str | None:
        target = self._client.target_id(name)
        return target if primary_occulting_body(target) is not None else None

    def supports(self, name: str) -> bool:
        return self._target(name) is not None

    def close(self) -> None:
        """Prevent new work and ignore results arriving during shutdown."""
        with self._lock:
            self._closed = True

    def _fresh(self, track: _Track, now: datetime) -> bool:
        return timedelta(0) <= now - track.fetched_at < timedelta(hours=self._client.track_refresh_hours)

    def _snapshot(self, target: str) -> tuple[_Track, ...]:
        now = _utc_now()
        with self._lock:
            tracks = tuple(self._tracks[(target, window)] for window in _WINDOWS if (target, window) in self._tracks)
        return tuple(sorted((track for track in tracks if self._fresh(track, now)),
                            key=lambda track: track.fetched_at, reverse=True))

    @staticmethod
    def _covers(track: _Track, start: datetime, end: datetime) -> bool:
        first, last = _epoch(start), _epoch(end)
        return any(lower <= first <= last <= upper for lower, upper in track.coverage)

    def _reserve(self, key: tuple[str, str]) -> bool:
        with self._lock:
            if self._closed or key in self._pending or len(self._pending) >= 2:
                return False
            if time.monotonic() < self._retry.get(key, 0):
                return False
            self._pending.add(key)
            return True

    def queue_refresh(self, name: str, when: datetime, submit_task: Callable[..., object]) -> bool:
        """Queue a bounded live window. This method does not read disk or contact Horizons."""
        if (target := self._target(name)) is None:
            return False
        when = _utc(when)
        lookahead = when + timedelta(hours=1)
        if any(self._covers(track, when, lookahead) for track in self._snapshot(target)):
            return False
        key = (target, "live")
        if not self._reserve(key):
            return False
        try:
            submit_task(self._ensure_reserved, key, when, lookahead, when - timedelta(hours=1), when + timedelta(days=1))
        except RuntimeError:
            with self._lock:
                self._pending.discard(key)
            return False
        return True

    def ensure_forecast(self, name: str, start: datetime, end: datetime) -> bool:
        """Load/fetch on the preview worker. Forecasts longer than 48 h can have partial coverage."""
        if (target := self._target(name)) is None:
            return False
        start, end = _utc(start), _utc(end)
        if end <= start:
            return False
        limited_end = min(end, start + _FORECAST_LIMIT)
        if any(self._covers(track, start, limited_end) for track in self._snapshot(target)):
            return end == limited_end
        key = (target, "forecast")
        return self._reserve(key) and self._ensure_reserved(key, start, limited_end, start, limited_end) and end == limited_end

    def _ensure_reserved(
        self, key: tuple[str, str], needed_start: datetime, needed_end: datetime, start: datetime, end: datetime,
    ) -> bool:
        target, window = key
        try:
            with self._lock:
                if self._closed:
                    return False
            path = self._client.cache_dir / f"occultation_{target}_{self._site_key}_{window}.csv"
            track = self._read_cache(path, target)
            if track is not None and self._fresh(track, _utc_now()):
                if not self._install(key, track):
                    return False
                if self._covers(track, needed_start, needed_end):
                    return True
            request_start = _minute(_time(_epoch(start)))
            canonical_end = _time(_epoch(end))
            request_end = _minute(canonical_end)
            if canonical_end != request_end:
                request_end += timedelta(minutes=1)
            track = self._download(target, request_start, request_end)
            if not self._install(key, track):
                return False
            try:
                self._client._atomic_write_rows(
                    path,
                    [_CACHE_VERSION, target, self._site_parameter, track.fetched_at.isoformat(), track.orbit_source],
                    [_CACHE_COLUMNS, *((row.epoch, row.code, row.separation) for row in track.rows)],
                )
            except OSError as exc:
                self._warn(target, exc)
            if self._covers(track, needed_start, needed_end):
                return True
            with self._lock:
                self._retry[key] = time.monotonic() + 900
            return False
        except (ValueError, OSError, RuntimeError, csv.Error) as exc:
            with self._lock:
                self._retry[key] = time.monotonic() + 900
            self._warn(target, exc)
            return False
        finally:
            with self._lock:
                self._pending.discard(key)

    def _install(self, key: tuple[str, str], track: _Track) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._tracks[key] = track
            return True

    def _warn(self, target: str, exc: Exception) -> None:
        if self._client.logger is not None:
            self._client.logger.warning("[Horizons] Occultation data for %s: %s", target, exc)

    def _read_cache(self, path: Path, target: str) -> _Track | None:
        try:
            with path.open(newline="", encoding="utf-8") as handle:
                reader = csv.reader(handle)
                header = next(reader, [])
                expected = [_CACHE_VERSION, target, self._site_parameter]
                if len(header) != 5 or header[:3] != expected or next(reader, []) != _CACHE_COLUMNS:
                    return None
                fetched_at = datetime.fromisoformat(header[3])
                if fetched_at.tzinfo is None:
                    return None
                body = primary_occulting_body(target).name
                rows = tuple(_sample(int(epoch), code, sep, body) for epoch, code, sep in islice(reader, _MAX_ROWS + 1))
                if rows:
                    _time(rows[0].epoch)
                    _time(rows[-1].epoch)
            return _track(rows, header[4], fetched_at)
        except (OSError, OverflowError, ValueError, csv.Error):
            return None

    def _download(self, target: str, start: datetime, end: datetime) -> _Track:
        result = self._client._request({
            "format": "json", "COMMAND": target, "MAKE_EPHEM": "YES", "EPHEM_TYPE": "OBSERVER",
            "CENTER": "coord@399", "COORD_TYPE": "GEODETIC", "SITE_COORD": self._site_parameter,
            "START_TIME": start.strftime("%Y-%m-%d %H:%M"), "STOP_TIME": end.strftime("%Y-%m-%d %H:%M"),
            "TIME_TYPE": "UT", "CAL_FORMAT": "JD", "STEP_SIZE": "1 m", "OBJ_DATA": "NO",
            "APPARENT": "AIRLESS", "CSV_FORMAT": "YES", "QUANTITIES": "12",
        })
        header, mark, data = result.partition("$$SOE")
        rows_text, end_mark, _ = data.partition("$$EOE")
        target_match = _TARGET_RE.search(header)
        primary = _PRIMARY_RE.search(header)
        site = _SITE_RE.search(header)
        if not (mark and end_mark and target_match and primary and site and _EARTH_RE.search(header)):
            raise ValueError("Missing topocentric Horizons primary-body visibility metadata")
        body = primary_occulting_body(target).name
        if target_match[1] != target or primary[1].strip().casefold() != body.casefold():
            raise ValueError("Unexpected primary body in Horizons occultation response")
        lon, lat, alt = map(float, site.groups())
        expected_lon, expected_lat, expected_alt = self._site
        site_error = (abs((lon - expected_lon + 180) % 360 - 180), abs(lat - expected_lat), abs(alt - expected_alt))
        if not all(error < 1e-5 for error in site_error):
            raise ValueError("Unexpected observing site in Horizons occultation response")
        header_row = next((row for row in csv.reader(header.splitlines()) if row and row[0].strip().endswith("JDUT")), [])
        columns = [column.strip() for column in header_row]
        separation_column, visibility_column = columns.index("ang-sep"), columns.index("vis.")
        rows = []
        first, last = start.timestamp(), end.timestamp()
        for fields in csv.reader(rows_text.splitlines()):
            if not fields:
                continue
            try:
                epoch = round((float(fields[0]) - 2440587.5) * 86400)
                row = _sample(epoch, fields[visibility_column], fields[separation_column], body)
            except (IndexError, ValueError, OverflowError):
                continue
            if first <= epoch <= last:
                rows.append(row)
        return _track(tuple(rows), target_match[2].strip(), _utc_now())

    def state_at(self, name: str, when: datetime) -> OccultationState:
        return self.states_at(name, (when,))[0]

    def states_at(self, name: str, times: Iterable[datetime]) -> tuple[OccultationState, ...]:
        if (target := self._target(name)) is None:
            return tuple(OccultationState("unsupported") for _ in times)
        body = primary_occulting_body(target).name
        tracks = self._snapshot(target)
        return tuple(self._state_from_tracks(body, tracks, _epoch(when)) for when in times)

    @staticmethod
    def _state_from_tracks(body: str, tracks: tuple[_Track, ...], epoch: float) -> OccultationState:
        track = next((value for value in tracks if value.rows[0].epoch <= epoch <= value.rows[-1].epoch), None)
        if track is None:
            return OccultationState("unknown", body)
        rows = track.rows
        meta = dict(body=body, source=HORIZONS_VISIBILITY_SOURCE,
                    coverage_start=_time(rows[0].epoch), coverage_end=_time(rows[-1].epoch),
                    orbit_source=track.orbit_source, fetched_at=track.fetched_at)
        index = bisect_left(rows, epoch, key=lambda row: row.epoch)
        right = rows[index]
        if right.epoch == epoch:
            return OccultationState(right.status or "unknown", **meta,
                                    visibility_code=right.code, separation_arcsec=right.separation)
        left = rows[index - 1]
        left_status, right_status = left.status, right.status
        if right.epoch - left.epoch != _STEP_S or not left_status or not right_status:
            return OccultationState("unknown", **meta)
        if left_status != right_status:
            return OccultationState("transition", **meta,
                                    transition_start=_time(left.epoch), transition_end=_time(right.epoch))
        return OccultationState(left_status, **meta, visibility_code=left.code if left.code == right.code else None)

    def next_transition(self, name: str, when: datetime) -> tuple[datetime, datetime, str] | None:
        if (target := self._target(name)) is None:
            return None
        epoch = _epoch(when)
        when = _time(epoch)
        for track in self._snapshot(target):
            if not track.rows[0].epoch <= epoch < track.rows[-1].epoch:
                continue
            index = bisect_right(track.transitions, epoch, key=lambda event: event[1])
            if index < len(track.transitions):
                start, end, kind = track.transitions[index]
                return max(when, _time(start)), _time(end), kind
            break
        return None
