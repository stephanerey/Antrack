"""Body-centered trajectories from the JPL Horizons vector service."""

from __future__ import annotations

import csv
import math
import re
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from skyfield.api import load
from skyfield.constants import DAY_S

from antrack.tracking.horizons import HorizonsEphemerisUnavailable
from antrack.tracking.occultation import OccultingBody, primary_occulting_body


# Reference ellipsoids and body-only mass parameters from NAIF's pck00011
# and gm_de440 kernels.
PLANETARY_CENTERS = {
    "199": OccultingBody("199", "Mercury", (2440.53, 2440.53, 2438.26)),
    "299": OccultingBody("299", "Venus", (6051.8, 6051.8, 6051.8)),
    "399": OccultingBody("399", "Earth", (6378.1366, 6378.1366, 6356.7519)),
    "301": OccultingBody("301", "Moon", (1737.4, 1737.4, 1737.4)),
    "499": OccultingBody("499", "Mars", (3396.19, 3396.19, 3376.20)),
    "599": OccultingBody("599", "Jupiter", (71492.0, 71492.0, 66854.0)),
    "699": OccultingBody("699", "Saturn", (60268.0, 60268.0, 54364.0)),
    "799": OccultingBody("799", "Uranus", (25559.0, 25559.0, 24973.0)),
    "899": OccultingBody("899", "Neptune", (24764.0, 24764.0, 24341.0)),
}
_BODY_GM = {
    "199": 22031.8685514,
    "299": 324858.592,
    "399": 398600.435507,
    "301": 4902.800118,
    "499": 42828.37362,
    "599": 126686531.9,
    "699": 37931206.2344,
    "799": 5793951.25653,
    "899": 6835103.14546,
}
_HEADER = ["jd_tdb", "x_km", "y_km", "z_km", "vx_km_s", "vy_km_s", "vz_km_s"]
_CENTER_ID = re.compile(r"^Center body name:\s*.*?\((\d+)\)", re.MULTILINE)
_JD_TOLERANCE = 1e-8
_LOCAL_HALF_SPAN_MINUTES = 180
_ARC_LOOKAHEAD_MINUTES = 20
_MAX_ARC_DAYS = 120


@dataclass(frozen=True, slots=True)
class PlanetaryOrbit:
    """Actual Horizons vectors projected in the spacecraft's orbital plane."""

    name: str
    body_name: str
    radius_km: float
    pos_xy_km: tuple[float, float]
    trail_xy_km: tuple[tuple[float, float], ...]
    altitude_km: float
    epoch_utc: datetime
    start_utc: datetime
    end_utc: datetime
    period_s: float | None


@dataclass(frozen=True, slots=True)
class _State:
    jd_tdb: float
    position_km: tuple[float, float, float]
    velocity_km_s: tuple[float, float, float]


def _read_state(row) -> _State | None:
    try:
        jd, x, y, z, vx, vy, vz = map(float, row)
    except (TypeError, ValueError):
        return None
    if all(map(math.isfinite, (jd, x, y, z, vx, vy, vz))):
        return _State(jd, (x, y, z), (vx, vy, vz))
    return None


def _parse_vectors(text: str, body: OccultingBody) -> tuple[_State, ...]:
    header, start, rest = text.partition("$$SOE")
    content, end, _ = rest.partition("$$EOE")
    if not start or not end:
        raise HorizonsEphemerisUnavailable(f"JPL Horizons has no spacecraft vectors centered on {body.name} for this time.")
    center = _CENTER_ID.search(header)
    if center is None or center[1] != body.id:
        raise ValueError("The center of the returned JPL Horizons vectors could not be verified.")

    states = {}
    for row in csv.reader(content.splitlines()):
        if len(row) >= 8:
            state = _read_state((row[0], *row[2:8]))
            if state is not None:
                states[state.jd_tdb] = state
    if not states:
        raise HorizonsEphemerisUnavailable("JPL Horizons returned no usable local position and velocity vectors.")
    return tuple(states[jd] for jd in sorted(states))


def _state_at(states: tuple[_State, ...], jd: float) -> _State | None:
    index = bisect_left(states, jd, key=lambda state: state.jd_tdb)
    for candidate in states[max(0, index - 1):index + 1]:
        if abs(candidate.jd_tdb - jd) <= _JD_TOLERANCE:
            return candidate
    if index == 0 or index == len(states):
        return None
    left, right = states[index - 1], states[index]
    span = (right.jd_tdb - left.jd_tdb) * DAY_S
    if span > 60.0 + 2 * _JD_TOLERANCE * DAY_S:
        return None

    # Cubic Hermite interpolation of nearby geometric vectors.
    fraction = (jd - left.jd_tdb) * DAY_S / span
    start = np.asarray(left.position_km)
    displacement = np.asarray(right.position_km) - start
    first = span * np.asarray(left.velocity_km_s)
    last = span * np.asarray(right.velocity_km_s)
    quadratic = 3 * displacement - 2 * first - last
    cubic = first + last - 2 * displacement
    position = start + fraction * (first + fraction * (quadratic + fraction * cubic))
    velocity = (first + fraction * (2 * quadratic + 3 * fraction * cubic)) / span
    return _State(jd, tuple(position.tolist()), tuple(velocity.tolist()))


