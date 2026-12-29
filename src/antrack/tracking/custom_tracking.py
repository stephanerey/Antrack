"""Position sources shared by the target table, live tracking and pass previews."""

from __future__ import annotations

from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from threading import Lock

import numpy as np
from skyfield.api import Star
from skyfield.constants import AU_KM, C_AUDAY
from skyfield.positionlib import ICRF
from skyfield.relativity import add_aberration

from antrack.tracking.custom_ephemeris import CsvEphemerisCache
from antrack.tracking.custom_objects import CustomObject, CustomObjectStore, store_path
from antrack.tracking.doppler import doppler_payload
from antrack.tracking.tracking import convert_float_to_hms, decimal_degrees_to_dms


# The CNSA announced departure in April 2027. Do not silently keep pointing at
# the asteroid once the proximity phase is expected to end.
KAMO = CustomObject(
    "Kamoʻoalewa (469219 · 2016 HO3)", "Solar System", "horizons",
    uid="3c042441-3162-4d35-9bf5-f253e0c30ebd", target_id="469219;",
    description="JPL Horizons · asteroid 469219 (2016 HO3)",
)
TIANWEN = CustomObject(
    "Tianwen-2 (via Kamoʻoalewa)", "Spacecraft", "horizons",
    uid="b41dffe1-125b-4955-875b-8eb52571ccd5", target_id="469219;",
    approximate=True, expires_utc="2027-04-01T00:00:00Z",
    description="Pointing and Doppler use asteroid 469219, not the probe. Review before April 2027.",
)
BUILTINS = {obj.query: obj for obj in (KAMO, TIANWEN)}
SOURCES = {
    "azel": "Fixed Az/El", "radec": "Fixed RA/Dec · ICRS", "horizons": "JPL Horizons",
    "norad": "TLE · NORAD", "csv": "CSV ephemeris",
}


def source_label(obj: CustomObject) -> str:
    label = SOURCES[obj.source]
    if obj.target_id:
        label += f" · {obj.target_id}"
    if obj.source in {"horizons", "csv"} and not obj.automatic_update:
        label += " · manual"
    return f"Approximate · {label}" if obj.approximate else label


def lookup(service, query: str) -> CustomObject | None:
    targets = getattr(service, "custom_targets", None)
    return targets.get(query) if targets is not None and query.startswith("user:") else None


def _missing(message: str) -> dict:
    return {"az": None, "el": None, "el_now_deg": None, "data_error": message}


