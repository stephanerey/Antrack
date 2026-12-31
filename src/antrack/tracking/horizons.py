"""JPL Horizons spacecraft catalog and observer-ephemeris cache."""

from __future__ import annotations

import csv
import json
import math
import os
import re
import ssl
import tempfile
import threading
import time
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from itertools import islice
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from antrack.app_info import version

try:
    import certifi
except Exception:  # pragma: no cover - certifi is normally installed with skyfield
    certifi = None


HORIZONS_API_URL = "https://ssd.jpl.nasa.gov/api/horizons.api"
HORIZONS_SOURCE_URL = "https://ssd.jpl.nasa.gov/horizons/"
HORIZONS_USER_AGENT = f"Antrack/{version.lstrip('v')} (+https://github.com/stephanerey/Antrack/issues)"
_REQUEST_LOCK = threading.Lock()
_REQUEST_GAP_S = 1.0
_NEXT_REQUEST = 0.0
_MAX_PENDING_TRACKS = 12
_MAX_TRACK_CANDIDATES = 64
_FORECAST_STEPS = (60, 15, 5)


class HorizonsEphemerisUnavailable(ValueError):
    """The target exists, but Horizons has no trajectory for the requested date."""


@dataclass(slots=True)
class _DatedTrajectory:
    angles: list[tuple[float, float, float]]
    ranges_au: list[float | None] | None = None


def _positive_range_au(value: str | None) -> float | None:
    try:
        distance = float(value)
    except (TypeError, ValueError):
        return None
    return distance if math.isfinite(distance) and distance > 0.0 else None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _horizons_parameter(value: str) -> str:
    # Horizons splits unquoted values at spaces and commas after URL decoding.
    # TLIST already contains individually quoted epochs.
    if value.startswith("'") and value.endswith("'"):
        return value
    return f"'{value}'" if re.search(r"[\s,]", value) else value


def _datetime_to_jd(value: datetime) -> float:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp() / 86400.0 + 2440587.5


def _file_age_hours(path: Path, now: Optional[datetime] = None) -> Optional[float]:
    if not path.exists():
        return None
    now = now or _utc_now()
    modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return max(0.0, (now - modified).total_seconds() / 3600.0)


