"""Optional Doppler terms from matched JPL Horizons and station states."""

from __future__ import annotations

import csv
import math
import re
from bisect import bisect_left
from dataclasses import dataclass
from threading import Lock
from time import monotonic

import numpy as np
from skyfield.constants import AU_KM, DAY_S

from antrack.tracking.doppler import LIGHT_SPEED_KM_S, projected_range_rate
from antrack.tracking.horizons import HorizonsSpacecraftClient
from antrack.tracking.horizons_precision import PrecisionSample
from antrack.tracking.occultation import primary_occulting_body


HORIZONS_DOPPLER_TERMS_SOURCE = "JPL Horizons · ICRF vectors"
_EPOCH_TOLERANCE_S = 0.001
_RENEW_MARGIN_S = 120.0
_RETRY_S = 900.0
_RATE_CLOSURE_KM_S = 0.001


@dataclass(frozen=True, slots=True)
class HorizonsDopplerTerms:
    primary_name: str
    planet_km_s: float
    spacecraft_km_s: float


@dataclass(frozen=True, slots=True)
class _States:
    epochs_tdb: tuple[float, ...]
    vectors: tuple[np.ndarray, ...]
    step_s: float

    def at(self, epoch_tdb: float) -> np.ndarray | None:
        index = bisect_left(self.epochs_tdb, epoch_tdb)
        for nearest in (index, index - 1):
            if (0 <= nearest < len(self.epochs_tdb)
                    and abs(self.epochs_tdb[nearest] - epoch_tdb) * DAY_S <= _EPOCH_TOLERANCE_S):
                return self.vectors[nearest]
        if not 0 < index < len(self.epochs_tdb):
            return None
        before, after = self.epochs_tdb[index - 1:index + 1]
        if (after - before) * DAY_S > self.step_s + _EPOCH_TOLERANCE_S:
            return None
        fraction = (epoch_tdb - before) / (after - before)
        left, right = self.vectors[index - 1:index + 1]
        return left + fraction * (right - left)


def _parse_states(result: str, target_id: str, step_s: float) -> _States:
    header, start, content = result.partition("$$SOE")
    table, end, _ = content.partition("$$EOE")
    fields = (
        rf"^Target body name:[^\r\n]*\({re.escape(target_id)}\)\s*\{{",
        r"^Center body name:\s*Solar System Barycenter\s*\(0\)",
        r"^Output units\s*:\s*KM-S",
        r"^Output type\s*:\s*GEOMETRIC cartesian states",
        r"^Reference frame\s*:\s*ICRF",
    )
    if not start or not end or not all(re.search(field, header, re.MULTILINE) for field in fields):
        raise ValueError("Horizons returned an unexpected barycentric vector table.")
    rows = {}
    for row in csv.reader(table.strip().splitlines()):
        try:
            epoch = float(row[0])
            vector = np.array(row[2:8], dtype=float)
        except (IndexError, ValueError):
            continue
        if math.isfinite(epoch) and vector.shape == (6,) and np.isfinite(vector).all():
            rows[epoch] = vector
    epochs = tuple(sorted(rows))
    return _States(epochs, tuple(rows[epoch] for epoch in epochs), step_s)


def _emission_epoch(receive_tdb: float, distance_au: float) -> float:
    return receive_tdb - distance_au * AU_KM / (LIGHT_SPEED_KM_S * DAY_S)


def _project_terms(
    sample: PrecisionSample, spacecraft: np.ndarray, planet: np.ndarray, station, primary_name: str,
) -> HorizonsDopplerTerms | None:
    ra, dec = math.radians(sample.ra_hours * 15.0), math.radians(sample.dec_deg)
    sightline = np.array((math.cos(ra) * math.cos(dec), math.sin(ra) * math.cos(dec), math.sin(dec)))
    range_km = sample.distance_au * AU_KM
    expected = sightline * range_km
    observed = spacecraft[:3] - station.position.km
    # Small EOP/ephemeris differences and interpolation are allowed. A wrong
    # site, frame, time or stale trajectory should fail this geometry check.
    if not np.linalg.norm(expected - observed) <= max(0.25, range_km * 2e-8):
        return None
    # Horizons quantity 20 projects geometric velocities evaluated at their
    # respective emission and reception epochs onto the astrometric ray.
    planet_rate = projected_range_rate(sightline, planet[3:] - station.velocity.km_per_s)
    spacecraft_rate = projected_range_rate(sightline, spacecraft[3:] - planet[3:])
    if planet_rate is None or spacecraft_rate is None or not math.isclose(
        planet_rate + spacecraft_rate, sample.range_rate_km_s, rel_tol=0.0, abs_tol=_RATE_CLOSURE_KM_S,
    ):
        return None
    return HorizonsDopplerTerms(primary_name, planet_rate, spacecraft_rate)


