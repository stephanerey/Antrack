"""Geometric heliocentric positions for the Solar System map."""

from __future__ import annotations

import csv
import math
import re
import time
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import numpy as np
from skyfield.api import load
from skyfield.constants import AU_KM, DAY_S
from skyfield.framelib import ecliptic_J2000_frame

from antrack.tracking.doppler import doppler_payload, projected_range_rate
from antrack.tracking.heliocentric_curve import osculating_ellipse
from antrack.tracking.horizons import HorizonsEphemerisUnavailable
from antrack.tracking.planetary_orbit import PlanetaryOrbitEphemeris
from antrack.tracking.spacecraft_history import SpacecraftHistory


_Vector3 = tuple[float, float, float]
_CACHE_HEADER = ["jd_tdb", "x_au", "y_au", "z_au", "vx_au_day", "vy_au_day", "vz_au_day"]
_PLANETS = (
    ("Mercury", "mercury", 88.0),
    ("Venus", "venus", 224.7),
    ("Earth", "earth", 365.256),
    ("Mars", "mars barycenter", 687.0),
    ("Jupiter", "jupiter barycenter", 4333.0),
    ("Saturn", "saturn barycenter", 10_759.0),
    ("Uranus", "uranus barycenter", 30_689.0),
    ("Neptune", "neptune barycenter", 60_182.0),
)
_HISTORY_DAYS = 30
_HISTORY_STEP_DAYS = 3
_COVERAGE_HOURS = 2
_CADENCE_MINUTES = 5
_JD_TOLERANCE = 1e-8
_MAX_INTERPOLATION_DAYS = _CADENCE_MINUTES * 60 / DAY_S + 2 * _JD_TOLERANCE


@dataclass(frozen=True, slots=True)
class SolarTrack:
    """Position and path in heliocentric ecliptic J2000 AU."""

    name: str
    epoch_utc: datetime
    position_au: _Vector3
    trajectory_au: tuple[_Vector3, ...]
    earth_distance_au: float | None = None
    doppler_factor: float | None = None
    velocity_au_day: _Vector3 | None = None


@dataclass(frozen=True, slots=True)
class SolarTrajectory:
    """Extended curve for the selected spacecraft in the heliocentric view."""

    track: SolarTrack | None
    points_au: tuple[_Vector3, ...]
    kind: Literal["osculating", "history", "recent"]
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    launch_utc: datetime | None = None


@dataclass(frozen=True, slots=True)
class _State:
    jd_tdb: float
    position_au: _Vector3
    velocity_au_day: _Vector3


def _state_from_row(row) -> _State | None:
    try:
        jd, x, y, z, vx, vy, vz = map(float, row)
    except (TypeError, ValueError):
        return None
    if all(map(math.isfinite, (jd, x, y, z, vx, vy, vz))):
        return _State(jd, (x, y, z), (vx, vy, vz))
    return None


def _parse_horizons_vectors(result: str) -> tuple[_State, ...]:
    _, start, rest = result.partition("$$SOE")
    rows, end, _ = rest.partition("$$EOE")
    if not start or not end:
        raise HorizonsEphemerisUnavailable("JPL Horizons has no vectors for the requested interval.")
    states = {}
    for row in csv.reader(rows.splitlines()):
        if len(row) < 8:
            continue
        parsed = _state_from_row([row[0], *row[2:8]])
        if parsed is not None:
            states[parsed.jd_tdb] = parsed
    if not states:
        raise ValueError("JPL Horizons returned no usable position and velocity vectors.")
    return tuple(states[jd] for jd in sorted(states))


def _state_at(states: tuple[_State, ...], jd: float) -> _State | None:
    index = bisect_left(states, jd, key=lambda state: state.jd_tdb)
    if index < len(states) and abs(states[index].jd_tdb - jd) <= _JD_TOLERANCE:
        return states[index]
    if index > 0 and abs(states[index - 1].jd_tdb - jd) <= _JD_TOLERANCE:
        return states[index - 1]
    if index == 0 or index == len(states):
        return None
    left, right = states[index - 1], states[index]
    span = right.jd_tdb - left.jd_tdb
    if span > _MAX_INTERPOLATION_DAYS:
        return None

    # Cubic Hermite interpolation uses the supplied velocities at both endpoints.
    fraction = (jd - left.jd_tdb) / span
    start = np.asarray(left.position_au)
    displacement = np.asarray(right.position_au) - start
    first = span * np.asarray(left.velocity_au_day)
    last = span * np.asarray(right.velocity_au_day)
    quadratic = 3 * displacement - 2 * first - last
    cubic = first + last - 2 * displacement
    position = start + fraction * (first + fraction * (quadratic + fraction * cubic))
    velocity = (first + fraction * (2 * quadratic + 3 * fraction * cubic)) / span
    return _State(jd, tuple(position.tolist()), tuple(velocity.tolist()))