class CustomTargets:
    """A profile overlay. Source IDs never replace the stable keys used by favorites."""

    def __init__(self, profile: Path, repo):
        self.repo = repo
        path = store_path(profile)
        self.csv = CsvEphemerisCache(path.with_suffix(".cache"))
        self._pending = set()
        self._lock = Lock()
        self.load_error = ""
        try:
            self.store = CustomObjectStore(path)
            if any(self.store.get(query) for query in BUILTINS):
                raise ValueError(f"Reserved object identifier in {path}")
        except (ValueError, OSError) as exc:
            self.load_error = str(exc)
            self.store = None
        self.sync()

    def sync(self):
        if self.repo is not None:
            self.repo.horizons.set_user_targets({
                obj.query: obj.target_id for obj in self.all() if obj.source == "horizons"
            })

    def map_labels(self, when):
        """Only automatic Horizons targets supply the 3-D vectors used by the solar map."""
        return {
            obj.query: f"{obj.name} · {'≈ ' if obj.approximate else ''}JPL {obj.target_id}"
            for obj in self.all()
            if obj.category in ("Solar System", "Spacecraft") and obj.source == "horizons"
            and obj.automatic_update and not obj.expired(when)
        }

    def map_query(self, name, when):
        labels = self.map_labels(when if when.tzinfo else when.replace(tzinfo=UTC))
        return next((query for query, label in labels.items() if label == name), name)

    def all(self):
        return (*BUILTINS.values(), *(self.store.all() if self.store else ()))

    def get(self, query):
        return BUILTINS.get(query) or (self.store.get(query) if self.store else None)

    def warm(self, service, obj):
        if not obj.automatic_update or obj.expired(datetime.now(UTC)):
            return
        if obj.source == "horizons":
            service.queue_spacecraft_refresh([obj.query])
        elif obj.source == "csv" and self.csv.due(obj):
            with self._lock:
                if obj in self._pending:
                    return
                self._pending.add(obj)
            try:
                service.thread_manager.submit_task(self._refresh, obj)
            except RuntimeError:
                with self._lock:
                    self._pending.discard(obj)

    def _refresh(self, obj):
        try:
            self.csv.refresh(obj)
        except (OSError, ValueError):
            # The cache exposes the error to the next pose, retaining valid coverage.
            pass
        finally:
            with self._lock:
                self._pending.discard(obj)

    def check(self, service, obj: CustomObject) -> str:
        """Explicit dialog action on a worker; never change the selected target."""
        obj.validate()
        if obj.source == "horizons":
            if self.repo is None:
                raise ValueError("Horizons is unavailable.")
            client = self.repo.horizons
            name = client.check_target(obj.target_id)
            if not obj.automatic_update:
                client.refresh_target(obj.target_id)
            return name + " · current coverage verified"
        if obj.source == "norad":
            satellite = service.cached_satellite(obj.target_id)
            if satellite is None:
                raise ValueError("NORAD ID missing. Enable its TLE group in Settings and refresh the catalog.")
            return f"{satellite.name} · NORAD {obj.target_id}"
        if obj.source == "csv":
            table = self.csv.refresh(obj, force=True)
            return f"{len(table.epochs)} samples · {table.start:%Y-%m-%d %H:%M} – {table.end:%Y-%m-%d %H:%M} UTC"
        if not getattr(service.observer, "configured", True):
            raise ValueError("Set the observing site to preview coordinates.")
        pose = self.pose(service, obj, service.observer.timescale.now())
        if pose.get("data_error"):
            raise ValueError(pose["data_error"])
        return f"Current pointing · AZ {pose['az']:.3f}°   EL {pose['el']:+.3f}°"

    def pose(self, service, obj, t):
        when = t.utc_datetime()
        label = source_label(obj)
        if obj.expired(when):
            pose = _missing("Expired ephemeris · review the validity date")
            label = "Expired ephemeris"
        else:
            try:
                pose = self._position(service, obj, t, when)
            except (ValueError, OSError, ArithmeticError) as exc:
                pose = _missing(str(exc))
        if not all(isinstance(pose.get(k), (int, float)) and isfinite(pose[k]) for k in ("az", "el")):
            pose = _missing(pose.get("data_error") or "No valid position at this time")
        if obj.source == "csv" and (error := self.csv.error(obj)):
            pose["source_warning"] = error
            if not pose.get("data_error"):
                label += " · cached"
        pose.setdefault("doppler", doppler_payload(when, reason="catalog_has_no_velocity"))
        details = "\n".join(filter(None, (obj.description, pose.get("source_description"))))
        pose.update(custom_source=obj.source, ephemeris_source=label, approximate=obj.approximate,
                    source_description=details, expires_utc=obj.expires_utc)
        return pose

    def _position(self, service, obj, t, when):
        if obj.source == "azel":
            return {"az": obj.az_deg, "el": obj.el_deg, "el_now_deg": obj.el_deg}
        if obj.source == "norad":
            pose = service._compute_payload("Artificial Satellite", obj.target_id, t)
            return pose if pose["az"] is not None else _missing(f"No cached TLE for NORAD {obj.target_id}")
        if obj.source == "horizons":
            precise = service._precise_spacecraft_payload(obj.query, t)
            if "az" in precise:
                return precise
            cache = getattr(service, "_live_range_rate_cache", None)
            sample = cache.sample_at(obj.query, when) if cache else None
            if sample is not None:
                return {
                    "az": sample.az_deg, "el": sample.el_deg, "el_now_deg": sample.el_deg,
                    "dist_au": sample.distance_au, "dist_km": sample.distance_au * AU_KM,
                    "distance_reference": "topocentric", "ra_hms": convert_float_to_hms(sample.ra_hours),
                    "dec_dms": decimal_degrees_to_dms(sample.dec_deg),
                }
            coords = self.repo.horizons.cached_radec_at(obj.query, when) if self.repo else None
            distance = service._spacecraft_horizons_range_au(obj.query, t)
            if coords is None or distance is None:
                return _missing("No current Horizons ephemeris")
            vector = _unit_vector(np.deg2rad(15 * coords[0]), np.deg2rad(coords[1])) * distance
            apparent = observer_vector(service, t, vector)
            direction = ICRF(apparent, t=t, center=service.observer.topocentric)
            el, az, _ = direction.altaz()
            ra, dec, dist = direction.radec()
            return {"az": float(az.degrees), "el": float(el.degrees), "el_now_deg": float(el.degrees),
                    "dist_au": float(dist.au), "dist_km": float(dist.km), "distance_reference": "topocentric",
                    "ra_hms": convert_float_to_hms(ra.hours), "dec_dms": decimal_degrees_to_dms(dec.degrees),
                    "source_description": "Interpolated Horizons range and direction, corrected for this station."}
        if obj.source == "csv":
            table = self.csv.get(obj)
            coords = table.at(when) if table else None
            if coords is None:
                return _missing(self.csv.error(obj) or "Outside CSV coverage")
        else:
            coords = obj.ra_hours, obj.dec_deg
        az, el = _direction(service, t, *coords, apparent=obj.source == "csv")
        return {"az": float(az), "el": float(el), "el_now_deg": float(el),
                "ra_hms": convert_float_to_hms(coords[0]), "dec_dms": decimal_degrees_to_dms(coords[1]),
                "dec_degrees": coords[1]}

    def series(self, service, obj, times, *, forecast=False):
        dates = np.atleast_1d(times.utc_datetime())
        n = len(dates)
        if obj.source == "azel":
            az, el = [obj.az_deg] * n, [obj.el_deg] * n
        elif obj.source == "norad":
            az, el = service._az_el_series("Artificial Satellite", obj.target_id, times)
        elif obj.source == "horizons":
            az, el = service.cached_spacecraft_az_el(obj.query, times, forecast=forecast, pass_search=True)
        elif obj.source == "radec":
            az, el = _direction(service, times, obj.ra_hours, obj.dec_deg, apparent=False)
        else:
            table = self.csv.get(obj)
            if not table:
                return [None] * n, [None] * n
            ra, dec = np.array([table.at(dt) or (np.nan, np.nan) for dt in dates]).T
            az, el = _direction(service, times, ra, dec, apparent=True)
        az, el = list(np.atleast_1d(az)), list(np.atleast_1d(el))
        if obj.expires_utc:
            expiry = datetime.fromisoformat(obj.expires_utc)
            for i, dt in enumerate(dates):
                if dt >= expiry:
                    az[i] = el[i] = None
        return az, el


def observer_vector(service, times, vector_au):
    """Translate a light-time corrected Earth-center vector to the receiving station."""
    relative = vector_au - service.observer.topocentric.at(times).position.au
    vantage = service._vantage()
    if vantage is None:
        raise ValueError("No observing site or planetary ephemeris")
    add_aberration(relative, vantage.at(times).velocity.au_per_d, np.linalg.norm(relative, axis=0) / C_AUDAY)
    return relative


def _unit_vector(ra, dec):
    return np.array([np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec)])


def _direction(service, times, ra_hours, dec_deg, *, apparent):
    if apparent:
        # CSV directions already describe the observer's apparent line of sight,
        # expressed along ICRF axes. Do not apply aberration a second time.
        ra, dec = np.deg2rad(ra_hours * 15), np.deg2rad(dec_deg)
        vector = _unit_vector(ra, dec)
        direction = ICRF(vector, t=times, center=service.observer.topocentric)
    else:
        vantage = service._vantage()
        if vantage is None:
            raise ValueError("No observing site or planetary ephemeris")
        direction = vantage.at(times).observe(Star(ra_hours=ra_hours, dec_degrees=dec_deg)).apparent()
    el, az, _ = direction.altaz()
    return az.degrees, el.degrees
