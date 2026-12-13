"""Sample documented Horizons spacecraft trajectories in heliocentric ecliptic J2000."""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from skyfield.constants import DAY_S

from antrack.tracking.horizons import HorizonsEphemerisUnavailable


_MISSION_START = datetime(1957, 10, 4, tzinfo=UTC)
_LAUNCH_TIMES = {
    # NASA Science Radioisotope Power Systems mission records.
    "-31": datetime(1977, 9, 5, 12, 56, 1, tzinfo=UTC),
    "-32": datetime(1977, 8, 20, 14, 29, 44, tzinfo=UTC),
    # NASA Spacewarn Bulletin 622.
    "-74": datetime(2005, 8, 12, 11, 43, tzinfo=UTC),
}
_MONTH = {name: index for index, name in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1,
)}
_LIMIT = re.compile(
    r"^No ephemeris for target .*? (prior to|after) A\.D\. "
    r"(\d{4})-([A-Z]{3})-(\d{2}) (\d{2}):(\d{2}):(\d+(?:\.\d+)?) TDB\b",
    re.MULTILINE | re.IGNORECASE,
)
_SUN_CENTER = re.compile(r"^Center body name:\s*Sun\s*\(10\)", re.MULTILINE)
_INTERVALS = 400
_REFRESH_DAYS = 1.0
_SECOND = 1 / DAY_S
_JD_TOLERANCE = 1e-8
_CACHE_HEADER = ["requested_jd_tdb", "step_days", "jd_tdb", "x_au", "y_au", "z_au"]
_GAP = (math.nan, math.nan, math.nan)
_Vector = tuple[float, float, float]
_Sample = tuple[float, _Vector]


@dataclass(frozen=True, slots=True)
class MissionHistory:
    """Available samples, with non-finite separators for uncovered intervals."""

    points_au: tuple[_Vector, ...]
    start_utc: datetime
    end_utc: datetime
    launch_utc: datetime | None


@dataclass(frozen=True, slots=True)
class _CachedHistory:
    requested_jd: float
    step_days: float
    samples: tuple[_Sample, ...]


def _sample(row) -> _Sample | None:
    try:
        jd, x, y, z = map(float, row)
    except (TypeError, ValueError):
        return None
    if all(map(math.isfinite, (jd, x, y, z))):
        return jd, (x, y, z)
    return None


def _parse_vectors(text: str) -> tuple[_Sample, ...]:
    header, start, tail = text.partition("$$SOE")
    rows, end, _ = tail.partition("$$EOE")
    if not start or not end:
        raise HorizonsEphemerisUnavailable("JPL Horizons returned no mission trajectory for this interval.")
    if not _SUN_CENTER.search(header):
        raise ValueError("The Sun center of the mission trajectory could not be verified.")
    samples = {}
    for row in csv.reader(rows.splitlines()):
        if len(row) >= 5 and (sample := _sample((row[0], *row[2:5]))) is not None:
            jd, coords = sample
            samples[jd] = coords
    if len(samples) < 2:
        raise HorizonsEphemerisUnavailable("JPL Horizons returned too few mission trajectory samples.")
    return tuple(sorted(samples.items()))


def _separate_gaps(samples: tuple[_Sample, ...], step_days: float) -> tuple[_Vector, ...]:
    points = [samples[0][1]]
    for (previous, _), (jd, coords) in zip(samples, samples[1:]):
        if jd - previous > 1.5 * step_days + _JD_TOLERANCE:
            points.append(_GAP)
        points.append(coords)
    return tuple(points)


