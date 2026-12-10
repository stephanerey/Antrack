# tracking/satellites.py
import os
import re
import threading
import ssl
import tempfile
from pathlib import Path
from datetime import datetime, timedelta
from typing import Dict, Optional, Iterable, List, Tuple
from urllib.request import urlopen

from skyfield.api import Loader, EarthSatellite
from skyfield.iokit import parse_tle_file
try:
    import certifi
except Exception:  # pragma: no cover - certifi is normally provided with skyfield
    certifi = None

DEFAULT_GROUPS = ["stations", "active", "amateur", "weather"]
CELESTRAK_URL_TMPL = "https://celestrak.org/NORAD/elements/gp.php?GROUP={grp}&FORMAT=TLE"

def _ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)

def _norm_name(name: str) -> str:
    return (name or "").strip().upper()

class TLERepository:
    """
    - Cache disque dans src/data/tle
    - Un fichier par groupe (filename unique)
    - Refresh périodique
    - Résolution par nom / NORAD
    - Listing par groupe
    """
    def __init__(
        self,
        tle_dir: str,
        groups: Optional[Iterable[str]] = None,
        refresh_hours: float = 6.0,
        download_timeout_s: float = 8.0,
        logger=None
    ):
        self.tle_dir = os.path.abspath(os.path.expanduser(tle_dir))
        _ensure_dir(self.tle_dir)
        self.loader = Loader(self.tle_dir)
        self.groups = list(groups or DEFAULT_GROUPS)
        self.refresh_delta = timedelta(hours=float(refresh_hours))
        self.download_timeout_s = max(1.0, float(download_timeout_s))
        self.logger = logger

        self.by_name: Dict[str, EarthSatellite] = {}
        self.by_norad: Dict[int, EarthSatellite] = {}
        self.by_group: Dict[str, List[EarthSatellite]] = {}  # ← NEW
        self._next_refresh = datetime.min
        self._lock = threading.Lock()
        self._disk_cache_lock = threading.Lock()
        self._disk_indexes = {}

    # ----- config -----
    def set_groups(self, groups: Iterable[str]):
        with self._lock:
            self.groups = list(groups)
            # force refresh on next call
            self._next_refresh = datetime.min

    # ----- refresh & build indexes -----
    def refresh_if_due(self, force: bool = False):
        with self._lock:
            if not force and datetime.utcnow() < self._next_refresh:
                return

            by_name: Dict[str, EarthSatellite] = {}
            by_norad: Dict[int, EarthSatellite] = {}
            by_group: Dict[str, List[EarthSatellite]] = {}
            total = 0
            any_loaded = False

            for grp in self.groups:
                url = CELESTRAK_URL_TMPL.format(grp=str(grp).upper())
                filename = f"celestrak_{grp}.tle"
                sats = None
                try:
                    self._download_group(url, filename)
                    sats = self.loader.tle_file(filename, reload=False)
                except Exception as e:
                    if self.logger:
                        self.logger.warning(f"[TLE] refresh failed for group={grp}: {e}")
                    try:
                        sats = self.loader.tle_file(filename, reload=False)
                        if self.logger:
                            self.logger.info(f"[TLE] fallback cache used for group={grp}")
                    except Exception as e2:
                        if self.logger:
                            self.logger.error(f"[TLE] fallback cache failed for group={grp}: {e2}")
                        sats = []

                total += len(sats)
                any_loaded = any_loaded or bool(sats)
                by_group[grp] = sats
                for s in sats:
                    try:
                        by_name[_norm_name(s.name)] = s
                    except Exception:
                        pass
                    try:
                        satnum = int(s.model.satnum)
                        by_norad[satnum] = s
                    except Exception:
                        pass

            if any_loaded:
                self.by_name = by_name
                self.by_norad = by_norad
                self.by_group = by_group
                self._next_refresh = datetime.utcnow() + self.refresh_delta
                if self.logger:
                    self.logger.info(f"[TLE] loaded groups={self.groups} total={total} cached={len(self.by_name)}")
            else:
                if self.logger:
                    self.logger.error("[TLE] refresh failed for all groups")
                self._next_refresh = datetime.utcnow() + timedelta(hours=1)

    def _download_group(self, url: str, filename: str) -> Path:
        destination = Path(self.loader.path_to(filename))
        context = None
        if certifi is not None:
            context = ssl.create_default_context(cafile=certifi.where())
        with urlopen(url, timeout=self.download_timeout_s, context=context) as response:
            payload = response.read()
        if not payload:
            raise IOError(f"empty TLE response from {url}")
        fd, temp_path = tempfile.mkstemp(
            prefix=f"{filename}.",
            suffix=".download",
            dir=str(destination.parent),
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
            os.replace(temp_path, destination)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
        return destination

    # ----- resolve -----
    def resolve(self, query: str) -> Optional[EarthSatellite]:
        self.refresh_if_due()
        return self._resolve_in_indexes(query, self.by_norad, self.by_name)

    @staticmethod
    def _resolve_in_indexes(query: str, by_norad, by_name) -> Optional[EarthSatellite]:
        if not query:
            return None

        # NORAD ?
        try:
            norad = int(str(query).strip())
            sat = by_norad.get(norad)
            if sat:
                return sat
        except Exception:
            pass

        q = _norm_name(query)

        # exact first
        sat = by_name.get(q)
        if sat:
            return sat

        # contains fallback
        pat = re.sub(r"\s+", " ", q)
        for name, sat in by_name.items():
            if pat in name:
                return sat

        return None

    def _file_indexes(self, group: str):
        """Read a cached TLE file directly without taking the refresh lock."""
        path = Path(self.tle_dir) / f"celestrak_{group}.tle"
        try:
            modified = path.stat().st_mtime_ns
        except OSError:
            return {}, {}
        with self._disk_cache_lock:
            previous = self._disk_indexes.get(group)
            if previous is not None and previous[0] == modified:
                return previous[1:]
            try:
                with path.open("rb") as handle:
                    satellites = list(parse_tle_file(handle))
            except (OSError, ValueError):
                return {}, {}
            by_norad = {int(satellite.model.satnum): satellite for satellite in satellites}
            by_name = {_norm_name(satellite.name): satellite for satellite in satellites}
            self._disk_indexes[group] = (modified, by_norad, by_name)
            return by_norad, by_name

    def resolve_cached(self, query: str) -> Optional[EarthSatellite]:
        satellite = self._resolve_in_indexes(query, self.by_norad, self.by_name)
        if satellite is not None:
            return satellite
        for group in self.groups:
            if group not in self.by_group:
                satellite = self._resolve_in_indexes(query, *self._file_indexes(group))
                if satellite is not None:
                    return satellite
        return None

    # ----- listing -----
    def list_groups(self, *, cached_only: bool = False) -> List[str]:
        if cached_only:
            return list(self.groups)
        self.refresh_if_due()
        # ne retourne que les groupes réellement chargés
        return list(self.by_group.keys())

    def list_satellites(
        self,
        group: Optional[str] = None,
        sort_by: str = "name",
        *,
        cached_only: bool = False,
    ) -> List[Tuple[str, int]]:
        """
        Retourne [(name, norad), ...] pour un groupe donné, ou toute la base si group=None.
        """
        if not cached_only:
            self.refresh_if_due()
        sats: List[EarthSatellite] = []
        if group:
            if group in self.by_group:
                sats = self.by_group[group]
            elif cached_only and group in self.groups:
                sats = list(self._file_indexes(group)[0].values())
        else:
            # concat de tous les groupes (peut dupliquer des objets identiques selon flux → on déduplique par NORAD)
            seen = set()
            for glist in self.by_group.values():
                for s in glist:
                    try:
                        sid = int(s.model.satnum)
                        if sid in seen:
                            continue
                        seen.add(sid)
                        sats.append(s)
                    except Exception:
                        sats.append(s)

        rows: List[Tuple[str, int]] = []
        for s in sats:
            try:
                rows.append((s.name, int(s.model.satnum)))
            except Exception:
                rows.append((s.name, -1))

        if sort_by == "name":
            rows.sort(key=lambda x: _norm_name(x[0]))
        elif sort_by == "norad":
            rows.sort(key=lambda x: (x[1] if x[1] >= 0 else 9_999_999))
        return rows

    def data_status(self, group: Optional[str]) -> Dict[str, object]:
        group_name = str(group or "").strip()
        path = Path(self.loader.path_to(f"celestrak_{group_name}.tle")) if group_name else None
        updated_at = path.stat().st_mtime if path is not None and path.exists() else None
        return {
            "source": f"CelesTrak GP/TLE ({group_name or 'all'})",
            "source_url": CELESTRAK_URL_TMPL.format(grp=group_name.upper()) if group_name else "https://celestrak.org/NORAD/elements/",
            "updated_at": updated_at,
            "auto_update": True,
            "refresh_label": f"toutes les {self.refresh_delta.total_seconds() / 3600.0:g} h",
            "count": len(self.by_group.get(group_name, [])) if group_name else len(self.by_name),
        }