class HorizonsDopplerCache:
    """Cache short ICRF state tables. Only the selected spacecraft requests them."""

    def __init__(self, client: HorizonsSpacecraftClient, *, logger=None) -> None:
        self._client = client
        self._logger = logger
        self._lock = Lock()
        self._tables: dict[str, _States] = {}
        self._retry_after: dict[str, float] = {}
        self._pending = False
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._tables.clear()

    def queue_refresh(self, name: str, receive_tdb: float, distance_au: float, submit_task) -> None:
        target_id = self._client.target_id(name)
        primary = primary_occulting_body(target_id)
        if primary is None or not math.isfinite(receive_tdb) or not math.isfinite(distance_au) or distance_au <= 0:
            return
        emission = _emission_epoch(receive_tdb, distance_au)
        now = monotonic()
        with self._lock:
            if self._closed or self._pending:
                return
            missing = tuple(
                body_id for body_id in (target_id, primary.id)
                if now >= self._retry_after.get(body_id, 0)
                and not self._covers(body_id, emission)
            )
            if not missing:
                return
            self._pending = True
        try:
            submit_task(self._refresh, missing, emission)
        except RuntimeError:
            with self._lock:
                self._pending = False
                self._retry_after.update(dict.fromkeys(missing, now + _RETRY_S))

    def _covers(self, body_id: str, emission: float) -> bool:
        table = self._tables.get(body_id)
        return (table is not None and table.at(emission) is not None
                and table.epochs_tdb[-1] - emission > _RENEW_MARGIN_S / DAY_S)

    def _refresh(self, missing: tuple[str, ...], emission: float) -> None:
        try:
            for body_id in missing:
                with self._lock:
                    if self._closed:
                        break
                try:
                    table = self._request_states(body_id, emission)
                    if table.at(emission) is None:
                        raise ValueError("Horizons vector table does not cover the requested emission time.")
                except (OSError, RuntimeError, ValueError, csv.Error) as exc:
                    if self._logger is not None:
                        self._logger.warning("Horizons Doppler terms unavailable for %s: %s", body_id, exc)
                    with self._lock:
                        self._retry_after[body_id] = monotonic() + _RETRY_S
                else:
                    with self._lock:
                        if not self._closed:
                            self._tables[body_id] = table
                            self._retry_after.pop(body_id, None)
        finally:
            with self._lock:
                self._pending = False

    def _request_states(self, body_id: str, emission: float) -> _States:
        # Host motion is shared among orbiters and evolves much more slowly.
        step_s, width_s = (10, 1800) if body_id.startswith("-") else (120, 7200)
        first = emission - _RENEW_MARGIN_S / DAY_S
        last = first + width_s / DAY_S
        result = self._client._request({
            "format": "json", "COMMAND": body_id, "OBJ_DATA": "NO", "MAKE_EPHEM": "YES",
            "EPHEM_TYPE": "VECTORS", "CENTER": "500@0", "REF_SYSTEM": "ICRF", "REF_PLANE": "FRAME",
            "VEC_CORR": "NONE", "OUT_UNITS": "KM-S", "VEC_TABLE": "2", "CSV_FORMAT": "YES",
            "TIME_TYPE": "TDB", "START_TIME": f"JD{first:.12f}", "STOP_TIME": f"JD{last:.12f}",
            "STEP_SIZE": str(width_s // step_s),
        })
        return _parse_states(result, body_id, step_s)

    def terms_at(self, name: str, time, sample: PrecisionSample, receiver) -> HorizonsDopplerTerms | None:
        target_id = self._client.target_id(name)
        primary = primary_occulting_body(target_id)
        if primary is None:
            return None
        emission = _emission_epoch(float(time.tdb), sample.distance_au)
        with self._lock:
            probe_table, host_table = self._tables.get(target_id), self._tables.get(primary.id)
        if probe_table is None or host_table is None:
            return None
        probe, host = probe_table.at(emission), host_table.at(emission)
        if probe is None or host is None:
            return None
        return _project_terms(sample, probe, host, receiver.at(time), primary.name)
