# tracking/satellites.py
import io
import os
import re
import threading
import ssl
import tempfile
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Iterable, List, Tuple
from urllib.request import urlopen

from skyfield.api import Loader, EarthSatellite
from skyfield.iokit import parse_tle_file
try:
    import certifi
except Exception:  # pragma: no cover - certifi is normally provided with skyfield
    certifi = None

DEFAULT_GROUPS = ["stations", "active", "amateur", "weather"]
DEFAULT_TLE_REFRESH_HOURS = 6.0
DEFAULT_TLE_DOWNLOAD_TIMEOUT_S = 8.0
CELESTRAK_URL_TMPL = "https://celestrak.org/NORAD/elements/gp.php?GROUP={grp}&FORMAT=TLE"
_RETRY_DELAY = timedelta(hours=1)


def effective_tle_groups(groups: Iterable[str] | None) -> list[str]:
    """Resolve an ordered group selection, including the historical implicit defaults."""
    return list(groups or DEFAULT_GROUPS) or list(DEFAULT_GROUPS)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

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
        refresh_hours: float = DEFAULT_TLE_REFRESH_HOURS,
        download_timeout_s: float = DEFAULT_TLE_DOWNLOAD_TIMEOUT_S,
        logger=None
    ):
        self.tle_dir = os.path.abspath(os.path.expanduser(tle_dir))
        _ensure_dir(self.tle_dir)
        self.loader = Loader(self.tle_dir)
        self.groups = effective_tle_groups(groups)
        self.refresh_delta = timedelta(hours=float(refresh_hours))
        self.download_timeout_s = max(1.0, float(download_timeout_s))
        self.logger = logger

        self.by_name: Dict[str, EarthSatellite] = {}
        self.by_norad: Dict[int, EarthSatellite] = {}
        self.by_group: Dict[str, List[EarthSatellite]] = {}
        self._next_refresh = datetime.min
        self._last_success: dict[str, datetime] = {}
        self._retry_after: dict[str, datetime] = {}
        self._loaded_files: dict[str, int] = {}
        self._lock = threading.Lock()
        self._disk_cache_lock = threading.Lock()
        self._disk_indexes = {}

    # ----- config -----
    def set_groups(self, groups: Iterable[str]):
        self.configure(groups)

    def configure(self, groups: Iterable[str] | None, *, refresh_hours=None, download_timeout_s=None) -> None:
        selected = effective_tle_groups(groups)
        with self._lock:
            delta = self.refresh_delta if refresh_hours is None else timedelta(hours=float(refresh_hours))
            if download_timeout_s is not None:
                self.download_timeout_s = max(1.0, float(download_timeout_s))
            if selected == self.groups and delta == self.refresh_delta:
                return
            added = set(selected) - set(self.groups)
            if selected != self.groups:
                self.groups = selected
                self._last_success = {group: at for group, at in self._last_success.items() if group in selected}
                self._retry_after = {group: at for group, at in self._retry_after.items() if group in selected}
                self._loaded_files = {group: at for group, at in self._loaded_files.items() if group in selected}
                self._publish_groups({group: self.by_group[group] for group in selected if group in self.by_group})
            self.refresh_delta = delta
            self._next_refresh = (datetime.min if added or not self.by_group
                                  else min(self._group_deadline(group) for group in selected))

    def _cache_path(self, group: str) -> Path:
        return Path(self.tle_dir) / f"celestrak_{group}.tle"

    def _cached_mtime(self, group: str) -> int | None:
        try:
            return self._cache_path(group).stat().st_mtime_ns
        except OSError:
            return None

    def _group_deadline(self, group: str, mtime: int | None = None) -> datetime:
        if mtime is None:
            mtime = self._cached_mtime(group)
        source = (datetime.fromtimestamp(mtime / 1e9, tz=timezone.utc).replace(tzinfo=None)
                  if mtime is not None else self._last_success.get(group))
        due = source + self.refresh_delta if source is not None else datetime.min
        return max(due, self._retry_after.get(group, datetime.min))

    def _publish_groups(self, groups: dict[str, list[EarthSatellite]]) -> None:
        by_name = {}
        by_norad = {}
        for satellites in groups.values():
            for satellite in satellites:
                by_name[_norm_name(satellite.name)] = satellite
                by_norad[int(satellite.model.satnum)] = satellite
        self.by_name, self.by_norad, self.by_group = by_name, by_norad, groups

    # ----- refresh & build indexes -----
    def refresh_if_due(self, force: bool = False):
        with self._lock:
            if not force and _utc_now() < self._next_refresh:
                return
            loaded = dict(self.by_group)
            for group in self.groups:
                before = self._cached_mtime(group)
                downloaded = False
                if force or _utc_now() >= self._group_deadline(group, before):
                    try:
                        url = CELESTRAK_URL_TMPL.format(grp=group.upper())
                        self._download_group(url, self._cache_path(group).name)
                        downloaded = True
                    except Exception as exc:
                        self._retry_after[group] = _utc_now() + _RETRY_DELAY
                        if self.logger:
                            self.logger.warning(f"[TLE] refresh failed for group={group}: {exc}")
                modified = self._cached_mtime(group)
                if modified is not None and (downloaded or modified != self._loaded_files.get(group)):
                    try:
                        satellites = self.loader.tle_file(self._cache_path(group).name, reload=False)
                        if not satellites:
                            raise ValueError("The TLE cache has no usable satellite elements.")
                    except Exception as exc:
                        self._retry_after[group] = _utc_now() + _RETRY_DELAY
                        if self.logger:
                            self.logger.warning(f"[TLE] cache could not be loaded for group={group}: {exc}")
                    else:
                        loaded[group] = satellites
                        self._loaded_files[group] = modified
                        if downloaded:
                            self._last_success[group] = _utc_now()
                            self._retry_after.pop(group, None)
            if loaded != self.by_group:
                self._publish_groups({group: loaded[group] for group in self.groups if group in loaded})
                if self.logger:
                    total = sum(len(group) for group in self.by_group.values())
                    self.logger.info(f"[TLE] loaded groups={list(self.by_group)} total={total} cached={len(self.by_name)}")
            self._next_refresh = min(self._group_deadline(group) for group in self.groups)

    def _download_group(self, url: str, filename: str) -> Path:
        destination = Path(self.loader.path_to(filename))
        context = None
        if certifi is not None:
            context = ssl.create_default_context(cafile=certifi.where())
        with urlopen(url, timeout=self.download_timeout_s, context=context) as response:
            payload = response.read()
        if next(parse_tle_file(io.BytesIO(payload)), None) is None:
            raise IOError(f"no usable satellite elements in TLE response from {url}")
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
