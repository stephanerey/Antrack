# tracking/spacecrafts.py
import csv
import math
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from threading import RLock
from typing import List, Optional, Tuple

import spiceypy as sp
from skyfield.api import load
from skyfield.constants import DAY_S, T0
from skyfield.timelib import Timescale
from spiceypy.utils.exceptions import SpiceyError

from antrack.tracking.doppler import LIGHT_SPEED_KM_S, projected_range_rate
from antrack.tracking.horizons import HorizonsSpacecraftClient
from antrack.tracking.occultation import (
    SitePosition,
    SpacecraftVisibility,
    primary_occulting_body,
    spice_site_occultation,
    spice_site_position,
)
from antrack.tracking.radiosources import RaDecCatalog


_SPICE_LOCK = RLock()


@cache
def _builtin_timescale() -> Timescale:
    return load.timescale(builtin=True)


def _spice_ephemeris_seconds(when: datetime) -> float | None:
    if when.utcoffset() is None:
        return None
    time = _builtin_timescale().from_datetime(when)
    # Preserve the fractional day without subtracting two full Julian dates.
    return (time.whole - T0) * DAY_S + time.tdb_fraction * DAY_S


_DEFAULT_NAMES = [
    # Liste générique (sera filtrée par presence des kernels)
    "VOYAGER 1", "VOYAGER 2",
    "CASSINI", "NEW HORIZONS",
    "JUNO", "JUICE",
    "MARS RECONNAISSANCE ORBITER", "MARS EXPRESS", "MAVEN",
    "BEPI COLOMBO", "OSIRIS-REX", "PARKER SOLAR PROBE",
    "TGO", "EXOMARS TRACE GAS ORBITER",
]

SPACECRAFT_GROUP_ACTIVE = "Active"
SPACECRAFT_GROUP_ARCHIVED = "Archived"


@dataclass(frozen=True, slots=True)
class SpacecraftRangeRate:
    total_km_s: float
    primary_name: str | None = None
    planet_km_s: float | None = None
    spacecraft_km_s: float | None = None


