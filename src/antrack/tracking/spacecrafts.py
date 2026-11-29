# tracking/spacecrafts.py
import csv
import os
from datetime import datetime
from typing import List, Optional, Tuple

import spiceypy as sp

from antrack.tracking.horizons import HorizonsSpacecraftClient
from antrack.tracking.radiosources import RaDecCatalog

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

    def last_error(self, name: str) -> Optional[str]:
        return self.horizons.last_error(name)

    def refresh_remote_if_due(self, force: bool = False) -> bool:
        return self.horizons.refresh_catalog_if_due(force=force)

    def data_status(self, name: Optional[str] = None):
        status = self.horizons.status(name)
        status["count"] = len(self.list_spacecrafts())
        if self.horizons.target_id(name) is not None and status.get("updated_at") is not None:
            return status
        txt = os.path.join(self.base_dir, "spacecrafts.txt")
        updated_at = os.path.getmtime(txt) if os.path.isfile(txt) else None
        return {
            "source": "Local spacecrafts.txt (position de secours)",
            "source_url": "",
            "updated_at": updated_at,
            "auto_update": False,
            "refresh_label": "aucune trajectoire Horizons associee",
            "count": len(self.list_spacecrafts()),
        }

    def resolve(self, name: str) -> Optional[int]:
        """Résout un nom en NAIF ID (retourne None si inconnu)."""
        if not name:
            return None
        self._load_kernels_once()
        try:
            return sp.bodn2c(name)
        except Exception:
            return None

    def position_earth_centered(self, target: str, et: float) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        """
        Retourne la position (x,y,z) km du target par rapport au centre de la Terre, cadre J2000.
        """
        self._load_kernels_once()
        try:
            # STATE of target relative to EARTH in J2000, no aberration correction
            state, _ = sp.spkezr(target, et, "J2000", "NONE", "EARTH")
            return float(state[0]), float(state[1]), float(state[2])
        except Exception as e:
            if self.logger:
                self.logger.error(f"[Spacecraft] position error '{target}': {e}")
            return (None, None, None)