class SolarSystemEphemeris:
    """Use local planetary data and separately cached JPL spacecraft vectors.

    Run methods on a single map worker. They do not interact with the tracker.
    """

    def __init__(self, planets, timescale, spacecraft_repo, *, custom_targets=None) -> None:
        self.custom_targets = custom_targets
        self._planets = planets
        self._timescale = timescale if timescale is not None else load.timescale(builtin=True)
        self._horizons = spacecraft_repo.horizons if spacecraft_repo is not None else None
        self.planetary_orbits = PlanetaryOrbitEphemeris(
            self._horizons, self._timescale, custom_targets=custom_targets,
        )
        self._history = SpacecraftHistory(self._horizons, self._timescale)
        self._states: dict[str, tuple[_State, ...]] = {}
        self._retry: dict[str, tuple[float, str]] = {}

    def planet_tracks(self, when: datetime) -> tuple[SolarTrack, ...]:
        """Sample one revolution per planet using the already loaded kernel."""
        when = when.astimezone(UTC) if when.utcoffset() is not None else when.replace(tzinfo=UTC)
        epoch = self._timescale.from_datetime(when)
        earth, _ = self._heliocentric_state("earth", epoch)
        tracks = [SolarTrack("Sun", when, (0.0, 0.0, 0.0), (), math.hypot(*earth))]
        for name, key, period_days in _PLANETS:
            position, _ = self._heliocentric_state(key, epoch)
            times = self._timescale.tdb_jd(epoch.tdb + np.linspace(-period_days / 2, period_days / 2, 181))
            path, _ = self._heliocentric_state(key, times)
            distance = math.hypot(*(position - earth))
            tracks.append(SolarTrack(name, when, tuple(position.tolist()),
                                     tuple(map(tuple, path.T.tolist())), distance))
        return tuple(tracks)

    def spacecraft_track(self, name: str, when: datetime) -> SolarTrack:
        """Fetch a position and recent trajectory with an estimated Earth-center Doppler."""
        when = when.astimezone(UTC) if when.utcoffset() is not None else when.replace(tzinfo=UTC)
        epoch = self._timescale.from_datetime(when)
        target_id = self._target_id(name, when)

        states = self._states.get(target_id)
        if states is None:
            states = self._read_cache(target_id)
            self._states[target_id] = states
        current = _state_at(states, epoch.tdb)
        if current is None:
            states, current = self._refresh(target_id, when, epoch.tdb)

        trail = tuple(sample.position_au for sample in states
                      if epoch.tdb - _HISTORY_DAYS <= sample.jd_tdb < current.jd_tdb - _JD_TOLERANCE)
        trajectory = (*trail, current.position_au)
        if self._planets is None:
            return SolarTrack(name, when, current.position_au, trajectory, velocity_au_day=current.velocity_au_day)
        earth_position, earth_velocity = self._heliocentric_state("earth", epoch)
        relative_position = np.asarray(current.position_au) - earth_position
        relative_velocity = np.asarray(current.velocity_au_day) - earth_velocity
        rate = projected_range_rate(relative_position * AU_KM, relative_velocity * (AU_KM / DAY_S))
        # Geometric, simultaneous states at the Earth center are sufficient for a map
        # estimate. The separate pointing pipeline supplies its station-relative Doppler.
        factor = doppler_payload(when, rate)["factor"]
        return SolarTrack(name, when, current.position_au, trajectory,
                          math.hypot(*relative_position), factor, current.velocity_au_day)

    def spacecraft_trajectory(self, name: str, when: datetime) -> SolarTrajectory:
        """Use an ellipse for a Sun-bound state or return the available flight path."""
        target_id = self._target_id(name, when)
        try:
            current = self.spacecraft_track(name, when)
        except (OSError, ValueError):
            current = None
        if current is not None and current.velocity_au_day is not None and self.planetary_orbits.primary_for(name) is None:
            ellipse = osculating_ellipse(current.position_au, current.velocity_au_day)
            if ellipse:
                return SolarTrajectory(current, ellipse, "osculating")
        try:
            history = self._history.trajectory(target_id, when)
        except (OSError, ValueError):
            if current is None:
                raise
            return SolarTrajectory(current, current.trajectory_au, "recent")
        return SolarTrajectory(current, history.points_au, "history",
                               history.start_utc, history.end_utc, history.launch_utc)

    def _target_id(self, name: str, when: datetime) -> str:
        if self._horizons is None:
            raise ValueError("The spacecraft catalogue is unavailable.")
        if self.custom_targets is not None:
            name = self.custom_targets.map_query(name, when)
        target_id = self._horizons.target_id(name)
        if not target_id or not re.fullmatch(r"[+-]?\d+|\d+;", target_id):
            raise ValueError("No numeric Horizons target ID is available.")
        return target_id

    def _heliocentric_state(self, key: str, times):
        if self._planets is None:
            raise ValueError("The local planetary ephemeris is unavailable.")
        centered = (self._planets[key] - self._planets["sun"]).at(times)
        position, velocity = centered.frame_xyz_and_velocity(ecliptic_J2000_frame)
        return position.au, velocity.au_per_d

    def _cache_path(self, target_id: str) -> Path:
        return self._horizons.cache_dir / "solar_system_vectors" / f"{target_id}.csv"

    def _read_cache(self, target_id: str) -> tuple[_State, ...]:
        try:
            with self._cache_path(target_id).open(newline="", encoding="utf-8") as handle:
                rows = csv.reader(handle)
                if next(rows, None) != _CACHE_HEADER:
                    return ()
                states = {}
                for row in rows:
                    state = _state_from_row(row)
                    if state is not None:
                        states[state.jd_tdb] = state
        except (OSError, UnicodeError, csv.Error):
            return ()
        return tuple(states[jd] for jd in sorted(states))

    def _refresh(self, target_id: str, when: datetime, jd: float) -> tuple[tuple[_State, ...], _State]:
        ready_at, message = self._retry.get(target_id, (0.0, ""))
        if time.monotonic() < ready_at:
            raise ValueError(message)

        # Sparse history keeps the JPL GET short while recent states use a five-minute cadence.
        start = when.replace(hour=when.hour // _COVERAGE_HOURS * _COVERAGE_HOURS,
                             minute=0, second=0, microsecond=0)
        times = [start - timedelta(days=days) for days in range(_HISTORY_DAYS, 0, -_HISTORY_STEP_DAYS)]
        times.extend(start + timedelta(minutes=minutes)
                     for minutes in range(0, _COVERAGE_HOURS * 60 + 1, _CADENCE_MINUTES))
        epochs = self._timescale.from_datetimes(times).tdb
        params = {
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
            "VEC_TABLE": "2",
            "VEC_CORR": "NONE",
            "TLIST_TYPE": "JD",
            "TLIST": " ".join(f"'{epoch:.9f}'" for epoch in epochs),
        }
        try:
            states = _parse_horizons_vectors(self._horizons._request(params))
            current = _state_at(states, jd)
            if current is None:
                raise HorizonsEphemerisUnavailable("JPL Horizons has no nearby vectors at the selected time.")
        except (OSError, ValueError) as exc:
            delay = 300 if isinstance(exc, HorizonsEphemerisUnavailable) else 60
            self._retry[target_id] = (time.monotonic() + delay, str(exc))
            raise
        self._states[target_id] = states
        self._retry.pop(target_id, None)
        try:
            self._horizons._atomic_write_rows(
                self._cache_path(target_id), _CACHE_HEADER,
                [(sample.jd_tdb, *sample.position_au, *sample.velocity_au_day) for sample in states],
            )
        except OSError as exc:
            if self._horizons.logger is not None:
                self._horizons.logger.warning("Solar System cache write failed: %s", exc)
        return states, current