class SpacecraftHistory:
    """Resolve the archive bounds on demand and cache a bounded mission overview."""

    def __init__(self, horizons, timescale):
        self._horizons = horizons
        self._timescale = timescale
        self._cache: dict[str, _CachedHistory | None] = {}

    def trajectory(self, target_id: str, when: datetime) -> MissionHistory:
        if self._horizons is None:
            raise HorizonsEphemerisUnavailable("The JPL Horizons spacecraft catalogue is unavailable.")
        if not re.fullmatch(r"[+-]?\d+", target_id):
            raise ValueError("A numeric Horizons target ID is required for mission history.")
        when = when.astimezone(UTC) if when.utcoffset() is not None else when.replace(tzinfo=UTC)
        launch = _LAUNCH_TIMES.get(target_id)
        start = self._timescale.from_datetime(launch or _MISSION_START).tdb
        requested = self._timescale.from_datetime(when).tdb
        if requested - start < _SECOND:
            raise HorizonsEphemerisUnavailable("No mission trajectory is available at the selected time.")

        cached = self._stored(target_id)
        if cached is None or requested - cached.requested_jd >= _REFRESH_DAYS:
            try:
                cached = self._fetch(target_id, start, requested)
            except (OSError, ValueError):
                if cached is None:
                    raise
            else:
                self._store(target_id, cached)
        samples = tuple(sample for sample in cached.samples if sample[0] <= requested + _JD_TOLERANCE)
        if len(samples) < 2:
            raise HorizonsEphemerisUnavailable("JPL Horizons has no sampled mission trajectory before this time.")
        start_utc = self._timescale.tdb_jd(samples[0][0]).utc_datetime()
        end_utc = self._timescale.tdb_jd(samples[-1][0]).utc_datetime()
        return MissionHistory(_separate_gaps(samples, cached.step_days), start_utc, end_utc, launch)

    def _fetch(self, target_id: str, start: float, requested: float) -> _CachedHistory:
        end = requested
        # Horizons reports the nearest supported epoch in its range errors.
        for _ in range(3):
            duration = end - start
            if duration < _SECOND:
                raise HorizonsEphemerisUnavailable("JPL Horizons has no mission trajectory at the selected time.")
            intervals = min(_INTERVALS, max(1, math.floor(duration * DAY_S)))
            response = self._request(target_id, start, end, intervals)
            limit = _LIMIT.search(response)
            if limit is None:
                return _CachedHistory(requested, duration / intervals, _parse_vectors(response))
            direction, year, month, day, hour, minute, second = limit.groups()
            edge = self._timescale.tdb(int(year), _MONTH[month.upper()], int(day), int(hour),
                                      int(minute), float(second)).tdb
            if direction.casefold() == "prior to" and edge > start:
                start = edge + _SECOND
            elif direction.casefold() == "after" and edge < end:
                end = edge - _SECOND
            else:
                break
        raise HorizonsEphemerisUnavailable("The archived mission trajectory interval could not be resolved.")

    def _request(self, target_id, start, end, intervals):
        return self._horizons._request({
            "COMMAND": target_id,
            "OBJ_DATA": "NO",
            "MAKE_EPHEM": "YES",
            "EPHEM_TYPE": "VECTORS",
            "CENTER": "500@10",
            "REF_SYSTEM": "ICRF",
            "REF_PLANE": "ECLIPTIC",
            "OUT_UNITS": "AU-D",
            "TIME_TYPE": "TDB",
            "CSV_FORMAT": "YES",
            "VEC_TABLE": "1",
            "VEC_CORR": "NONE",
            "START_TIME": f"JD{start:.9f}",
            "STOP_TIME": f"JD{end:.9f}",
            "STEP_SIZE": str(intervals),
        })

    def _path(self, target_id: str) -> Path:
        return self._horizons.cache_dir / "spacecraft_history_vectors" / f"{target_id}.csv"

    def _stored(self, target_id: str) -> _CachedHistory | None:
        if target_id not in self._cache:
            self._cache[target_id] = self._read(self._path(target_id))
        return self._cache[target_id]

    @staticmethod
    def _read(path: Path) -> _CachedHistory | None:
        try:
            with path.open(newline="", encoding="utf-8") as handle:
                rows = csv.reader(handle)
                if next(rows, None) != _CACHE_HEADER:
                    return None
                first = next(rows, ())
                requested, step = map(float, first[:2])
                samples = {}
                if (sample := _sample(first[2:])) is not None:
                    samples[sample[0]] = sample[1]
                for row in rows:
                    if (sample := _sample(row[2:])) is not None:
                        samples[sample[0]] = sample[1]
                if len(samples) >= 2 and math.isfinite(requested) and math.isfinite(step) and step > 0:
                    return _CachedHistory(requested, step, tuple(sorted(samples.items())))
        except (OSError, UnicodeError, csv.Error, ValueError):
            return None
        return None

    def _store(self, target_id: str, history: _CachedHistory) -> None:
        self._cache[target_id] = history
        try:
            self._horizons._atomic_write_rows(
                self._path(target_id), _CACHE_HEADER,
                [(history.requested_jd, history.step_days, jd, *coords) for jd, coords in history.samples],
            )
        except OSError as exc:
            if self._horizons.logger is not None:
                self._horizons.logger.warning("Mission trajectory cache write failed: %s", exc)
