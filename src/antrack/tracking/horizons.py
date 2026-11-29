"""JPL Horizons spacecraft catalog and observer-ephemeris cache."""

from __future__ import annotations

import csv
import json
import os
import re
import ssl
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode
from urllib.request import urlopen

try:
    import certifi
except Exception:  # pragma: no cover - certifi is normally installed with skyfield
    certifi = None


HORIZONS_API_URL = "https://ssd.jpl.nasa.gov/api/horizons.api"
HORIZONS_SOURCE_URL = "https://ssd.jpl.nasa.gov/horizons/"


class HorizonsEphemerisUnavailable(ValueError):
    """The target exists, but Horizons has no trajectory for the requested date."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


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
        self._tracks: Dict[str, List[Tuple[float, float, float]]] = {}
        self._track_failures: Dict[str, Tuple[float, str, float]] = {}
        self._availability: Dict[str, Tuple[str, float, str]] = {}
        self._lock = threading.RLock()
        self._load_catalog_cache()
        self._load_availability_cache()

    def _ssl_context(self):
        if certifi is None:
            return None
        return ssl.create_default_context(cafile=certifi.where())

    def _request(self, params: Dict[str, str]) -> str:
        query = urlencode(params)
        with urlopen(
            f"{HORIZONS_API_URL}?{query}",
            timeout=self.timeout_s,
            context=self._ssl_context(),
        ) as response:
            payload = response.read()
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
        rows = self._load_track_cache(str(target_id))
        current_jd = _datetime_to_jd(_utc_now())
        if rows and rows[0][0] <= current_jd <= rows[-1][0]:
            return "active"
        return None

    def target_id(self, name: str) -> Optional[str]:
        key = str(name or "").strip().casefold()
        with self._lock:
            record = self._targets.get(key)
        if record:
            return record[1]
        return self._target_aliases.get(key)

    def _track_path(self, target_id: str) -> Path:
        safe_id = re.sub(r"[^0-9-]+", "_", str(target_id))
        return self.cache_dir / f"track_{safe_id}.csv"

    @staticmethod
    def _parse_track_result(result: str) -> List[Tuple[float, float, float]]:
        in_rows = False
        rows: List[Tuple[float, float, float]] = []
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
                rows.append((float(fields[0]), float(fields[3]), float(fields[4])))
            except (IndexError, TypeError, ValueError):
                continue
        return rows

    def _load_track_cache(self, target_id: str) -> List[Tuple[float, float, float]]:
        path = self._track_path(target_id)
        if not path.exists():
            return []
        rows: List[Tuple[float, float, float]] = []
        try:
            with path.open("r", newline="", encoding="utf-8-sig") as handle:
                for row in csv.DictReader(handle):
                    rows.append((float(row["JD_UTC"]), float(row["RA_deg"]), float(row["DEC_deg"])))
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Horizons] track cache read failed for {target_id}: {exc}")
            return []
        rows.sort(key=lambda item: item[0])
        return rows

    def _download_track(self, target_id: str, center_time: datetime) -> List[Tuple[float, float, float]]:
        start = center_time.astimezone(timezone.utc) - timedelta(hours=12)
        stop = center_time.astimezone(timezone.utc) + timedelta(hours=36)
        result = self._request(
            {
                "format": "json",
                "COMMAND": str(target_id),
                "MAKE_EPHEM": "YES",
                "EPHEM_TYPE": "OBSERVER",
                "CENTER": "500@399",
                "START_TIME": start.strftime("%Y-%m-%d %H:%M"),
                "STOP_TIME": stop.strftime("%Y-%m-%d %H:%M"),
                # Five-minute samples keep API responses small; interpolation is
                # sufficient for deep-space targets. Fast Earth orbiters belong
                # in the CelesTrak/TLE target type.
                "STEP_SIZE": "5 m",
                "QUANTITIES": "1",
                "CSV_FORMAT": "YES",
                "ANG_FORMAT": "DEG",
                "CAL_FORMAT": "JD",
                "OBJ_DATA": "NO",
            }
        )
        rows = self._parse_track_result(result)
        if len(rows) < 2:
            match = re.search(r"No ephemeris for target[^\r\n]*", result, flags=re.IGNORECASE)
            if match:
                raise HorizonsEphemerisUnavailable(match.group(0).strip())
            raise ValueError(f"no usable observer ephemeris returned for Horizons ID {target_id}")
        self._atomic_write_rows(self._track_path(target_id), ["JD_UTC", "RA_deg", "DEC_deg"], rows)
        with self._lock:
            self._tracks[target_id] = rows
            self._track_failures.pop(target_id, None)
        self._record_availability(target_id, "active")
        if self.logger:
            self.logger.info(f"[Horizons] cached {len(rows)} ephemeris rows for target {target_id}")
        return rows

    def _track_for_time(self, target_id: str, when: datetime) -> List[Tuple[float, float, float]]:
        requested_jd = _datetime_to_jd(when)
        with self._lock:
            rows = self._tracks.get(target_id) or []
        if not rows:
            rows = self._load_track_cache(target_id)
            if rows:
                with self._lock:
                    self._tracks[target_id] = rows

        path = self._track_path(target_id)
        age_hours = _file_age_hours(path)
        fresh = age_hours is not None and age_hours < self.track_refresh_hours
        covered = bool(rows and rows[0][0] <= requested_jd <= rows[-1][0])
        if fresh and covered:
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
            if isinstance(exc, HorizonsEphemerisUnavailable):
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

    def radec_at(self, name: str, when: datetime) -> Optional[Tuple[float, float]]:
        """Return interpolated ``(RA hours, DEC degrees)`` for a Horizons spacecraft."""
        target_id = self.target_id(name)
        if target_id is None:
            return None
        rows = self._track_for_time(target_id, when)
        if not rows:
            return None
        jd = _datetime_to_jd(when)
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
