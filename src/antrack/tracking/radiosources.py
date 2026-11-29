# tracking/radiosources.py
import csv
import io
import os
import re
import ssl
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.request import urlopen

try:
    import certifi
except Exception:  # pragma: no cover - certifi is normally installed with skyfield
    certifi = None


ATNF_PACKAGE_URL = "https://www.atnf.csiro.au/research/pulsar/psrcat/downloads/psrcat_pkg.tar.gz"
ATNF_SOURCE_URL = "https://www.atnf.csiro.au/research/pulsar/psrcat/"
NRAO_CALIBRATOR_URL = "https://science.nrao.edu/facilities/vla/docs/observing/callist"

def _ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)

def _norm(s: str) -> str:
    return (s or "").strip()

def _norm_key(s: str) -> str:
    return (s or "").strip().upper()

_HMS_RE = re.compile(r'^\s*(\d+)[h:\s](\d+)[m:\s]([\d\.]+)s?\s*$', re.IGNORECASE)
_DMS_RE = re.compile(r'^\s*([+\-]?\d+)[°:\s](\d+)[\'\s]([\d\.]+)"?\s*$')

def hms_to_hours(s: str) -> Optional[float]:
    s = _norm(s)
    if not s:
        return None
    m = _HMS_RE.match(s.replace('::', ':'))
    if not m:
        # tente HH:MM:SS.S
        try:
            parts = [float(p) for p in re.split(r'[:\s]+', s) if p!='']
            if len(parts) >= 3:
                h, m_, sec = parts[:3]
                return float(h) + float(m_) / 60.0 + float(sec) / 3600.0
        except Exception:
            return None
        return None
    h, m_, sec = m.groups()
    return float(h) + float(m_) / 60.0 + float(sec) / 3600.0

def dms_to_deg(s: str) -> Optional[float]:
    s = _norm(s)
    if not s:
        return None
    m = _DMS_RE.match(s.replace('::', ':'))
    if not m:
        # tente ±DD:MM:SS.S
        try:
            parts = [p for p in re.split(r'[:\s]+', s) if p!='']
            if len(parts) >= 3:
                sign = -1.0 if parts[0].strip().startswith('-') else 1.0
                d = abs(float(parts[0])); m_ = float(parts[1]); sec = float(parts[2])
                return sign * (d + m_/60.0 + sec/3600.0)
        except Exception:
            return None
        return None
    d, m_, sec = m.groups()
    sign = -1.0 if str(d).strip().startswith('-') else 1.0
    d = abs(float(d))
    return sign * (d + float(m_) / 60.0 + float(sec) / 3600.0)

def to_float(v) -> Optional[float]:
    try:
        return float(v)
    except Exception:
        return None