class HorizonsSpacecraftClient:
    """Download and cache official JPL Horizons spacecraft ephemerides."""

    def __init__(
        self,
        base_dir: str,
        *,
        target_aliases: Optional[Dict[str, str]] = None,
        catalog_refresh_hours: float = 24.0,
        track_refresh_hours: float = 6.0,
        timeout_s: float = 20.0,
        logger=None,
    ) -> None:
        self.base_dir = Path(base_dir).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.base_dir / "horizons_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.catalog_path = self.cache_dir / "spacecraft_catalog.csv"
        self.availability_path = self.cache_dir / "spacecraft_availability.csv"
        self.catalog_refresh_hours = max(1.0, float(catalog_refresh_hours))
        self.track_refresh_hours = max(0.25, float(track_refresh_hours))
        self.timeout_s = max(1.0, float(timeout_s))
        self.logger = logger
        self._target_aliases = {
            str(name).strip().casefold(): str(target_id).strip()
            for name, target_id in (target_aliases or {}).items()
            if str(name).strip() and str(target_id).strip()
        }
        self._targets: Dict[str, Tuple[str, str]] = {}
        self._user_targets: dict[str, str] = {}
        self._tracks: dict[str, _DatedTrajectory] = {}
        self._track_failures: Dict[str, Tuple[float, str, float]] = {}
        self._forecast_retry: dict[tuple[str, int], float] = {}
        self._forecast_active: set[tuple[str, int]] = set()
        self._track_queue: dict[str, int] = {}
        self._track_checks: dict[str, float] = {}
        self._track_in_flight: str | None = None
        self._track_worker_running = False
        self._track_worker_closed = False
        self._availability: Dict[str, Tuple[str, float, str]] = {}
        self._lock = threading.RLock()
        self._load_catalog_cache()
        self._load_availability_cache()

    def _ssl_context(self):
        if certifi is None:
            return None
        return ssl.create_default_context(cafile=certifi.where())

    def _request(self, params: Dict[str, str]) -> str:
        global _NEXT_REQUEST
        query = urlencode({key: _horizons_parameter(value) for key, value in params.items()})
        request = Request(
            f"{HORIZONS_API_URL}?{query}",
            headers={"User-Agent": HORIZONS_USER_AGENT, "Accept": "application/json"},
        )
        with _REQUEST_LOCK:
            with self._lock:
                if self._track_worker_closed:
                    raise RuntimeError("Horizons client is closed")
            delay = _NEXT_REQUEST - time.monotonic()
            if delay > _REQUEST_GAP_S:
                raise TimeoutError("JPL Horizons requests are temporarily deferred after a server response")
            if delay > 0:
                time.sleep(delay)
            try:
                with urlopen(request, timeout=self.timeout_s, context=self._ssl_context()) as response:
                    payload = response.read()
            except HTTPError as exc:
                if exc.code in (429, 503):
                    retry_after = exc.headers.get("Retry-After", "60") if exc.headers is not None else "60"
                    try:
                        retry = int(retry_after)
                    except (TypeError, ValueError):
                        try:
                            retry = (parsedate_to_datetime(retry_after) - _utc_now()).total_seconds()
                        except (TypeError, ValueError, OverflowError):
                            retry = 60
                    _NEXT_REQUEST = time.monotonic() + max(60, retry)
                raise
            finally:
                _NEXT_REQUEST = max(_NEXT_REQUEST, time.monotonic() + _REQUEST_GAP_S)
        data = json.loads(payload.decode("utf-8"))
        result = str(data.get("result") or "")
        if not result:
            raise ValueError("JPL Horizons returned an empty response")
        return result

    @staticmethod
    def _atomic_write_rows(path: Path, header: List[str], rows: List[Tuple]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".download", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(header)
                writer.writerows(rows)
                handle.flush()
            os.replace(temp_name, path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def _parse_catalog_result(result: str) -> Dict[str, Tuple[str, str]]:
        targets: Dict[str, Tuple[str, str]] = {}
        for line in result.splitlines():
            match = re.match(r"^\s*(-?\d+)\s+", line)
            if not match:
                continue
            target_id = match.group(1)
            numeric_id = int(target_id)
            remainder = line[match.end():]
            name_field = remainder[:35]
            is_spacecraft = numeric_id < 0 or "(spacecr" in name_field.casefold()
            if not is_spacecraft:
                continue
            # Horizons uses a fixed 35-character name field.  Long names can
            # therefore end in a partial marker such as ``(spacec`` or ``(s``.
            display_name = re.sub(r"\s*\(spacecraft\)\s*$", "", name_field, flags=re.IGNORECASE)
            display_name = re.sub(r"\s*\([^)]*$", "", display_name).strip()
            if "(simulation)" in display_name.casefold() or "(debris)" in display_name.casefold():
                continue
            if display_name:
                targets[display_name.casefold()] = (display_name, target_id)
        return targets

    def _load_catalog_cache(self) -> None:
        if not self.catalog_path.exists():
            return
        targets: Dict[str, Tuple[str, str]] = {}
        try:
            with self.catalog_path.open("r", newline="", encoding="utf-8-sig") as handle:
                for row in csv.DictReader(handle):
                    name = str(row.get("Name") or "").strip()
                    target_id = str(row.get("Horizons_ID") or "").strip()
                    if name and target_id:
                        name = re.sub(r"\s*\(spacecraft\)\s*$", "", name, flags=re.IGNORECASE)
                        name = re.sub(r"\s*\([^)]*$", "", name).strip()
                        if "(simulation)" in name.casefold() or "(debris)" in name.casefold():
                            continue
                        targets[name.casefold()] = (name, target_id)
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Horizons] spacecraft catalog cache read failed: {exc}")
            return
        with self._lock:
            self._targets = targets

    def refresh_catalog_if_due(self, force: bool = False) -> bool:
        age_hours = _file_age_hours(self.catalog_path)
        if not force and self._targets and age_hours is not None and age_hours < self.catalog_refresh_hours:
            return False
        try:
            result = self._request(
                {
                    "format": "json",
                    "COMMAND": "MB",
                    "MAKE_EPHEM": "NO",
                    "OBJ_DATA": "YES",
                }
            )
            targets = self._parse_catalog_result(result)
            if not targets:
                raise ValueError("no spacecraft found in the Horizons major-body catalog")
            rows = sorted(((target_id, name) for name, target_id in targets.values()), key=lambda row: row[1].casefold())
            self._atomic_write_rows(self.catalog_path, ["Horizons_ID", "Name"], rows)
            with self._lock:
                self._targets = targets
            if self.logger:
                self.logger.info(f"[Horizons] spacecraft catalog updated ({len(targets)} targets)")
            return True
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Horizons] spacecraft catalog update failed: {exc}")
            return False

    def list_targets(self) -> List[str]:
        with self._lock:
            return sorted((record[0] for record in self._targets.values()), key=str.casefold)

    def list_target_records(self) -> List[Tuple[str, str]]:
        """Return unique ``(display name, Horizons ID)`` records."""
        with self._lock:
            records = list(self._targets.values())
        unique = {}
        for display_name, target_id in records:
            unique.setdefault(target_id, (display_name, target_id))
        return sorted(unique.values(), key=lambda record: record[0].casefold())

    def _load_availability_cache(self) -> None:
        if not self.availability_path.exists():
            return
        availability: Dict[str, Tuple[str, float, str]] = {}
        try:
            with self.availability_path.open("r", newline="", encoding="utf-8-sig") as handle:
                for row in csv.DictReader(handle):
                    target_id = str(row.get("Horizons_ID") or "").strip()
                    status = str(row.get("Status") or "").strip().casefold()
                    checked_at = float(row.get("Checked_Unix") or 0.0)
                    message = str(row.get("Message") or "").strip()
                    if target_id and status in ("active", "archived"):
                        availability[target_id] = (status, checked_at, message)
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Horizons] availability cache read failed: {exc}")
            return
        now_wall = time.time()
        now_mono = time.monotonic()
        with self._lock:
            self._availability = availability
            for target_id, (status, checked_at, message) in availability.items():
                remaining = 24.0 * 3600.0 - max(0.0, now_wall - checked_at)
                if status == "archived" and message and remaining > 0.0:
                    self._track_failures[target_id] = (now_mono + remaining, message, checked_at)

    def _record_availability(self, target_id: str, status: str, message: str = "") -> None:
        checked_at = time.time()
        with self._lock:
            self._availability[str(target_id)] = (str(status), checked_at, str(message or ""))
            rows = sorted(
                (
                    item_id,
                    record[0],
                    f"{record[1]:.6f}",
                    record[2],
                )
                for item_id, record in self._availability.items()
            )
        try:
            self._atomic_write_rows(
                self.availability_path,
                ["Horizons_ID", "Status", "Checked_Unix", "Message"],
                rows,
            )
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Horizons] availability cache write failed: {exc}")

    def availability_status(self, target_id: str) -> Optional[str]:
        with self._lock:
            record = self._availability.get(str(target_id))
        if record is not None:
            return record[0]
        rows = self._load_track_cache(str(target_id)).angles
        current_jd = _datetime_to_jd(_utc_now())
        if rows and rows[0][0] <= current_jd <= rows[-1][0]:
            return "active"
        return None

    def target_id(self, name: str) -> Optional[str]:
        key = str(name or "").strip().casefold()
        with self._lock:
            if key in self._user_targets:
                return self._user_targets[key]
            record = self._targets.get(key)
        if record:
            return record[1]
        return self._target_aliases.get(key)

    def set_user_targets(self, aliases: dict[str, str]) -> None:
        """Replace only the profile's aliases. The remote catalog remains untouched."""
        with self._lock:
            self._user_targets = {query.casefold(): target for query, target in aliases.items()}

    def check_target(self, target_id: str) -> str:
        """Resolve a numeric identifier and verify current coverage before saving."""
        start = _utc_now().replace(second=0, microsecond=0)
        result = self._request({
            "format": "json", "COMMAND": target_id, "OBJ_DATA": "NO", "MAKE_EPHEM": "YES",
            "EPHEM_TYPE": "OBSERVER", "CENTER": "500@399", "QUANTITIES": "1",
            "START_TIME": start.strftime("%Y-%m-%d %H:%M"),
            "STOP_TIME": (start + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M"),
            "STEP_SIZE": "5 m", "CSV_FORMAT": "YES", "ANG_FORMAT": "DEG", "CAL_FORMAT": "JD",
        })
        match = re.search(r"Target body name:\s*([^\r\n{]+)", result)
        if not match or len(self._parse_track_result(result).angles) < 2:
            raise ValueError("No current Horizons trajectory for this ID. For an asteroid, use e.g. 469219;")
        return match.group(1).strip()

    def refresh_target(self, target_id: str) -> None:
        """Manual update from the editor, including objects not yet registered."""
        self._download_track(target_id, _utc_now())

    def _track_path(self, target_id: str) -> Path:
        safe_id = re.sub(r"[^0-9-]+", "_", str(target_id))
        return self.cache_dir / f"track_{safe_id}.csv"

    def _forecast_path(self, target_id: str, step_minutes: int) -> Path:
        safe_id = re.sub(r"[^0-9-]+", "_", str(target_id))
        return self.cache_dir / f"forecast_{safe_id}_{step_minutes}m.csv"

    @staticmethod
    def _parse_track_result(result: str, *, include_range: bool = False) -> _DatedTrajectory:
        in_rows = False
        rows = {}
        for line in result.splitlines():
            stripped = line.strip()
            if stripped == "$$SOE":
                in_rows = True
                continue
            if stripped == "$$EOE":
                break
            if not in_rows or not stripped:
                continue
            fields = next(csv.reader([line]))
            try:
                angles = (float(fields[0]), float(fields[3]), float(fields[4]))
            except (IndexError, TypeError, ValueError):
                continue
            if all(map(math.isfinite, angles)):
                # Observer quantity 20 appends delta (AU), then deldot (km/s).
                distance = _positive_range_au(fields[5]) if include_range and len(fields) > 5 else None
                rows[angles[0]] = angles, distance
        ordered = [rows[jd] for jd in sorted(rows)]
        return _DatedTrajectory(
            [angles for angles, _ in ordered],
            [distance for _, distance in ordered] if include_range else None,
        )

    def _load_track_cache(self, target_id: str) -> _DatedTrajectory:
        with self._lock:
            trajectory = self._tracks.get(target_id)
        if trajectory is not None:
            return trajectory
        trajectory = self._read_trajectory(self._track_path(target_id))
        if trajectory.angles:
            with self._lock:
                return self._tracks.setdefault(target_id, trajectory)
        return trajectory

    def _read_trajectory(self, path: Path) -> _DatedTrajectory:
        rows = []
        has_range = False
        try:
            with path.open("r", newline="", encoding="utf-8-sig") as handle:
                reader = csv.DictReader(handle)
                has_range = "Delta_AU" in (reader.fieldnames or ())
                for row in reader:
                    angles = (float(row["JD_UTC"]), float(row["RA_deg"]), float(row["DEC_deg"]))
                    if all(map(math.isfinite, angles)):
                        rows.append((angles, _positive_range_au(row.get("Delta_AU"))))
        except FileNotFoundError:
            return _DatedTrajectory([])
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Horizons] trajectory cache read failed for {path.name}: {exc}")
            return _DatedTrajectory([])
        rows.sort(key=lambda item: item[0][0])
        return _DatedTrajectory(
            [angles for angles, _ in rows],
            [distance for _, distance in rows] if has_range else None,
        )

    def _request_trajectory(self, target_id: str, start: datetime, stop: datetime, step_minutes: int):
        return self._request_observer_trajectory(target_id, start, stop, step_minutes).angles

    def _request_observer_trajectory(
        self, target_id: str, start: datetime, stop: datetime, step_minutes: int, *, include_range: bool = False
    ) -> _DatedTrajectory:
        result = self._request(
            {
                "format": "json",
                "COMMAND": str(target_id),
                "MAKE_EPHEM": "YES",
                "EPHEM_TYPE": "OBSERVER",
                "CENTER": "500@399",
                "START_TIME": start.strftime("%Y-%m-%d %H:%M"),
                "STOP_TIME": stop.strftime("%Y-%m-%d %H:%M"),
                "STEP_SIZE": f"{step_minutes} m",
                "QUANTITIES": "1,20" if include_range else "1",
                "CSV_FORMAT": "YES",
                "ANG_FORMAT": "DEG",
                "CAL_FORMAT": "JD",
                "OBJ_DATA": "NO",
            }
        )
        trajectory = self._parse_track_result(result, include_range=include_range)
        if len(trajectory.angles) < 2:
            match = re.search(r"No ephemeris for target[^\r\n]*", result, flags=re.IGNORECASE)
            if match:
                raise HorizonsEphemerisUnavailable(match.group(0).strip())
            raise ValueError(f"no usable observer ephemeris returned for Horizons ID {target_id}")
        return trajectory

    def _download_track(self, target_id: str, center_time: datetime) -> List[Tuple[float, float, float]]:
        start = center_time.astimezone(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=24)
        stop = start + timedelta(days=4, minutes=5)
        trajectory = self._request_observer_trajectory(target_id, start, stop, 5, include_range=True)
        rows = trajectory.angles
        assert trajectory.ranges_au is not None
        self._atomic_write_rows(
            self._track_path(target_id),
            ["JD_UTC", "RA_deg", "DEC_deg", "Delta_AU"],
            [(*angles, distance) for angles, distance in zip(rows, trajectory.ranges_au, strict=True)],
        )
        with self._lock:
            self._tracks[target_id] = trajectory
            self._track_failures.pop(target_id, None)
        if rows[0][0] <= _datetime_to_jd(center_time) <= rows[-1][0]:
            self._record_availability(target_id, "active")
        if self.logger:
            self.logger.info(f"[Horizons] cached {len(rows)} ephemeris rows for target {target_id}")
        return rows

    def cached_forecasts(self, name: str):
        """Read independent persisted series, coarse first so a later overlay is finer."""
        target_id = self.target_id(name)
        if target_id is None:
            return []
        return [
            rows for step in _FORECAST_STEPS
            if (rows := self._read_trajectory(self._forecast_path(target_id, step)).angles)
        ]

    def ranged_tracks(self, name: str, *, forecast=False):
        """Geocentric directions and matching ranges for observer parallax."""
        target_id = self.target_id(name)
        if target_id is None:
            return
        if forecast:
            for step in _FORECAST_STEPS:
                track = self._read_trajectory(self._forecast_path(target_id, step))
                if track.ranges_au:
                    yield track.angles, track.ranges_au
        track = self._load_track_cache(target_id)
        if track.ranges_au:
            yield track.angles, track.ranges_au

    def ensure_forecast(self, name: str, start: datetime, stop: datetime) -> bool:
        """Fetch an explicit forecast away from the tracking worker and its high-rate cache."""
        target_id = self.target_id(name)
        if target_id is None:
            return False
        start = start.astimezone(timezone.utc)
        stop = stop.astimezone(timezone.utc)
        span = stop - start
        if not timedelta(0) < span <= timedelta(days=367):
            raise ValueError("The Horizons forecast must span between zero and 367 days")
        step = 5 if span <= timedelta(days=8) else 15 if span <= timedelta(days=31) else 60
        first, last = _datetime_to_jd(start), _datetime_to_jd(stop)
        ranged = name.startswith("user:")
        suitable = [self._load_track_cache(target_id)]
        suitable.extend(self._read_trajectory(self._forecast_path(target_id, resolution))
                        for resolution in _FORECAST_STEPS if resolution <= step)
        for track in suitable:
            if ranged and not track.ranges_au:
                continue
            rows = track.angles
            if rows and rows[0][0] <= first and rows[-1][0] >= last:
                return True

        key = (target_id, step)
        with self._lock:
            if key in self._forecast_active or time.monotonic() < self._forecast_retry.get(key, 0):
                return False
            self._forecast_active.add(key)
        try:
            start_minute = (start - timedelta(days=1)).replace(second=0, microsecond=0)
            padded_stop = stop + timedelta(hours=12)
            samples = math.ceil((padded_stop - start_minute).total_seconds() / (60 * step))
            stop_minute = start_minute + timedelta(minutes=samples * step)
            header = ["JD_UTC", "RA_deg", "DEC_deg"]
            if ranged:
                track = self._request_observer_trajectory(target_id, start_minute, stop_minute, step, include_range=True)
                rows = track.angles
                header.append("Delta_AU")
                stored = [(*row, delta) for row, delta in zip(rows, track.ranges_au, strict=True)]
            else:
                rows = stored = self._request_trajectory(target_id, start_minute, stop_minute, step)
            self._atomic_write_rows(self._forecast_path(target_id, step), header, stored)
            if rows[0][0] <= first and rows[-1][0] >= last:
                return True
            with self._lock:
                self._forecast_retry[key] = time.monotonic() + 900.0
            return False
        except Exception as exc:
            retry = 86400.0 if isinstance(exc, HorizonsEphemerisUnavailable) else 900.0
            with self._lock:
                self._forecast_retry[key] = time.monotonic() + retry
            if self.logger:
                self.logger.warning(f"[Horizons] forecast unavailable for {target_id}: {exc}")
            return False
        finally:
            with self._lock:
                self._forecast_active.discard(key)

    def queue_tracks(self, names, submit_task, *, priority: int = 0) -> None:
        """Coalesce visible and selected targets into one bounded background queue."""
        with self._lock:
            if self._track_worker_closed:
                return
            now = time.monotonic()
            for name in islice(names, _MAX_TRACK_CANDIDATES):
                target_id = self.target_id(name)
                if target_id is None or target_id == self._track_in_flight:
                    continue
                failure = self._track_failures.get(target_id)
                if now < self._track_checks.get(target_id, 0) or (failure and now < failure[0]):
                    continue
                if target_id in self._track_queue:
                    self._track_queue[target_id] = max(priority, self._track_queue[target_id])
                    continue
                if len(self._track_queue) >= _MAX_PENDING_TRACKS:
                    displaced = min(self._track_queue, key=self._track_queue.__getitem__)
                    if self._track_queue[displaced] >= priority:
                        continue
                    self._track_queue.pop(displaced)
                self._track_queue[target_id] = priority
            if not self._track_queue or self._track_worker_running:
                return
            self._track_worker_running = True
        try:
            submit_task(self._drain_tracks)
        except RuntimeError:
            with self._lock:
                self._track_worker_running = False

    def _drain_tracks(self):
        while True:
            with self._lock:
                if self._track_worker_closed or not self._track_queue:
                    self._track_worker_running = False
                    return
                target_id = max(self._track_queue, key=self._track_queue.__getitem__)
                self._track_queue.pop(target_id)
                self._track_in_flight = target_id
            try:
                self._track_for_time(target_id, _utc_now(), upgrade_range=True)
            except Exception as exc:
                if self.logger:
                    self.logger.warning(f"[Horizons] track warmup failed for {target_id}: {exc}")
            finally:
                with self._lock:
                    self._track_in_flight = None
                    self._track_checks[target_id] = time.monotonic() + 60.0

    def track_refresh_status(self, name: str) -> str:
        target_id = self.target_id(name)
        if target_id is None:
            return "unavailable"
        with self._lock:
            if target_id == self._track_in_flight:
                return "fetching"
            if target_id in self._track_queue:
                return "queued"
            trajectory = self._tracks.get(target_id)
            rows = trajectory.angles if trajectory else []
            jd = _datetime_to_jd(_utc_now())
            if rows and rows[0][0] <= jd <= rows[-1][0]:
                return "ready"
            failure = self._track_failures.get(target_id)
            if failure and time.monotonic() < failure[0]:
                status = self._availability.get(target_id)
                return "unavailable" if status and status[0] == "archived" else "cooldown"
            return "idle"

    def close_track_queue(self) -> None:
        with self._lock:
            self._track_worker_closed = True
            self._track_queue.clear()

    def _track_for_time(self, target_id: str, when: datetime, *, upgrade_range: bool = False) -> List[Tuple[float, float, float]]:
        requested_jd = _datetime_to_jd(when)
        trajectory = self._load_track_cache(target_id)
        rows = trajectory.angles

        path = self._track_path(target_id)
        age_hours = _file_age_hours(path)
        fresh = age_hours is not None and age_hours < self.track_refresh_hours
        covered = bool(rows and rows[0][0] <= requested_jd <= rows[-1][0])
        if fresh and covered and (not upgrade_range or trajectory.ranges_au is not None):
            return rows

        with self._lock:
            failure = self._track_failures.get(target_id)
        if failure is not None:
            retry_after, _, _ = failure
            if time.monotonic() < retry_after:
                return rows if covered else []
            with self._lock:
                self._track_failures.pop(target_id, None)

        try:
            return self._download_track(target_id, when)
        except Exception as exc:
            retry_seconds = 24.0 * 3600.0 if isinstance(exc, HorizonsEphemerisUnavailable) else 15.0 * 60.0
            message = str(exc)
            with self._lock:
                self._track_failures[target_id] = (
                    time.monotonic() + retry_seconds,
                    message,
                    time.time(),
                )
            if isinstance(exc, HorizonsEphemerisUnavailable) and not covered:
                self._record_availability(target_id, "archived", message)
            if self.logger:
                self.logger.warning(f"[Horizons] track update failed for {target_id}: {message}")
            return rows if covered else []

    def last_error(self, name: str) -> Optional[str]:
        target_id = self.target_id(name)
        if target_id is None:
            return None
        with self._lock:
            failure = self._track_failures.get(target_id)
        return failure[1] if failure is not None else None

    def cached_track(self, name: str) -> List[Tuple[float, float, float]]:
        """Read a dated trajectory already in memory or on disk, without refreshing it."""
        target_id = self.target_id(name)
        if target_id is None:
            return []
        return self._load_track_cache(target_id).angles

    def cached_range_au_at(self, name: str, when: datetime) -> float | None:
        """Interpolate the geocentric range in AU from a cached live trajectory."""
        target_id = self.target_id(name)
        if target_id is None:
            return None
        trajectory = self._load_track_cache(target_id)
        if not trajectory.ranges_au:
            return None

        jd = _datetime_to_jd(when)
        rows = trajectory.angles
        index = bisect_left(rows, jd, key=lambda row: row[0])
        if index == len(rows):
            return None
        if rows[index][0] == jd:
            return trajectory.ranges_au[index]
        if index == 0:
            return None
        previous = trajectory.ranges_au[index - 1]
        current = trajectory.ranges_au[index]
        if previous is None or current is None:
            return None
        fraction = (jd - rows[index - 1][0]) / (rows[index][0] - rows[index - 1][0])
        return previous + (current - previous) * fraction

    def radec_at(self, name: str, when: datetime) -> Optional[Tuple[float, float]]:
        """Return interpolated ``(RA hours, DEC degrees)`` for a Horizons spacecraft."""
        target_id = self.target_id(name)
        if target_id is None:
            return None
        return self._interpolate_radec(self._track_for_time(target_id, when), when)

    def cached_radec_at(self, name: str, when: datetime) -> Optional[Tuple[float, float]]:
        return self._interpolate_radec(self.cached_track(name), when)

    @staticmethod
    def _interpolate_radec(rows, when: datetime) -> Optional[Tuple[float, float]]:
        jd = _datetime_to_jd(when)
        if not rows or not rows[0][0] <= jd <= rows[-1][0]:
            return None
        low = 0
        high = len(rows)
        while low < high:
            middle = (low + high) // 2
            if rows[middle][0] < jd:
                low = middle + 1
            else:
                high = middle
        index = low
        if index <= 0:
            ra_deg, dec_deg = rows[0][1], rows[0][2]
        elif index >= len(rows):
            ra_deg, dec_deg = rows[-1][1], rows[-1][2]
        else:
            jd0, ra0, dec0 = rows[index - 1]
            jd1, ra1, dec1 = rows[index]
            fraction = 0.0 if jd1 == jd0 else (jd - jd0) / (jd1 - jd0)
            ra_delta = (ra1 - ra0 + 180.0) % 360.0 - 180.0
            ra_deg = (ra0 + fraction * ra_delta) % 360.0
            dec_deg = dec0 + fraction * (dec1 - dec0)
        return ra_deg / 15.0, dec_deg

    def status(self, name: Optional[str] = None) -> Dict[str, object]:
        target_id = self.target_id(name) if name else None
        track_path = self._track_path(target_id) if target_id else None
        status_path = track_path if track_path is not None and track_path.exists() else self.catalog_path
        updated_at = status_path.stat().st_mtime if status_path.exists() else None
        source = "JPL Horizons"
        refresh_label = f"catalogue {self.catalog_refresh_hours:g} h; trajectoire {self.track_refresh_hours:g} h"
        if target_id:
            detail = "trajectoire" if track_path is not None and track_path.exists() else "catalogue"
            source += f" ({detail} {name}, ID {target_id})"
            error = self.last_error(name)
            if error:
                source = f"JPL Horizons (trajectoire indisponible pour {name}, ID {target_id})"
                refresh_label = error
        return {
            "source": source,
            "source_url": HORIZONS_SOURCE_URL,
            "updated_at": updated_at,
            "auto_update": True,
            "refresh_label": refresh_label,
            "count": len(self.list_targets()),
        }