class SpacecraftRepo:
    """
    Gestionnaire du catalogue RA/DEC et des kernels SPICE pour les sondes spatiales.
    Les fichiers .bsp doivent être placés dans src/data/spacecrafts/.
        Le fichier spacecrafts.txt peut etre un CSV
        Name,RA_hms,Dec_dms,Horizons_ID.
    L'ancien format (un nom SPICE par ligne) reste accepte.
    """
    def __init__(
        self,
        base_dir: str,
        logger=None,
        horizons_catalog_refresh_hours: float = 24.0,
        horizons_track_refresh_hours: float = 6.0,
        download_timeout_s: float = 20.0,
    ):
        self.base_dir = os.path.abspath(base_dir)
        os.makedirs(self.base_dir, exist_ok=True)
        self.logger = logger
        self._kernels_loaded = False
        self._catalog = RaDecCatalog(
            self.base_dir,
            logger=logger,
            extensions=(".txt", ".csv"),
            log_name="Spacecraft",
        )
        self.horizons = HorizonsSpacecraftClient(
            self.base_dir,
            target_aliases=self._read_horizons_aliases(),
            catalog_refresh_hours=horizons_catalog_refresh_hours,
            track_refresh_hours=horizons_track_refresh_hours,
            timeout_s=download_timeout_s,
            logger=logger,
        )

    def _read_horizons_aliases(self):
        """Read optional stable JPL target IDs from the curated local catalogue."""
        path = os.path.join(self.base_dir, "spacecrafts.txt")
        aliases = {}
        if not os.path.isfile(path):
            return aliases
        try:
            with open(path, "r", newline="", encoding="utf-8-sig") as handle:
                for row in csv.DictReader(handle):
                    name = str(row.get("Name") or "").strip()
                    target_id = str(row.get("Horizons_ID") or "").strip()
                    if name and target_id:
                        aliases[name] = target_id
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Spacecraft] Horizons aliases read failed: {exc}")
        return aliases

    # ---- Kernels ----
    def _load_kernels_once(self):
        if self._kernels_loaded:
            return
        files = [f for f in os.listdir(self.base_dir) if f.lower().endswith(".bsp")]
        for fname in files:
            path = os.path.join(self.base_dir, fname)
            try:
                sp.furnsh(path)
                if self.logger:
                    self.logger.info(f"[Spacecraft] loaded {fname}")
            except Exception as e:
                if self.logger:
                    self.logger.error(f"[Spacecraft] error loading {fname}: {e}")
        self._kernels_loaded = True

    # ---- Listing / résolution ----
    def _legacy_names(self) -> List[str]:
        """Read the historical one-SPICE-name-per-line format."""
        names = []
        txt = os.path.join(self.base_dir, "spacecrafts.txt")
        if os.path.isfile(txt):
            try:
                with open(txt, "r", encoding="utf-8-sig") as handle:
                    for line in handle:
                        name = line.strip()
                        if name and not name.startswith("#") and "," not in name:
                            names.append(name)
            except Exception as exc:  # pragma: no cover - defensive logging
                if self.logger:
                    self.logger.error(f"[Spacecraft] read spacecrafts.txt failed: {exc}")
        return sorted(set(names), key=str.casefold)

    def list_groups(self) -> List[str]:
        return [SPACECRAFT_GROUP_ACTIVE, SPACECRAFT_GROUP_ARCHIVED]

    def _grouped_spacecrafts(self) -> Tuple[List[str], List[str]]:
        """Return conservatively classified active and archived display names."""
        local_names = self._catalog.list_all_sources()
        aliases = self._read_horizons_aliases()
        active_names: List[str] = []
        archived_names: List[str] = []
        represented_ids = set()
        represented_names = set()

        for name in local_names:
            target_id = aliases.get(name)
            status = self.horizons.availability_status(target_id) if target_id else None
            destination = archived_names if status == "archived" else active_names
            destination.append(name)
            represented_names.add(name.casefold())
            if target_id:
                represented_ids.add(target_id)

        for display_name, target_id in self.horizons.list_target_records():
            if target_id in represented_ids or display_name.casefold() in represented_names:
                continue
            if self.horizons.availability_status(target_id) == "active":
                active_names.append(display_name)
            else:
                archived_names.append(display_name)
            represented_ids.add(target_id)
            represented_names.add(display_name.casefold())

        return (
            sorted(active_names, key=str.casefold),
            sorted(archived_names, key=str.casefold),
        )

    def list_spacecrafts(self, group: Optional[str] = None) -> List[str]:
        """
        Merge the curated local names with the complete cached Horizons list.

        Local display names win when they map to the same Horizons ID.  This
        keeps familiar names such as ``Hope (EMM)`` while newly published JPL
        spacecraft appear automatically after a catalogue refresh.
        """
        self._load_kernels_once()
        active_names, archived_names = self._grouped_spacecrafts()
        normalized_group = str(group or "").strip().casefold()
        if normalized_group == SPACECRAFT_GROUP_ACTIVE.casefold():
            return active_names
        if normalized_group == SPACECRAFT_GROUP_ARCHIVED.casefold():
            return archived_names
        names = sorted(active_names + archived_names, key=str.casefold)
        if names:
            return names
        legacy_names = self._legacy_names()
        if legacy_names:
            return legacy_names
        return sorted(_DEFAULT_NAMES, key=str.casefold)

    def catalog_radec(self, name: str) -> Optional[Tuple[float, float]]:
        """Return catalog coordinates as ``(RA hours, DEC degrees)`` when available."""
        if not name:
            return None
        return self._catalog.resolve(name)

    def radec_at(self, name: str, when: datetime) -> Optional[Tuple[float, float]]:
        """Return a time-dependent Horizons position, with the local catalog as fallback."""
        coordinates = self.horizons.radec_at(name, when)
        return coordinates if coordinates is not None else self.catalog_radec(name)

    def cached_radec_at(self, name: str, when: datetime) -> Optional[Tuple[float, float]]:
        if self.horizons.target_id(name) is not None:
            return self.horizons.cached_radec_at(name, when)
        return self.catalog_radec(name)

    def last_error(self, name: str) -> Optional[str]:
        return self.horizons.last_error(name)

    def refresh_remote_if_due(self, force: bool = False) -> bool:
        return self.horizons.refresh_catalog_if_due(force=force)

    def data_status(self, name: Optional[str] = None):
        status = self.horizons.status(name)
        # The table requests catalogue freshness without selecting a target.
        use_horizons = self.horizons.target_id(name) is not None if name else status["count"] > 0
        count = len(self.list_spacecrafts())
        if use_horizons and status.get("updated_at") is not None:
            status["count"] = count
            return status
        txt = os.path.join(self.base_dir, "spacecrafts.txt")
        updated_at = os.path.getmtime(txt) if os.path.isfile(txt) else None
        return {
            "source": "Local spacecrafts.txt (position de secours)",
            "source_url": "",
            "updated_at": updated_at,
            "auto_update": False,
            "refresh_label": "aucune trajectoire Horizons associee",
            "count": count,
        }

    def resolve(self, name: str) -> Optional[int]:
        """Résout un nom en NAIF ID (retourne None si inconnu)."""
        if not name:
            return None
        with _SPICE_LOCK:
            self._load_kernels_once()
            try:
                return sp.bodn2c(name)
            except Exception:
                return None

    def position_earth_centered(self, target: str, et: float) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        """
        Retourne la position (x,y,z) km du target par rapport au centre de la Terre, cadre J2000.
        """
        with _SPICE_LOCK:
            self._load_kernels_once()
            try:
                # STATE of target relative to EARTH in J2000, no aberration correction
                state, _ = sp.spkezr(target, et, "J2000", "NONE", "EARTH")
                return float(state[0]), float(state[1]), float(state[2])
            except Exception as e:
                if self.logger:
                    self.logger.error(f"[Spacecraft] position error '{target}': {e}")
                return (None, None, None)

    def cached_spice_positions(self, target: str, utc_dates):
        """Read local SPICE vectors at the requested epochs, one short lock at a time."""
        with _SPICE_LOCK:
            self._load_kernels_once()
            if sp.ktotal("SPK") == 0:
                return [None] * len(utc_dates)
        positions = []
        for when in utc_dates:
            with _SPICE_LOCK:
                try:
                    et = sp.utc2et(when.strftime("%Y-%m-%dT%H:%M:%S.%f"))
                    state, _ = sp.spkezr(target, et, "J2000", "NONE", "EARTH")
                    positions.append(state[:3])
                except Exception:
                    positions.append(None)
        return positions

    def has_spice_kernels(self) -> bool:
        """Report whether the shared SPICE pool has any local SPK data loaded."""
        with _SPICE_LOCK:
            self._load_kernels_once()
            return sp.ktotal("SPK") > 0

    def cached_spice_site_positions(
        self, target: str, utc_dates: Sequence[datetime], offsets_km: Sequence[Sequence[float]],
    ) -> list[SitePosition | None]:
        """Return topocentric astrometric J2000-km vectors, one per receiving epoch."""
        if len(utc_dates) != len(offsets_km):
            raise ValueError("Every spacecraft epoch requires a matching Earth-centered site offset.")
        target_id = self.horizons.target_id(target) or str(target).strip()
        if len(utc_dates) == 0 or not target_id or not self.has_spice_kernels():
            return [None] * len(utc_dates)

        positions: list[SitePosition | None] = []
        for when, offset in zip(utc_dates, offsets_km):
            et = _spice_ephemeris_seconds(when)
            if et is None:
                positions.append(None)
                continue
            with _SPICE_LOCK:
                positions.append(spice_site_position(sp.spkcpo, target_id, et, offset))
        return positions

    def cached_spice_site_occultation(
        self, target: str, utc: datetime, offset_km: Sequence[float],
    ) -> SpacecraftVisibility | None:
        """Check a known primary with local kernels for this receiving site and epoch."""
        et = _spice_ephemeris_seconds(utc)
        target_name = self.horizons.target_id(target) or str(target).strip()
        if et is None or not target_name:
            return None
        with _SPICE_LOCK:
            self._load_kernels_once()
            if sp.ktotal("SPK") == 0:
                return None
            try:
                target_id = str(sp.bods2c(target_name))
            except SpiceyError:
                return None
            body = primary_occulting_body(target_id)
            if body is None:
                return None
            return spice_site_occultation(
                sp.spkcpo, target_id, body, et=et, observed_at=utc,
                observer="configured site", site_offset_km=offset_km,
            )

    def cached_spice_site_range_rate(
        self, target: str, utc: datetime, site_position_km: Sequence[float], site_velocity_km_s: Sequence[float],
    ) -> SpacecraftRangeRate | None:
        """Use the retarded spacecraft sightline and the site state in inertial J2000."""
        et = _spice_ephemeris_seconds(utc)
        target_name = self.horizons.target_id(target) or target.strip()
        if et is None or not target_name or not self.has_spice_kernels():
            return None
        site_state = (*site_position_km, *site_velocity_km_s)
        with _SPICE_LOCK:
            try:
                state, light_time = sp.spkcvo(target_name, et, "J2000", "OBSERVER", "CN", site_state, et, "EARTH", "J2000")
            except SpiceyError:
                return None
            total = projected_range_rate(state[:3], state[3:])
            if total is None:
                return None

            try:
                primary = primary_occulting_body(sp.bods2c(target_name))
                if primary is None:
                    return SpacecraftRangeRate(total)
                emission = et - light_time
                planet, _ = sp.spkezr(primary.id, emission, "J2000", "NONE", "0")
                relative, _ = sp.spkezr(target_name, emission, "J2000", "NONE", primary.id)
                earth, _ = sp.spkezr("EARTH", et, "J2000", "NONE", "0")
            except SpiceyError:
                return SpacecraftRangeRate(total)

        # Both emitted velocity terms use dt_emit/dt_receive and the probe's sightline.
        emission_rate = 1.0 - total / LIGHT_SPEED_KM_S
        planet_velocity = planet[3:] * emission_rate - earth[3:] - site_velocity_km_s
        spacecraft_velocity = relative[3:] * emission_rate
        planet_rate = projected_range_rate(state[:3], planet_velocity)
        spacecraft_rate = projected_range_rate(state[:3], spacecraft_velocity)
        if (planet_rate is None or spacecraft_rate is None
                or not math.isclose(planet_rate + spacecraft_rate, total, abs_tol=1e-3)):
            return SpacecraftRangeRate(total, primary.name)
        return SpacecraftRangeRate(total, primary.name, planet_rate, spacecraft_rate)

    def position_earth_centered_at(self, target: str, when: datetime):
        """Resolve a UTC instant and position using the common SPICE lock."""
        with _SPICE_LOCK:
            self._load_kernels_once()
            et = sp.utc2et(when.strftime("%Y-%m-%dT%H:%M:%S"))
            return self.position_earth_centered(target, et)