class RaDecCatalog:
    """
    Charge des catalogues CSV contenant des noms et des coordonnees RA/DEC.
    Fournit :
      - list_groups() -> groupes derives des noms de fichiers
      - list_sources(group) -> [ '3C 273', '3C 286', ... ]
      - resolve(name) -> (ra_hours, dec_deg) en cherchant dans tous les groupes
    """
    def __init__(self, base_dir: str, logger=None, extensions=(".csv",), log_name="RA/DEC"):
        self.base_dir = os.path.abspath(os.path.expanduser(base_dir))
        _ensure_dir(self.base_dir)
        self.logger = logger
        self.extensions = tuple(str(ext).lower() for ext in extensions)
        self.log_name = str(log_name)
        self._by_group: Dict[str, Dict[str, Tuple[str, float, float]]] = {}
        self._loaded = False

    def _detect_cols(self, headers: List[str]) -> Dict[str, Optional[int]]:
        h = [c.strip().lower() for c in headers]
        def idx(*cands):
            for c in cands:
                if c.lower() in h:
                    return h.index(c.lower())
            return None
        return {
            'name': idx('name','object','source'),
            'ra_hms': idx('ra_hms','ra'),
            'ra_deg': idx('ra_deg','radeg','ra_deg_deg'),
            'ra_hours': idx('ra_hours','rah'),
            'dec_dms': idx('dec_dms','dec'),
            'dec_deg': idx('dec_deg','decdeg','dec_deg_deg'),
        }

    def _parse_row(self, row: List[str], cols: Dict[str, Optional[int]]) -> Optional[Tuple[str, float, float]]:
        try:
            name = _norm(row[cols['name']]) if cols['name'] is not None else None
            if not name:
                return None

            ra_h = None
            dec_d = None

            if cols['ra_hours'] is not None:
                ra_h = to_float(row[cols['ra_hours']])
            if ra_h is None and cols['ra_deg'] is not None:
                ra_deg = to_float(row[cols['ra_deg']])
                if ra_deg is not None:
                    ra_h = ra_deg / 15.0
            if ra_h is None and cols['ra_hms'] is not None:
                ra_h = hms_to_hours(row[cols['ra_hms']])

            if cols['dec_deg'] is not None:
                dec_d = to_float(row[cols['dec_deg']])
            if dec_d is None and cols['dec_dms'] is not None:
                dec_d = dms_to_deg(row[cols['dec_dms']])

            if ra_h is None or dec_d is None:
                return None
            return name, float(ra_h), float(dec_d)
        except Exception:
            return None

    def _load_once(self):
        if self._loaded:
            return
        files = [f for f in os.listdir(self.base_dir) if f.lower().endswith(self.extensions)]
        if not files and self.logger:
            self.logger.warning(f"[{self.log_name}] aucun catalogue trouve dans {self.base_dir}")
        for fname in files:
            group = os.path.splitext(fname)[0]
            path = os.path.join(self.base_dir, fname)
            table: Dict[str, Tuple[str, float, float]] = {}
            try:
                with open(path, 'r', newline='', encoding='utf-8-sig') as f:
                    reader = csv.reader(f)
                    headers = next(reader, None)
                    if not headers:
                        continue
                    cols = self._detect_cols(headers)
                    for row in reader:
                        rec = self._parse_row(row, cols)
                        if not rec:
                            continue
                        name, ra_h, dec_d = rec
                        table[_norm_key(name)] = (name, ra_h, dec_d)
                self._by_group[group] = table
                if self.logger:
                    self.logger.info(f"[{self.log_name}] loaded {len(table)} sources from {fname}")
            except Exception as e:
                if self.logger:
                    self.logger.error(f"[{self.log_name}] load failed for {fname}: {e}")
        self._loaded = True

    # -------- API UI --------
    def refresh(self, force: bool = False):
        if force:
            self._loaded = False
            self._by_group.clear()
        self._load_once()

    def list_groups(self) -> List[str]:
        self._load_once()
        return sorted(self._by_group.keys())

    def group_path(self, group: str) -> Optional[Path]:
        self._load_once()
        requested = str(group or "").strip().casefold()
        for filename in os.listdir(self.base_dir):
            path = Path(self.base_dir) / filename
            if path.is_file() and path.suffix.lower() in self.extensions and path.stem.casefold() == requested:
                return path
        return None

    def list_sources(self, group: Optional[str]) -> List[str]:
        self._load_once()
        if not group or group not in self._by_group:
            return []
        names = [record[0] for record in self._by_group[group].values()]
        return sorted(names, key=str.casefold)

    def list_all_sources(self) -> List[str]:
        """Return display names from every group, deduplicated case-insensitively."""
        self._load_once()
        names: Dict[str, str] = {}
        for table in self._by_group.values():
            for display_name, _, _ in table.values():
                names.setdefault(_norm_key(display_name), display_name)
        return sorted(names.values(), key=str.casefold)

    def resolve(self, name: str) -> Optional[Tuple[float, float]]:
        """Cherche par nom (insensible à la casse) dans tous les groupes."""
        self._load_once()
        key = _norm_key(name)
        for table in self._by_group.values():
            if key in table:
                _, ra_h, dec_d = table[key]
                return ra_h, dec_d
        return None