def _orbital_geometry(state: _State, body: OccultingBody):
    position = np.asarray(state.position_km)
    velocity = np.asarray(state.velocity_km_s)
    distance = math.hypot(*position)
    radius = math.fsum(body.radii_km) / 3
    if distance <= min(body.radii_km):
        raise HorizonsEphemerisUnavailable(f"The current vectors place the spacecraft below {body.name}'s reference surface.")

    gm = _BODY_GM[body.id]
    energy = float(np.dot(velocity, velocity)) / 2 - gm / distance
    period_s = None
    if energy < 0:
        semimajor = -gm / (2 * energy)
        period_s = 2 * math.pi * semimajor * math.sqrt(semimajor / gm)

    normal = np.cross(position, velocity)
    angular_momentum = math.hypot(*normal)
    if angular_momentum <= 1e-10 * distance * math.hypot(*velocity):
        raise HorizonsEphemerisUnavailable("The current vectors do not define an orbital plane.")
    normal /= angular_momentum
    axis = np.array([1.0, 0.0, 0.0] if abs(normal[0]) < 0.9 else [0.0, 1.0, 0.0])
    horizontal = axis - np.dot(axis, normal) * normal
    horizontal /= math.hypot(*horizontal)
    vertical = np.cross(normal, horizontal)
    return radius, distance - radius, period_s, np.array([horizontal, vertical])


def _recent_trail(near, arc, current, span_days, step_minutes):
    earliest = current.jd_tdb - span_days
    max_gap_days = step_minutes * 60 / DAY_S + 2 * _JD_TOLERANCE
    samples = {state.jd_tdb: state for state in (*arc, *near)
               if earliest - max_gap_days <= state.jd_tdb < current.jd_tdb - _JD_TOLERANCE}
    selected = [current]
    for jd in sorted(samples, reverse=True):
        if selected[-1].jd_tdb - jd > max_gap_days:
            break
        selected.append(samples[jd])
        if jd <= earliest + _JD_TOLERANCE:
            break
    if len(selected) < 2:
        raise HorizonsEphemerisUnavailable("JPL Horizons has no continuous local trajectory at the selected time.")
    return tuple(reversed(selected))


def _flyby_trail(near: tuple[_State, ...], current: _State) -> tuple[_State, ...]:
    """Keep the contiguous dense vectors on both sides of the selected instant."""
    span = _LOCAL_HALF_SPAN_MINUTES * 60 / DAY_S
    max_gap = 60 / DAY_S + 2 * _JD_TOLERANCE
    samples = tuple(
        state for state in near
        if _JD_TOLERANCE < abs(state.jd_tdb - current.jd_tdb) <= span + _JD_TOLERANCE
    )
    split = bisect_left(samples, current.jd_tdb, key=lambda state: state.jd_tdb)
    before, after = [], []
    for direction, segment in ((before, reversed(samples[:split])), (after, samples[split:])):
        previous_jd = current.jd_tdb
        for state in segment:
            if abs(state.jd_tdb - previous_jd) > max_gap:
                break
            direction.append(state)
            previous_jd = state.jd_tdb
    if not before and not after:
        raise HorizonsEphemerisUnavailable("JPL Horizons has no continuous local trajectory at the selected time.")
    return (*reversed(before), current, *after)