class RadioSourceCatalog(RaDecCatalog):
    """RA/DEC catalog collection used by the Radio Source target type."""

    MIN_ATNF_ROWS = 1000

    def __init__(
        self,
        base_dir: str,
        logger=None,
        atnf_refresh_days: float = 7.0,
        download_timeout_s: float = 60.0,
    ):
        super().__init__(base_dir, logger=logger, extensions=(".csv",), log_name="RadioSource")
        self.atnf_refresh_days = max(0.25, float(atnf_refresh_days))
        self.download_timeout_s = max(1.0, float(download_timeout_s))

    @staticmethod
    def _parse_psrcat_database(text: str) -> List[Tuple[str, str, str]]:
        rows: List[Tuple[str, str, str]] = []
        record: Dict[str, str] = {}

        def complete_sexagesimal(value: Optional[str]) -> Optional[str]:
            if not value:
                return value
            parts = value.split(":")
            if len(parts) == 1:
                return f"{value}:00:00"
            if len(parts) == 2:
                return f"{value}:00"
            return value

        def flush() -> None:
            name = record.get("PSRJ") or record.get("PSRB") or record.get("NAME")
            ra = complete_sexagesimal(record.get("RAJ"))
            dec = complete_sexagesimal(record.get("DECJ"))
            if name and ra and dec:
                rows.append((name, ra, dec))
            record.clear()

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("@"):
                flush()
                continue
            fields = line.split()
            if len(fields) >= 2:
                record[fields[0].upper()] = fields[1]
        flush()
        return rows

    @staticmethod
    def _atomic_write_catalog(path: Path, rows: List[Tuple[str, str, str]]) -> None:
        fd, temp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".download", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["Name", "RA_hms", "Dec_dms"])
                writer.writerows(rows)
                handle.flush()
            os.replace(temp_name, path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def refresh_remote_if_due(self, force: bool = False) -> bool:
        destination = Path(self.base_dir) / "Pulsars_atnf.csv"
        if destination.exists() and not force:
            modified = datetime.fromtimestamp(destination.stat().st_mtime, tz=timezone.utc)
            age_days = (datetime.now(timezone.utc) - modified).total_seconds() / 86400.0
            if age_days < self.atnf_refresh_days:
                return False
        try:
            context = ssl.create_default_context(cafile=certifi.where()) if certifi is not None else None
            with urlopen(ATNF_PACKAGE_URL, timeout=self.download_timeout_s, context=context) as response:
                payload = response.read()
            with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
                member = next((item for item in archive.getmembers() if item.name.endswith("psrcat.db")), None)
                if member is None:
                    raise ValueError("psrcat.db is missing from the ATNF package")
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise ValueError("psrcat.db could not be extracted")
                rows = self._parse_psrcat_database(extracted.read().decode("utf-8", errors="replace"))
            if len(rows) < self.MIN_ATNF_ROWS:
                raise ValueError(
                    f"ATNF package contains only {len(rows)} usable pulsars "
                    f"(minimum expected: {self.MIN_ATNF_ROWS})"
                )
            self._atomic_write_catalog(destination, rows)
            self.refresh(force=True)
            if self.logger:
                self.logger.info(f"[RadioSource] ATNF pulsar catalog updated ({len(rows)} sources)")
            return True
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[RadioSource] ATNF update failed: {exc}")
            return False

    def data_status(self, group: Optional[str]) -> Dict[str, object]:
        group = str(group or "").strip()
        path = self.group_path(group)
        updated_at = path.stat().st_mtime if path is not None and path.exists() else None
        count = len(self.list_sources(group)) if group else 0
        if group.casefold() == "pulsars_atnf":
            return {
                "source": "ATNF Pulsar Catalogue (CSIRO)",
                "source_url": ATNF_SOURCE_URL,
                "updated_at": updated_at,
                "auto_update": True,
                "refresh_label": f"tous les {self.atnf_refresh_days:g} jours",
                "count": count,
            }
        return {
            "source": "Catalogue local de calibrateurs (NRAO reference)",
            "source_url": NRAO_CALIBRATOR_URL,
            "updated_at": updated_at,
            "auto_update": False,
            "refresh_label": "statique / selection validee manuellement",
            "count": count,
        }