class PlanetaryOrbitEphemeris:
    """Read center-relative vectors through the shared Horizons transport."""

    def __init__(self, horizons, timescale=None, *, custom_targets=None) -> None:
        self._custom_targets = custom_targets
        self._horizons = horizons
        self._timescale = timescale if timescale is not None else load.timescale(builtin=True)
        self._states: dict[Path, tuple[_State, ...]] = {}

    def primary_for(self, name: str) -> OccultingBody | None:
        if self._horizons is None:
            return None
        if self._custom_targets is not None:
            name = self._custom_targets.map_query(name, datetime.now(UTC))
        return primary_occulting_body(self._horizons.target_id(name))

    def orbit_track(self, name: str, when: datetime, center_id: str | None = None) -> PlanetaryOrbit:
        """Return the selected position and a continuous orbit or unbound arc."""
        when = when.astimezone(UTC) if when.utcoffset() is not None else when.replace(tzinfo=UTC)
        jd = self._timescale.from_datetime(when).tdb
        if self._horizons is None:
            raise ValueError("The spacecraft catalogue is unavailable.")
        query = self._custom_targets.map_query(name, when) if self._custom_targets else name
        target_id = self._horizons.target_id(query)
        if target_id is None:
            raise ValueError("This spacecraft has no JPL Horizons target ID.")
        body = PLANETARY_CENTERS.get(center_id) if center_id is not None else primary_occulting_body(target_id)
        if body is None or body.id not in _BODY_GM:
            raise ValueError("This spacecraft has no identified orbital body.")

        near_path = self._cache_path(target_id, body.id, "current")
        arc_path = self._cache_path(target_id, body.id, "arc")
        near = self._cached_states(near_path)
        current = _state_at(near, jd)
        refresh = current is None
        if refresh:
            half_span = _LOCAL_HALF_SPAN_MINUTES * 60 / DAY_S
            near = self._fetch(target_id, body, jd - half_span, jd + half_span, 1)
            current = _state_at(near, jd)
            if current is None:
                raise HorizonsEphemerisUnavailable("JPL Horizons has no nearby vectors for the selected time.")
            self._store_states(near_path, near)

        radius, altitude, period_s, axes = _orbital_geometry(current, body)
        if period_s is None:
            trail = _flyby_trail(near, current)
        else:
            span_days = min(period_s / DAY_S, _MAX_ARC_DAYS)
            step_minutes = max(1, math.ceil(span_days * DAY_S / (240 * 60)))
            arc = self._cached_states(arc_path)
            if refresh and jd - span_days < near[0].jd_tdb:
                try:
                    arc = self._fetch(target_id, body, jd - span_days - step_minutes * 60 / DAY_S,
                                      jd + max(_ARC_LOOKAHEAD_MINUTES, step_minutes) * 60 / DAY_S,
                                      step_minutes)
                except (OSError, ValueError):
                    # Keep actual dense vectors when the wider interval is unavailable.
                    pass
                else:
                    self._store_states(arc_path, arc)
            trail = _recent_trail(near, arc, current, span_days, step_minutes)

        projected = np.asarray([state.position_km for state in trail]) @ axes.T
        trajectory = tuple(map(tuple, projected.tolist()))
        position = tuple((np.asarray(current.position_km) @ axes.T).tolist())
        actual_start = self._timescale.tdb_jd(trail[0].jd_tdb).utc_datetime()
        actual_end = self._timescale.tdb_jd(trail[-1].jd_tdb).utc_datetime()
        return PlanetaryOrbit(name, body.name, radius, position, trajectory, altitude,
                              when, actual_start, actual_end, period_s)

    def _cache_path(self, target_id, body_id, series) -> Path:
        return self._horizons.cache_dir / "planetary_orbit_vectors" / f"{target_id}_{body_id}_{series}.csv"

    def _cached_states(self, path: Path) -> tuple[_State, ...]:
        if path not in self._states:
            try:
                with path.open(newline="", encoding="utf-8") as handle:
                    rows = csv.reader(handle)
                    if next(rows, None) != _HEADER:
                        return ()
                    states = {state.jd_tdb: state for row in rows if (state := _read_state(row)) is not None}
                self._states[path] = tuple(states[jd] for jd in sorted(states))
            except (OSError, UnicodeError, csv.Error):
                self._states[path] = ()
        return self._states[path]

    def _store_states(self, path: Path, states: tuple[_State, ...]):
        self._states[path] = states
        try:
            self._horizons._atomic_write_rows(
                path, _HEADER, [(s.jd_tdb, *s.position_km, *s.velocity_km_s) for s in states],
            )
        except OSError as exc:
            if self._horizons.logger is not None:
                self._horizons.logger.warning("Planetary orbit cache write failed: %s", exc)

    def _fetch(self, target_id, body, start_jd, end_jd, step_minutes):
        return _parse_vectors(self._horizons._request({
            "COMMAND": target_id,
            "OBJ_DATA": "NO",
            "MAKE_EPHEM": "YES",
            "EPHEM_TYPE": "VECTORS",
            "CENTER": f"500@{body.id}",
            "REF_SYSTEM": "ICRF",
            "REF_PLANE": "ECLIPTIC",
            "OUT_UNITS": "KM-S",
            "TIME_TYPE": "TDB",
            "CSV_FORMAT": "YES",
            "VEC_TABLE": "2",
            "VEC_CORR": "NONE",
            "START_TIME": f"JD{start_jd:.9f}",
            "STOP_TIME": f"JD{end_jd:.9f}",
            "STEP_SIZE": f"{step_minutes}m",
        }), body)
