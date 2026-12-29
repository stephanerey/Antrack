import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
from skyfield.api import Angle, Loader, Star, load as sf_load, wgs84
from skyfield.constants import AU_KM
from skyfield.data import hipparcos
from skyfield.iokit import load_file
from skyfield.positionlib import ICRF

from antrack.tracking.custom_tracking import lookup, observer_vector
from antrack.tracking.doppler import doppler_payload, projected_range_rate
from antrack.tracking.hipparcos_catalog import HIPPARCOS_FILENAME, hipparcos_entries, hipparcos_star_id
from antrack.tracking.horizon import ArtificialHorizon
from antrack.tracking.horizons_doppler import HORIZONS_DOPPLER_TERMS_SOURCE, HorizonsDopplerCache
from antrack.tracking.horizons_occultation import OccultationTrajectoryCache
from antrack.tracking.horizons_precision import (
    FlybyDiagnostics, HorizonsLiveRangeRateCache, HorizonsPrecisionCache, ObserverSite, PrecisionWindow,
)
from antrack.tracking.occultation import primary_occulting_body
from antrack.tracking.pass_predictions import horizon_elevations
from antrack.tracking.tracking import convert_float_to_hms, decimal_degrees_to_dms
from antrack.tracking.satellites import DEFAULT_TLE_DOWNLOAD_TIMEOUT_S, DEFAULT_TLE_REFRESH_HOURS, TLERepository
from antrack.tracking.radiosources import RadioSourceCatalog
from antrack.tracking.spacecrafts import SpacecraftRepo
from antrack.utils.paths import (
    get_ephemeris_dir,
    get_radiosources_dir,
    get_spacecrafts_dir,
    get_tle_dir,
)


_HORIZONS_LIVE_RATE_SOURCE = "JPL Horizons · topocentric · 10 s"
_HORIZONS_FLYBY_RATE_SOURCE = "JPL Horizons · flyby · 10 s"


class SimpleSignal:
    """Minimal signal helper for connect/emit without Qt dependencies."""

    def __init__(self) -> None:
        self._callbacks: List[Callable[[str, dict], None]] = []

    def connect(self, callback: Callable[[str, dict], None]) -> None:
        """Register a callback."""
        self._callbacks.append(callback)

    def emit(self, key: str, payload: dict) -> None:
        """Invoke all callbacks."""
        for callback in list(self._callbacks):
            try:
                callback(key, payload)
            except Exception:
                pass


def load_planets(ephemeris_name: str = "de440s.bsp", logger=None):
    """Load Skyfield ephemeris, downloading it if missing.

    Args:
        ephemeris_name: BSP file name (e.g., de440s.bsp).
        logger: Optional logger for diagnostics.

    Returns:
        The loaded ephemeris kernel.

    Raises:
        FileNotFoundError: If the BSP is missing and download fails.
    """
    ephem_dir = get_ephemeris_dir()
    ephem_dir.mkdir(parents=True, exist_ok=True)
    ephem_path = ephem_dir / ephemeris_name
    if ephem_path.exists():
        return load_file(str(ephem_path))

    loader = Loader(str(ephem_dir))
    try:
        return loader(ephemeris_name)
    except Exception as exc:
        msg = (
            "Missing ephemeris file. Expected: "
            f"{ephem_path}. An automatic download was attempted and failed."
        )
        if logger:
            logger.error(msg)
        raise FileNotFoundError(msg) from exc

class EphemerisService:
    """Compute tracking ephemerides and manage background updates."""

    _MAX_LOOP_WAIT_S = 0.5

    def __init__(
        self,
        thread_manager,
        observer,
        planets,
        logger=None,
        parent=None,
        tle_dir: Optional[str] = None,
        tle_groups: Optional[List[str]] = None,
        tle_refresh_hours: float = DEFAULT_TLE_REFRESH_HOURS,
        tle_download_timeout_s: float = DEFAULT_TLE_DOWNLOAD_TIMEOUT_S,
        radiosrc_dir: Optional[str] = None,
        spacecraft_dir: Optional[str] = None,
        atnf_refresh_days: float = 7.0,
        catalog_download_timeout_s: float = 60.0,
        horizons_catalog_refresh_hours: float = 24.0,
        horizons_track_refresh_hours: float = 6.0,
        horizons_download_timeout_s: float = 20.0,
        horizon_profile: ArtificialHorizon | None = None,
        precision_window: PrecisionWindow | None = None,
    ):
        del parent
        self.thread_manager = thread_manager
        self.observer = observer
        self.horizon_profile = horizon_profile
        self.planets = planets
        self.logger = logger

        self.pose_updated = SimpleSignal()

        self._thread_name = "EphemerisLoop"
        self._state_lock = threading.RLock()
        self._wakeup = threading.Event()
        self._workers: Dict[str, bool] = {}
        self._targets: Dict[str, Dict] = {}
        self._target_revision = 0
        self._next_run_at: Dict[str, float] = {}
        self._data_refresh_lock = threading.Lock()
        self._next_data_refresh_check = 0.0

        self._hip_df = None
        self._hip_entries: tuple[tuple[str, str], ...] | None = None
        self._hip_lock = threading.Lock()

        # caches objets résolus
        self._star_cache: Dict[int, Star] = {}
        self._radio_cache: Dict[str, Star] = {}
        self._spacecraft_cache: Dict[str, Star] = {}
        self._last_spacecraft_refresh_probe: tuple[str, float] | None = None
        self._spacecraft_refresh_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="HorizonsTrack")
        self._spacecraft_geometry_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="HorizonsGeometry")
        # cache de passes par clé (throttling)
        self._pass_cache: Dict[str, Dict[str, object]] = {}  # key -> {'last_tt': float, 'payload': dict}
        self._primary_pass_job = None

        # --- TLE repo ---
        if not tle_dir:
            tle_dir = str(get_tle_dir())
        try:
            self._tle_repo = TLERepository(
                tle_dir=tle_dir,
                groups=tle_groups,
                refresh_hours=tle_refresh_hours,
                download_timeout_s=tle_download_timeout_s,
                logger=self.logger
            )
        except Exception as e:
            self._tle_repo = None
            if self.logger:
                self.logger.error(f"[Ephemeris] TLERepository init failed: {e}")

        # --- Radio sources catalog ---
        if not radiosrc_dir:
            radiosrc_dir = str(get_radiosources_dir())
        try:
            self._rs_catalog = RadioSourceCatalog(
                radiosrc_dir,
                logger=self.logger,
                atnf_refresh_days=atnf_refresh_days,
                download_timeout_s=catalog_download_timeout_s,
            )
            self._rs_catalog.refresh(force=False)
        except Exception as e:
            self._rs_catalog = None
            if self.logger:
                self.logger.error(f"[Ephemeris] RadioSourceCatalog init failed: {e}")

        # --- Spacecraft (SPICE) ---
        if not spacecraft_dir:
            spacecraft_dir = str(get_spacecrafts_dir())
        try:
            self._sc_repo = SpacecraftRepo(
                spacecraft_dir,
                logger=self.logger,
                horizons_catalog_refresh_hours=horizons_catalog_refresh_hours,
                horizons_track_refresh_hours=horizons_track_refresh_hours,
                download_timeout_s=horizons_download_timeout_s,
            )
        except Exception as e:
            self._sc_repo = None
            if self.logger:
                self.logger.error(f"[Ephemeris] SpacecraftRepo init failed: {e}")

        self._catalogue_configuration = None
        self._install_site_caches(self.prepare_site_caches(self.observer, precision_window))
        self.schedule_data_refresh()

    def prepare_site_caches(self, observer, precision_window):
        """Build receiver-dependent caches without starting remote requests."""
        occultation = range_rate = doppler = precision = None
        site = None
        longitude, latitude, elevation = (getattr(observer, key, None) for key in ("longitude", "latitude", "altitude"))
        if all(value is not None and math.isfinite(value) for value in (longitude, latitude, elevation)):
            try:
                site = ObserverSite((longitude + 180.0) % 360.0 - 180.0, latitude, elevation)
            except ValueError as exc:
                if self.logger:
                    self.logger.warning("Spacecraft site geometry unavailable: %s", exc)
        if self._sc_repo is not None and site is not None:
            occultation = OccultationTrajectoryCache(
                self._sc_repo.horizons, latitude_deg=site.latitude_deg, longitude_deg=site.longitude_deg,
                elevation_m=site.elevation_m,
            )
            range_rate = HorizonsLiveRangeRateCache(self._sc_repo.horizons, site, logger=self.logger)
            doppler = HorizonsDopplerCache(self._sc_repo.horizons, logger=self.logger)
        if precision_window is not None:
            provider = self._sc_repo.horizons if self._sc_repo is not None else None
            precision = HorizonsPrecisionCache(provider, precision_window, site, logger=self.logger)
        return occultation, range_rate, doppler, precision

    def _install_site_caches(self, caches) -> None:
        (self._occultation_cache, self._live_range_rate_cache,
         self._horizons_doppler_cache, self._precision_cache) = caches

    def configure_site(self, observer, horizon, caches=None) -> None:
        """Switch the active observing geometry and discard older pose revisions."""
        with self._state_lock:
            self.observer = observer
            self.horizon_profile = horizon
            old = (self._occultation_cache, self._live_range_rate_cache, self._horizons_doppler_cache)
            if caches is not None:
                self._install_site_caches(caches)
            self.invalidate_clock()
        if caches is not None:
            for cache in old:
                if cache is not None:
                    cache.close()

    def configure_catalogues(self, settings) -> None:
        """Update the policy at the next regular, age-checked refresh."""
        with self._data_refresh_lock:
            self._catalogue_configuration = {name: dict(settings.get(name, {}))
                                             for name in ("TLE", "TLE_GROUPS", "EPHEMERIS_DATA")}
            self._next_data_refresh_check = 0.0

    def _apply_catalogue_configuration(self) -> None:
        with self._data_refresh_lock:
            config, self._catalogue_configuration = self._catalogue_configuration, None
        if config is None:
            return
        tle, data = config["TLE"], config["EPHEMERIS_DATA"]
        if self._tle_repo is not None:
            self._tle_repo.configure(
                config["TLE_GROUPS"], refresh_hours=tle.get("refresh_hours", DEFAULT_TLE_REFRESH_HOURS),
                download_timeout_s=tle.get("download_timeout_s", DEFAULT_TLE_DOWNLOAD_TIMEOUT_S),
            )
        if self._rs_catalog is not None:
            self._rs_catalog.atnf_refresh_days = max(0.25, float(data.get("atnf_refresh_days", 7)))
            self._rs_catalog.download_timeout_s = max(1.0, float(data.get("catalog_download_timeout_s", 60)))
        if self._sc_repo is not None:
            horizons = self._sc_repo.horizons
            horizons.catalog_refresh_hours = max(1.0, float(data.get("horizons_catalog_refresh_hours", 24)))
            horizons.track_refresh_hours = max(0.25, float(data.get("horizons_track_refresh_hours", 6)))
            horizons.timeout_s = max(1.0, float(data.get("horizons_download_timeout_s", 20)))

    # ---------- API publique ----------

    def start_object(self, key: str, obj_type: str, name: str, interval: float = 0.1):
        with self._state_lock:
            previous = self._targets.get(key)
            target_changed = previous is None or previous["obj_type"] != obj_type or previous["name"] != name
            if target_changed:
                self._target_revision += 1
                revision = self._target_revision
                self._pass_cache[key] = {
                    "last_tt": 0.0, "refresh_after_tt": 0.0, "payload": self._empty_pass_info(),
                }
            else:
                revision = previous["revision"]
            self._targets[key] = {
                "obj_type": obj_type, "name": name, "interval": float(interval), "revision": revision,
            }
            self._workers[key] = True
            self._next_run_at[key] = 0.0
        # Always ask the manager to ensure the shared loop is alive.  The call is
        # idempotent when it is already running and recreates it after an
        # unexpected exit.
        self.thread_manager.start_thread(self._thread_name, self._loop)
        self._wakeup.set()
        if self.logger:
            action = "started" if target_changed else "updated"
            self.logger.info(f"[Ephemeris] {action} key='{key}' type='{obj_type}' name='{name}' interval={interval}s")

    def is_current_target(self, key: str, revision: int) -> bool:
        """Check that a result belongs to the current selection for this key."""
        with self._state_lock:
            return self._targets.get(key, {}).get("revision") == revision

    def invalidate_clock(self) -> None:
        """Recompute live poses and passes after an observed UTC clock jump."""
        with self._state_lock:
            self._target_revision += 1
            for key, selection in self._targets.items():
                selection["revision"] = self._target_revision
                self._pass_cache[key] = {
                    "last_tt": 0.0, "refresh_after_tt": 0.0, "payload": self._empty_pass_info(),
                }
                self._next_run_at[key] = 0.0
            self._last_spacecraft_refresh_probe = None
        self._wakeup.set()

    def stop_object(self, key: str):
        with self._state_lock:
            if key == "primary":
                self._last_spacecraft_refresh_probe = None
            self._workers.pop(key, None)
            self._targets.pop(key, None)
            self._next_run_at.pop(key, None)
            self._pass_cache.pop(key, None)
        self._wakeup.set()

    def stop_all(self):
        with self._state_lock:
            self._workers.clear()
            self._targets.clear()
            self._next_run_at.clear()
            self._pass_cache.clear()
        self._wakeup.set()

    # ---------- API TLE ----------
    def tle_refresh(self, force: bool = False):
        try:
            if self._tle_repo:
                self._tle_repo.refresh_if_due(force=force)
        except Exception:
            pass

    def tle_set_groups(self, groups: List[str]):
        try:
            if self._tle_repo:
                self._tle_repo.set_groups(groups)
        except Exception:
            pass

    def tle_groups(self, *, cached_only: bool = False) -> List[str]:
        try:
            if self._tle_repo:
                return self._tle_repo.list_groups(cached_only=cached_only)
        except Exception:
            pass
        return []

    def tle_list_satellites(self, group: Optional[str] = None, *, cached_only: bool = False) -> List[tuple]:
        try:
            if self._tle_repo:
                return self._tle_repo.list_satellites(group=group, sort_by="name", cached_only=cached_only)
        except Exception:
            pass
        return []

    # ---------- API RadioSource ----------
    def rs_refresh(self, force: bool = False):
        try:
            if self._rs_catalog:
                self._rs_catalog.refresh(force=force)
        except Exception:
            pass

    def rs_groups(self) -> List[str]:
        try:
            if self._rs_catalog:
                return self._rs_catalog.list_groups()
        except Exception:
            pass
        return []

    def rs_list_sources(self, group: Optional[str]) -> List[str]:
        try:
            if self._rs_catalog:
                return self._rs_catalog.list_sources(group)
        except Exception:
            pass
        return []

    # ---------- API Spacecraft ----------
    def sc_groups(self) -> List[str]:
        try:
            if self._sc_repo:
                return self._sc_repo.list_groups()
        except Exception:
            pass
        return []

    def sc_list_spacecrafts(self, group: Optional[str] = None) -> List[str]:
        try:
            if self._sc_repo:
                return self._sc_repo.list_spacecrafts(group)
        except Exception:
            pass
        return []

    def solar_system_ephemeris(self):
        """Share the local planetary kernel and Horizons transport with the map."""
        from antrack.tracking.solar_system import SolarSystemEphemeris

        return SolarSystemEphemeris(
            self.planets, getattr(self.observer, "timescale", None), self._sc_repo,
            custom_targets=getattr(self, "custom_targets", None),
        )

    def queue_spacecraft_refresh(self, names, *, priority: int = 0) -> None:
        repo = self._sc_repo
        if repo is not None:
            now = datetime.now(timezone.utc)
            names = tuple(name for name in names if not (obj := lookup(self, name)) or (
                obj.source == "horizons" and obj.automatic_update and not obj.expired(now)
            ))
            if not names:
                return
            repo.horizons.queue_tracks(names, self._spacecraft_refresh_executor.submit, priority=priority)
            occultation = getattr(self, "_occultation_cache", None)
            precision = getattr(self, "_precision_cache", None)
            if occultation is not None or precision is not None:
                submit = self._spacecraft_geometry_executor.submit
                for name in names:
                    if precision is not None:
                        precision.queue_refresh(name, now, submit)
                    if occultation is not None:
                        occultation.queue_refresh(name, now, submit)

    def spacecraft_refresh_status(self, name: str) -> str:
        repo = self._sc_repo
        return repo.horizons.track_refresh_status(name) if repo is not None else "unavailable"

    def close_spacecraft_refresh(self) -> None:
        occultation = getattr(self, "_occultation_cache", None)
        if occultation is not None:
            occultation.close()
        live_range_rate = getattr(self, "_live_range_rate_cache", None)
        if live_range_rate is not None:
            live_range_rate.close()
        doppler_cache = getattr(self, "_horizons_doppler_cache", None)
        if doppler_cache is not None:
            doppler_cache.close()
        if self._sc_repo is not None:
            self._sc_repo.horizons.close_track_queue()
        self._spacecraft_refresh_executor.shutdown(wait=False, cancel_futures=True)
        self._spacecraft_geometry_executor.shutdown(wait=False, cancel_futures=True)

    def ensure_spacecraft_forecast(self, name, start, end) -> bool:
        """Fetch a forecast on a background worker, without replacing live trajectory data."""
        repo = self._sc_repo
        return repo is not None and repo.horizons.ensure_forecast(name, start, end)

    def ensure_occultation_forecast(self, name, start, end) -> bool:
        """Fetch capped occultation coverage from a forecast worker."""
        cache = getattr(self, "_occultation_cache", None)
        return cache is not None and cache.ensure_forecast(name, start, end)

    def cached_occultations(self, name, times) -> list[bool | None] | None:
        cache = getattr(self, "_occultation_cache", None)
        dates = np.atleast_1d(times.utc_datetime())
        modeled = cache is not None and cache.supports(name)
        states = [result.status for result in cache.states_at(name, dates)] if modeled else ["unknown"] * len(dates)
        repo = self._sc_repo
        local = getattr(repo, "cached_spice_site_occultation", None)
        if local is not None and self._has_local_spice() and primary_occulting_body(repo.horizons.target_id(name)):
            receiver = self.observer.topocentric
            missing = [index for index, state in enumerate(states) if state == "unknown"]
            offsets = receiver.at(times[missing]).position.km.T if missing else ()
            for index, offset in zip(missing, offsets):
                result = local(name, dates[index], offset)
                if result is not None:
                    modeled = True
                    states[index] = result.state
        if not modeled:
            return None
        return [True if state == "occulted" else False if state == "clear" else None for state in states]

    def _has_local_spice(self) -> bool:
        available = getattr(self._sc_repo, "has_spice_kernels", None)
        return available is not None and available()

    def _precise_spacecraft_payload(self, name, t) -> dict:
        cache = getattr(self, "_precision_cache", None)
        if cache is None:
            return {}
        when = t.utc_datetime()
        sample = cache.sample_at(name, when)
        if sample is None:
            return {"precision_status": cache.status(name, when)}
        return {
            "az": sample.az_deg, "el": sample.el_deg, "el_now_deg": sample.el_deg,
            "ra_hms": convert_float_to_hms(sample.ra_hours), "dec_dms": decimal_degrees_to_dms(sample.dec_deg),
            "dist_au": sample.distance_au, "dist_km": sample.distance_au * AU_KM,
            "range_rate_km_s": sample.range_rate_km_s, "distance_reference": "topocentric",
            "ephemeris_source": "Horizons · 10 s", "precision_status": "ready",
            "doppler": self._horizons_spacecraft_doppler(name, t, when, sample, _HORIZONS_FLYBY_RATE_SOURCE),
            "data_error": None,
        }

    def flyby_diagnostics(self) -> FlybyDiagnostics | None:
        """Expose the configured flyby cache without advancing the ephemeris worker."""
        cache = self._precision_cache
        return cache.diagnostics() if cache is not None else None

    def spacecraft_precision_epochs(self, name, start_tt: float, stop_tt: float) -> np.ndarray:
        """Densify a forecast only where a dated 10-second flyby cache overlaps it."""
        cache = getattr(self, "_precision_cache", None)
        window = cache.window_for(name) if cache is not None else None
        if window is None:
            return np.empty(0)
        ts = self.observer.timescale
        before = float(ts.from_datetime(window.start_utc - timedelta(seconds=1)).tt)
        after = float(ts.from_datetime(window.end_utc + timedelta(seconds=1)).tt)
        boundaries = np.asarray([boundary for boundary in (before, after) if start_tt <= boundary <= stop_tt])
        coverage = cache.coverage(name)
        if coverage is None:
            return boundaries
        start, stop = (float(ts.from_datetime(value).tt) for value in coverage)
        step = 10.0 / 86400.0
        first = max(0, math.ceil((start_tt - start) / step))
        last = math.floor((min(stop, stop_tt) - start) / step)
        return np.concatenate((boundaries, start + step * np.arange(first, last + 1)))

    def _occultation_payload(self, name, t) -> dict:
        cache = getattr(self, "_occultation_cache", None)
        when = t.utc_datetime()
        result = cache.state_at(name, when) if cache is not None else None
        if result is None or result.status == "unknown":
            receiver = getattr(self.observer, "topocentric", None)
            local = getattr(self._sc_repo, "cached_spice_site_occultation", None)
            if local is not None and receiver is not None and self._has_local_spice():
                estimate = local(name, when, receiver.at(t).position.km)
                if estimate is not None:
                    status = "unknown" if estimate.state == "indeterminate" else estimate.state
                    return {
                        "occultation_state": status, "occulting_body": estimate.body,
                        "occultation_source": estimate.source, "occultation_reason": estimate.reason,
                    }
        if result is None:
            return {"occultation_state": "unsupported", "occultation_reason": "Occultation coverage unavailable at this site."}
        payload = {
            "occultation_state": result.status, "occulting_body": result.body,
            "occultation_source": result.source, "occultation_step_s": result.step_s,
            "occultation_orbit_source": result.orbit_source,
            "occultation_coverage_start_utc": result.coverage_start.isoformat() if result.coverage_start else None,
            "occultation_coverage_end_utc": result.coverage_end.isoformat() if result.coverage_end else None,
            "occultation_reason": {
                "unknown": "No current occultation coverage.",
                "transition": "The transition lies between two samples.",
                "unsupported": "No occulting primary is modeled for this target.",
            }.get(result.status, ""),
        }
        if transition := cache.next_transition(name, when):
            start, stop, kind = transition
            payload.update(
                occultation_next_kind=kind,
                occultation_next_start_utc=start.strftime("%Y-%m-%d %H:%M:%S"),
                occultation_next_end_utc=stop.strftime("%Y-%m-%d %H:%M:%S"),
                occultation_next_utc=(start + (stop - start) / 2).strftime("%Y-%m-%d %H:%M:%S"),
            )
        return payload

    def refresh_remote_data(self, force: bool = False) -> Dict[str, bool]:
        """Refresh dynamic external data sources while retaining local caches on failure."""
        self._apply_catalogue_configuration()
        result = {"tle": False, "radio_sources": False, "spacecraft": False}
        try:
            if self._tle_repo:
                self._tle_repo.refresh_if_due(force=force)
                result["tle"] = True
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Ephemeris] TLE refresh failed: {exc}")
        try:
            if self._rs_catalog:
                result["radio_sources"] = bool(self._rs_catalog.refresh_remote_if_due(force=force))
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Ephemeris] radio-source refresh failed: {exc}")
        try:
            if self._sc_repo:
                result["spacecraft"] = bool(self._sc_repo.refresh_remote_if_due(force=force))
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"[Ephemeris] spacecraft refresh failed: {exc}")
        return result

    def schedule_data_refresh(self) -> bool:
        """Periodically check remote catalogues without blocking the Qt thread."""
        now = time.monotonic()
        with self._data_refresh_lock:
            if now < self._next_data_refresh_check:
                return False
            # Source-specific due checks below still enforce 6 h / 24 h / 7 d.
            # This hourly scheduler mainly enables retries after transient errors.
            self._next_data_refresh_check = now + 3600.0
        try:
            self.thread_manager.start_thread("EphemerisDataRefresh", self.refresh_remote_data)
            return True
        except Exception as exc:
            # Permit another attempt on the next UI freshness tick.
            with self._data_refresh_lock:
                self._next_data_refresh_check = 0.0
            if self.logger:
                self.logger.warning(f"[Ephemeris] background data refresh not started: {exc}")
            return False

    @staticmethod
    def _local_file_status(path, *, source: str, source_url: str, refresh_label: str, count=None):
        updated_at = path.stat().st_mtime if path.exists() else None
        return {
            "source": source,
            "source_url": source_url,
            "updated_at": updated_at,
            "auto_update": False,
            "refresh_label": refresh_label,
            "count": count,
        }

    def data_status(self, obj_type: str, group: Optional[str] = None) -> Dict[str, object]:
        """Return source and freshness metadata for a Target tab selection."""
        if obj_type == "Solar System":
            return self._local_file_status(
                get_ephemeris_dir() / "de440s.bsp",
                source="JPL DE440s planetary ephemeris",
                source_url="https://ssd.jpl.nasa.gov/planets/eph_export.html",
                refresh_label="jeu statique; telecharge automatiquement s'il manque",
                count=10,
            )
        if obj_type == "Star":
            return self._local_file_status(
                get_ephemeris_dir() / HIPPARCOS_FILENAME,
                source="ESA Hipparcos catalogue",
                source_url="https://www.cosmos.esa.int/web/hipparcos/catalogues",
                refresh_label="Local catalogue · searchable by HIP identifier",
                count=None if self._hip_df is None else len(self._hip_df),
            )
        if obj_type == "Artificial Satellite" and self._tle_repo:
            return self._tle_repo.data_status(group)
        if obj_type == "Radio Source" and self._rs_catalog:
            return self._rs_catalog.data_status(group)
        if obj_type == "Spacecraft" and self._sc_repo:
            return self._sc_repo.data_status(group)
        return {
            "source": "indisponible",
            "source_url": "",
            "updated_at": None,
            "auto_update": False,
            "refresh_label": "aucune source configuree",
            "count": None,
        }

    def star_catalog_entries(self) -> tuple[tuple[str, str], ...]:
        """Return the available local Hipparcos rows as (query, display name) pairs."""
        if self._hip_entries is not None:
            return self._hip_entries
        frame = self._cached_hipparcos(blocking=True)
        if frame is None:
            return ()
        with self._hip_lock:
            if self._hip_entries is None:
                self._hip_entries = hipparcos_entries(frame.index)
            return self._hip_entries

    def _snapshot_active_targets(self) -> Dict[str, Dict]:
        with self._state_lock:
            return {
                key: dict(value)
                for key, value in self._targets.items()
                if self._workers.get(key, False)
            }

    def _loop(self):
        while True:
            worker = self.thread_manager.get_worker(self._thread_name)
            if worker is not None and getattr(worker, "abort", False):
                break

            scheduled = self._snapshot_active_targets()
            if not scheduled:
                self._wakeup.wait(timeout=self._MAX_LOOP_WAIT_S)
                self._wakeup.clear()
                continue

            now_mono = time.monotonic()
            next_due = None
            t_now = None
            calculated_monotonic = None
            for key, sel in scheduled.items():
                interval = float(max(0.1, sel.get("interval") or 0.1))
                with self._state_lock:
                    if self._targets.get(key) != sel:
                        continue
                    due_at = float(self._next_run_at.get(key, 0.0))
                if now_mono + 1e-6 < due_at:
                    next_due = due_at if next_due is None else min(next_due, due_at)
                    continue
                if t_now is None:
                    t_now = self.observer.timescale.now()
                    calculated_monotonic = time.monotonic()
                self._step_object(key, sel, t_now=t_now, calculated_monotonic=calculated_monotonic,
                                  defer_pass=key == "primary")
                next_run = time.monotonic() + interval
                with self._state_lock:
                    if self._targets.get(key) != sel:
                        continue
                    self._next_run_at[key] = next_run
                next_due = next_run if next_due is None else min(next_due, next_run)

            timeout_s = self._compute_wakeup_timeout(next_due)
            self._wakeup.wait(timeout=timeout_s)
            self._wakeup.clear()

    def _compute_wakeup_timeout(self, next_due: Optional[float], *, now_monotonic: Optional[float] = None) -> float:
        if next_due is None:
            return self._MAX_LOOP_WAIT_S
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        return min(self._MAX_LOOP_WAIT_S, max(0.0, float(next_due) - now))

    def _step_object(self, key: str, sel: Dict, *, t_now=None, calculated_monotonic=None, defer_pass: bool = False):
        try:
            if not sel or not self.observer or not self.planets:
                return

            revision = sel["revision"]
            obj_type = sel.get('obj_type') or ""
            name = sel.get('name') or ""
            custom = lookup(self, name)
            spacecraft = custom.source == "horizons" if custom else obj_type == "Spacecraft"
            spacecraft_refresh_due = False
            with self._state_lock:
                if not self.is_current_target(key, revision):
                    return
                cache = self._pass_cache[key]
                if key == "primary" and spacecraft:
                    previous = self._last_spacecraft_refresh_probe
                    now = time.monotonic()
                    spacecraft_refresh_due = previous is None or previous[0] != name or now - previous[1] >= 60.0
                    if spacecraft_refresh_due:
                        self._last_spacecraft_refresh_probe = (name, now)

            if obj_type == "Star" and not custom and self._hip_df is None:
                self._cached_hipparcos(blocking=True)

            if t_now is None:
                t_now = self.observer.timescale.now()
                calculated_monotonic = time.monotonic()

            if custom and custom.expired(t_now.utc_datetime()):
                spacecraft = spacecraft_refresh_due = False
            if custom and not custom.automatic_update:
                spacecraft_refresh_due = False
            if custom and custom.source == "csv":
                self.custom_targets.warm(self, custom)
            if spacecraft_refresh_due:
                self.queue_spacecraft_refresh([name], priority=100)
            payload = self._compute_payload(obj_type, name, t_now)
            if key == "primary" and spacecraft and hasattr(t_now, "utc_datetime"):
                if (payload.get("doppler") or {}).get("factor") is None:
                    payload["doppler"] = self._spacecraft_doppler(name, t_now, t_now.utc_datetime())
            site_cache = getattr(self, "_live_range_rate_cache", None)
            doppler_source = (payload.get("doppler") or {}).get("source")
            if spacecraft_refresh_due and site_cache is not None and doppler_source in (None, _HORIZONS_LIVE_RATE_SOURCE):
                site_cache.queue_refresh(name, t_now.utc_datetime(), self._spacecraft_geometry_executor.submit)
            doppler_cache = getattr(self, "_horizons_doppler_cache", None)
            if (key == "primary" and doppler_cache is not None and (not custom or custom.automatic_update)
                    and doppler_source in (_HORIZONS_LIVE_RATE_SOURCE, _HORIZONS_FLYBY_RATE_SOURCE)):
                range_cache = self._precision_cache if doppler_source == _HORIZONS_FLYBY_RATE_SOURCE else site_cache
                sample = range_cache.sample_at(name, t_now.utc_datetime()) if range_cache is not None else None
                if sample is not None:
                    doppler_cache.queue_refresh(
                        name, float(t_now.tdb), sample.distance_au, self._spacecraft_geometry_executor.submit,
                    )
            if custom and custom.approximate and (payload.get("doppler") or {}).get("factor") is not None:
                payload["doppler"].update(quality="approximate", source=f"Approximate · {custom.target_id}")
            payload['name'] = name
            el = payload.get('el')

            now_tt = float(t_now.tt)
            precision = getattr(self, "_precision_cache", None)
            geometry = precision.coverage(name) if precision is not None and spacecraft else None
            if custom and custom.source == "csv":
                geometry = id(self.custom_targets.csv.get(custom))
            if cache.get("geometry") != geometry:
                cache = {"last_tt": 0.0, "refresh_after_tt": 0.0, "payload": {}, "geometry": geometry}
            if defer_pass and el is not None and math.isfinite(el):
                cache = self._poll_primary_pass(revision, cache, obj_type, name, now_tt, geometry)
            emitted_payload = dict(payload)
            emitted_payload["_target_revision"] = revision
            emitted_payload["object_type"] = obj_type
            utc_datetime = getattr(t_now, "utc_datetime", None)
            if utc_datetime is not None:
                emitted_payload["calculated_at"] = utc_datetime()
                if calculated_monotonic is not None:
                    emitted_payload["calculated_monotonic"] = calculated_monotonic
            emitted_payload.update(self.visibility_at(payload.get('az'), el))
            if spacecraft and utc_datetime is not None:
                emitted_payload.update(self._occultation_payload(name, t_now))
            emitted_payload['el_now_deg'] = el
            if float(cache.get('last_tt') or 0.0) > 0.0 and not (custom and payload.get("data_error")):
                emitted_payload.update(self._pass_payload_for_emit(cache.get('payload') or {}))

            if obj_type == "Artificial Satellite":
                min_period_s = 1.0
            elif obj_type == "Spacecraft":
                min_period_s = 3.0
            else:
                min_period_s = 3.0

            refresh_after_tt = float(cache.get('refresh_after_tt') or 0.0)
            needs_refresh = refresh_after_tt <= 0.0 or now_tt >= refresh_after_tt
            if not defer_pass and needs_refresh and (now_tt - float(cache['last_tt'])) * 86400.0 >= min_period_s:
                pass_info = self._compute_pass_info(obj_type, name, t_now)
                cache = {
                    "last_tt": now_tt,
                    "refresh_after_tt": self._next_pass_info_refresh_tt(obj_type, pass_info, now_tt),
                    "payload": pass_info,
                    "geometry": geometry,
                }
                emitted_payload.update(self._pass_payload_for_emit(pass_info))

            with self._state_lock:
                if not self.is_current_target(key, revision):
                    return
                self._pass_cache[key] = cache

            try:
                self.pose_updated.emit(key, emitted_payload)
            except Exception:
                pass

        except Exception as e:
            if self.logger:
                self.logger.error(f"[Ephemeris] loop error (key={key}): {e}")
            # A source failure must also reach the motion interlock. An old
            # direction is unsafe once a moving object's position is unknown.
            if sel and (sel.get("name") or "").startswith("user:") and self.is_current_target(key, sel["revision"]):
                self.pose_updated.emit(key, {
                    "_target_revision": sel["revision"], "name": sel["name"], "object_type": sel["obj_type"],
                    "az": None, "el": None, "data_error": "Custom position calculation failed",
                    "custom_source": "unavailable", "ephemeris_source": "Unavailable",
                })

    def _poll_primary_pass(self, revision, cache, obj_type, name, now_tt, geometry=None):
        """Forecast on the pool while the live loop continues publishing poses."""
        if self._primary_pass_job is not None:
            job_revision, job_geometry, started_tt, future = self._primary_pass_job
            current = (revision, geometry) == (job_revision, job_geometry)
            if not current and not future.done():
                future.cancel()
            if future.done():
                self._primary_pass_job = None
                if current:
                    try:
                        pass_info = future.result()
                    except Exception as exc:
                        if self.logger:
                            self.logger.debug("Primary pass forecast failed: %s", exc)
                        pass_info = self._empty_pass_info()
                    metadata = {key: pass_info[key] for key in self._empty_pass_info() if key in pass_info}
                    cache = {
                        "last_tt": started_tt,
                        "refresh_after_tt": self._next_pass_info_refresh_tt(obj_type, pass_info, now_tt),
                        "payload": self._pass_payload_for_emit(metadata),
                        "geometry": geometry,
                    }

        if self._primary_pass_job is None and now_tt >= float(cache.get("refresh_after_tt") or 0.0):
            try:
                future = self.thread_manager.submit_task(self.browse_pose, obj_type, name, include_pass=True)
                self._primary_pass_job = (revision, geometry, now_tt, future)
            except RuntimeError:
                # The shared executor can already be stopping during application shutdown.
                pass
        return cache

    # ---------- Résolutions ----------
    def _resolve_ss_body(self, raw_name: str):
        if not raw_name:
            return None
        n = raw_name.strip().lower()
        if n in ('sun', 'moon', 'earth'):
            candidates = [n]
        else:
            base = n.replace(' barycenter', '')
            if base in ('jupiter', 'saturn', 'uranus', 'neptune'):
                candidates = [f'{base} barycenter', base]
            else:
                candidates = [base, f'{base} barycenter']
        if n.endswith(' barycenter'):
            base = n[:-11]
            if base not in candidates:
                candidates.append(base)
        for key in candidates:
            try:
                return self.planets[key]
            except Exception:
                continue
        if self.logger:
            self.logger.debug(f"_resolve_ss_body: '{raw_name}' introuvable")
        return None

    def _resolve_star(self, name: str) -> Optional[Star]:
        hip_id = hipparcos_star_id(name)
        if hip_id is None or self._hip_df is None:
            return None
        if hip_id in self._star_cache:
            return self._star_cache[hip_id]
        try:
            row = self._hip_df.loc[hip_id]
            if not (math.isfinite(row.ra_hours) and math.isfinite(row.dec_degrees)):
                return None
            star = Star.from_dataframe(row)
        except (KeyError, TypeError, ValueError):
            return None
        self._star_cache[hip_id] = star
        return star

    def _resolve_sat(self, want: str):
        if not self._tle_repo or not want:
            return None
        try:
            return self.cached_satellite(want)
        except Exception as e:
            if self.logger:
                self.logger.error(f"[Ephemeris] _resolve_sat error for '{want}': {e}")
            return None

    def cached_satellite(self, name: str):
        """Return a satellite from local TLE data without initiating a refresh."""
        return self._tle_repo.resolve_cached(name) if self._tle_repo is not None else None

    def browse_context_id(self) -> tuple[int, int, int, int]:
        observer = self.observer
        return (
            id(getattr(observer, "topocentric", None)), id(getattr(observer, "timescale", None)),
            id(self.planets), id(getattr(self, "horizon_profile", None)),
        )

    def visibility_at(self, az_deg: float | None, el_deg: float | None) -> dict:
        """Measure clearance at a geometric pointing without altering its coordinates."""
        horizon = getattr(self, "horizon_profile", None)
        threshold = 0.0
        if horizon is not None:
            threshold = max(0.0, horizon.elevation_at(az_deg)) if az_deg is not None and math.isfinite(az_deg) else None
        clearance = el_deg - threshold if el_deg is not None and math.isfinite(el_deg) and threshold is not None else None
        return {
            "visible_now": bool(clearance >= 0.0) if clearance is not None else None,
            "horizon_el_deg": threshold,
            "clearance_deg": clearance,
        }

    def _cached_hipparcos(self, *, blocking: bool = False):
        if self._hip_df is not None or not self._hip_lock.acquire(blocking=blocking):
            return self._hip_df
        try:
            if self._hip_df is None:
                try:
                    with (get_ephemeris_dir() / HIPPARCOS_FILENAME).open("rb") as handle:
                        self._hip_df = hipparcos.load_dataframe(handle)
                except (OSError, ValueError):
                    pass
            return self._hip_df
        finally:
            self._hip_lock.release()

    def cached_spacecraft_az_el(self, name: str, times, *, forecast: bool = False, pass_search: bool = False):
        """Return one AZ/EL pair per TT instant where a dated local trajectory covers it."""
        tt = np.atleast_1d(np.asarray(getattr(times, "tt", times), dtype=float))
        missing = [None] * len(tt)
        repo = self._sc_repo
        observer = self.observer
        topocentric = getattr(observer, "topocentric", None)
        if repo is None or topocentric is None or not len(tt):
            return missing, missing.copy()

        if hasattr(times, "tt_fraction"):
            epochs = observer.timescale.tt_jd(np.atleast_1d(times.whole), np.atleast_1d(times.tt_fraction))
        else:
            epochs = observer.timescale.tt_jd(tt)
        utc_dates = np.atleast_1d(epochs.utc_datetime())
        vectors = np.full((3, len(tt)), np.nan)
        jd = np.array([value.timestamp() / 86400.0 + 2440587.5 for value in utc_dates])
        precision = getattr(self, "_precision_cache", None)
        precise_samples = precision.samples_at(name, utc_dates) if precision is not None else None
        precise_indices = [index for index, sample in enumerate(precise_samples or ()) if sample is not None]
        custom = lookup(self, name)
        if custom and custom.source == "horizons":
            tracks = repo.horizons.ranged_tracks(name, forecast=forecast)
        elif getattr(self, "_require_topocentric_spacecraft", False):
            tracks = []
        else:
            forecasts = repo.horizons.cached_forecasts(name) if forecast else []
            tracks = [(track, None) for track in (*forecasts, repo.horizons.cached_track(name))]
        for track, ranges in tracks:
            rows = np.asarray(track, dtype=float)
            if rows.ndim != 2 or rows.shape[1] != 3:
                continue
            good = np.isfinite(rows).all(axis=1)
            rows = rows[good]
            if not len(rows):
                continue
            ra = np.interp(jd, rows[:, 0], np.unwrap(np.deg2rad(rows[:, 1])), left=np.nan, right=np.nan)
            dec = np.interp(jd, rows[:, 0], np.deg2rad(rows[:, 2]), left=np.nan, right=np.nan)
            valid = np.isfinite(ra) & np.isfinite(dec)
            if ranges is not None:
                distance = np.interp(jd, rows[:, 0], np.asarray(ranges, dtype=float)[good])
                valid &= np.isfinite(distance) & (distance > 0)
            ra, dec = ra[valid], dec[valid]
            vectors[:, valid] = np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec)
            if ranges is not None:
                vectors[:, valid] *= distance[valid]

        if custom and custom.source == "horizons":
            valid = np.isfinite(vectors).all(axis=0)
            if valid.any():
                vectors[:, valid] = observer_vector(self, epochs[valid], vectors[:, valid])

        uncovered = np.flatnonzero(~np.isfinite(vectors).all(axis=0))
        if precise_indices:
            uncovered = np.setdiff1d(uncovered, precise_indices, assume_unique=True)
        if len(uncovered) and not custom:
            site_positions = getattr(repo, "cached_spice_site_positions", None)
            if site_positions is not None and self._has_local_spice():
                location = topocentric.at(epochs[uncovered]).position.km.T
                positions = site_positions(name, utc_dates[uncovered], location)
            elif site_positions is None:
                geocentric_positions = repo.cached_spice_positions(name, utc_dates[uncovered])
                location = topocentric.at(epochs[uncovered]).position.km.T if any(xyz is not None for xyz in geocentric_positions) else ()
                positions = [np.asarray(xyz) - offset if xyz is not None else None for xyz, offset in zip(geocentric_positions, location)]
            else:
                positions = ()
            for index, position in zip(uncovered, positions):
                if position is not None:
                    vectors[:, index] = position

        alt, az, _ = ICRF(vectors, t=epochs, center=topocentric).altaz()
        azimuths = np.asarray(az.degrees, dtype=float).copy()
        elevations = np.asarray(alt.degrees, dtype=float).copy()
        for index in precise_indices:
            sample = precise_samples[index]
            azimuths[index], elevations[index] = sample.az_deg, sample.el_deg
        if (forecast or pass_search) and precision is not None and (window := precision.window_for(name)) is not None:
            # Never interpolate a horizon crossing between two different pointing models.
            guard = timedelta(seconds=2)
            missing = [index for index, (when, sample) in enumerate(zip(utc_dates, precise_samples))
                       if sample is None and window.start_utc - guard <= when <= window.end_utc + guard]
            azimuths[missing] = elevations[missing] = np.nan
        return (
            [float(value) if np.isfinite(value) else None for value in azimuths],
            [float(value) if np.isfinite(value) else None for value in elevations],
        )

    def browse_pose(self, obj_type: str, name: str, *, include_pass: bool = False) -> dict:
        """Read local pointing data on a browse worker without using live subscriptions."""
        custom = lookup(self, name)
        if custom:
            self.custom_targets.warm(self, custom)
        browser = self.for_pass_preview("Custom" if custom else obj_type)
        return browser.pointing(obj_type, name, include_pass=include_pass)

    def for_pass_preview(self, object_type: str):
        """Snapshot the active observer and mask for a cache-only prediction worker."""
        return _CachedBrowseEphemeris(self, object_type)

    def for_preview_observer(
        self,
        object_type: str,
        *,
        longitude_deg: float,
        latitude_deg: float,
        elevation_m: float,
        horizon_profile: ArtificialHorizon | None = None,
    ):
        """Build an independent WGS84 observing site for pass preview only."""
        if not (math.isfinite(elevation_m) and -180.0 <= longitude_deg <= 180.0 and -90.0 <= latitude_deg <= 90.0):
            raise ValueError("Invalid WGS84 preview observer coordinates")
        browser = self.for_pass_preview(object_type)
        browser.observer.topocentric = wgs84.latlon(latitude_deg, longitude_deg, elevation_m=elevation_m)
        browser.horizon_profile = horizon_profile
        browser._require_topocentric_spacecraft = True
        browser._occultation_cache = None
        browser._precision_cache = None
        browser._live_range_rate_cache = None
        return browser

    def _resolve_catalog_star(self, name: str, resolver, cache: Dict[str, Star], label: str) -> Optional[Star]:
        if not name:
            return None
        if name in cache:
            return cache[name]
        if resolver is None:
            return None
        try:
            rec = resolver(name)
            if not rec:
                return None
            ra_h, dec_d = rec
            star = Star(ra=Angle(hours=ra_h), dec=Angle(degrees=dec_d))
            cache[name] = star
            return star
        except Exception as e:
            if self.logger:
                self.logger.error(f"[Ephemeris] {label} catalog resolution error for '{name}': {e}")
            return None

    def _resolve_radio_source(self, name: str) -> Optional[Star]:
        resolver = self._rs_catalog.resolve if self._rs_catalog is not None else None
        return self._resolve_catalog_star(name, resolver, self._radio_cache, "Radio Source")

    # ---------- Calcul de payload ----------
    def _vantage(self):
        try:
            return self.planets['earth'] + self.observer.topocentric
        except Exception:
            return None

    def _spacecraft_catalog_star(self, name: str, t=None):
        """Resolve a spacecraft from the dated local cache without network I/O."""
        if self._sc_repo is None or not name:
            return None
        try:
            if t is not None:
                coordinates = self._sc_repo.cached_radec_at(name, t.utc_datetime())
            else:
                coordinates = self._sc_repo.catalog_radec(name)
            if coordinates is None:
                return None
            ra_hours, dec_degrees = coordinates
            return Star(ra=Angle(hours=ra_hours), dec=Angle(degrees=dec_degrees))
        except Exception as exc:
            if self.logger:
                self.logger.error(f"[Ephemeris] Spacecraft catalog resolution error for '{name}': {exc}")
            return None

    def _fixed_direction_star(self, obj_type: str, name: str, t=None) -> Optional[Star]:
        """Resolve target types backed by the shared RA/DEC catalog format."""
        if obj_type == "Radio Source":
            return self._resolve_radio_source(name)
        if obj_type == "Spacecraft":
            return self._spacecraft_catalog_star(name, t=t)
        return None

    def _spacecraft_spice_star(self, name: str, t):
        """Resolve a spacecraft dynamically through SPICE, returning ``(Star, distance_km)``."""
        if self._sc_repo is None or not name:
            return None, None
        try:
            dt = t.utc_datetime()
            x, y, z = self._sc_repo.position_earth_centered_at(name, dt)
            if (x is None) or (y is None) or (z is None):
                return None, None
            distance_km = math.sqrt(x * x + y * y + z * z)
            if not math.isfinite(distance_km) or distance_km <= 0.0:
                return None, None
            ra_rad = math.atan2(y, x)
            if ra_rad < 0.0:
                ra_rad += 2.0 * math.pi
            dec_rad = math.asin(z / distance_km)
            return Star(ra=Angle(radians=ra_rad), dec=Angle(radians=dec_rad)), distance_km
        except Exception as exc:
            if self.logger:
                self.logger.debug(f"[Ephemeris] SPICE resolution failed for '{name}': {exc}")
            return None, None

    def _topocentric_spice_payload(self, name: str, t) -> dict:
        receiver = getattr(self.observer, "topocentric", None)
        positions = getattr(self._sc_repo, "cached_spice_site_positions", None)
        if receiver is None or positions is None or not self._has_local_spice():
            return {}
        vec, = positions(name, (t.utc_datetime(),), (receiver.at(t).position.km,))
        if vec is None:
            return {}
        topocentric = ICRF(np.asarray(vec) / AU_KM, t=t, center=receiver)
        el, az, _ = topocentric.altaz()
        ra, dec, distance = topocentric.radec()
        return {
            "az": float(az.degrees), "el": float(el.degrees), "el_now_deg": float(el.degrees),
            "ra_hms": convert_float_to_hms(float(ra.hours)), "dec_dms": decimal_degrees_to_dms(float(dec.degrees)),
            "dist_au": float(distance.au), "dist_km": float(distance.km), "distance_reference": "topocentric",
            "ephemeris_source": "Local SPICE · CN", "data_error": None,
        }

    def _spacecraft_horizons_range_au(self, name: str, t) -> float | None:
        """Return the cached Earth-centered range for a Horizons direction."""
        if self._sc_repo is None:
            return None
        try:
            distance = self._sc_repo.horizons.cached_range_au_at(name, t.utc_datetime())
            if distance is not None and math.isfinite(distance) and distance > 0.0:
                return distance
        except Exception as exc:
            if self.logger:
                self.logger.debug("Spacecraft range unavailable for '%s': %s", name, exc)
        return None

    def _spacecraft_doppler(self, name: str, t, when: datetime) -> dict:
        receiver = getattr(self.observer, "topocentric", None)
        local = getattr(self._sc_repo, "cached_spice_site_range_rate", None)
        if receiver is not None and local is not None and self._has_local_spice():
            site = receiver.at(t)
            state = local(name, when, site.position.km, site.velocity.km_per_s)
            if state is not None:
                return doppler_payload(
                    when, state.total_km_s, source="Local SPICE · CN", is_spacecraft=True,
                    primary_name=state.primary_name, planet_rate_km_s=state.planet_km_s,
                    spacecraft_rate_km_s=state.spacecraft_km_s,
                )

        cache = getattr(self, "_live_range_rate_cache", None)
        sample = cache.sample_at(name, when) if cache is not None else None
        if sample is not None:
            return self._horizons_spacecraft_doppler(name, t, when, sample, _HORIZONS_LIVE_RATE_SOURCE)
        return doppler_payload(when, is_spacecraft=True)

    def _horizons_spacecraft_doppler(self, name, t, when, sample, source) -> dict:
        cache = getattr(self, "_horizons_doppler_cache", None)
        receiver = self._vantage() if cache is not None else None
        terms = cache.terms_at(name, t, sample, receiver) if receiver is not None else None
        return doppler_payload(
            when, sample.range_rate_km_s, source=source, quality="interpolated", is_spacecraft=True,
            primary_name=terms.primary_name if terms is not None else None,
            planet_rate_km_s=terms.planet_km_s if terms is not None else None,
            spacecraft_rate_km_s=terms.spacecraft_km_s if terms is not None else None,
            terms_source=HORIZONS_DOPPLER_TERMS_SOURCE if terms is not None else None,
        )

    def _compute_payload(self, obj_type: str, name: str, t) -> dict:
        if not getattr(self.observer, "configured", True):
            return {"az": None, "el": None, "el_now_deg": None, "data_error": "Site not configured"}
        if custom := lookup(self, name):
            return self.custom_targets.pose(self, custom, t)
        if name.startswith("user:"):
            return {"az": None, "el": None, "data_error": "Custom object unavailable"}
        az = el = dist_km = dist_au = None
        ra_hms = dec_dms = None
        data_error = None
        metadata = {}
        rate = rate_source = None
        when = t.utc_datetime() if hasattr(t, "utc_datetime") else None
        try:
            if obj_type == "Spacecraft":
                metadata = self._precise_spacecraft_payload(name, t)
                if "az" in metadata:
                    return metadata
            if obj_type == "Solar System":
                vantage = self._vantage()
                target = self._resolve_ss_body(name)
                if target is not None and vantage is not None:
                    astrometric = vantage.at(t).observe(target)
                    app = astrometric.apparent()
                    alt, azm, dist = app.altaz()
                    ra, dec, dist2 = app.radec()
                    az = float(azm.degrees)
                    el = float(alt.degrees)
                    dist_km = float(getattr(dist, 'km', None)) if hasattr(dist, "km") else None
                    ra_hms = convert_float_to_hms(float(getattr(ra, "hours", 0.0)))
                    dec_dms = decimal_degrees_to_dms(float(getattr(dec, "degrees", 0.0)))
                    dist_au = float(getattr(dist2, "au", 0.0))
                    rate = projected_range_rate(astrometric.position.km, astrometric.velocity.km_per_s)
                    rate_source = "Skyfield · JPL ephemeris"

            elif obj_type == "Star":
                vantage = self._vantage()
                star = self._resolve_star(name)
                if star is not None and vantage is not None:
                    app = vantage.at(t).observe(star).apparent()
                    alt, azm, dist = app.altaz()
                    ra, dec, dist2 = app.radec()
                    az = float(azm.degrees)
                    el = float(alt.degrees)
                    dist_km = float(getattr(dist, 'km', None)) if hasattr(dist, "km") else None
                    ra_hms = convert_float_to_hms(float(getattr(ra, "hours", 0.0)))
                    dec_dms = decimal_degrees_to_dms(float(getattr(dec, "degrees", 0.0)))
                    dist_au = float(getattr(dist2, "au", 0.0))

            elif obj_type == "Artificial Satellite":
                obs = self.observer.topocentric
                sat = self._resolve_sat(name)
                if sat is not None and obs is not None:
                    topo = (sat - obs).at(t)
                    alt, azm, dist = topo.altaz()
                    ra, dec, dist2 = topo.radec()
                    az = float(azm.degrees)
                    el = float(alt.degrees)
                    dist_km = float(getattr(dist, 'km', None)) if hasattr(dist, "km") else None
                    ra_hms = convert_float_to_hms(float(getattr(ra, "hours", 0.0)))
                    dec_dms = decimal_degrees_to_dms(float(getattr(dec, "degrees", 0.0)))
                    dist_au = float(getattr(dist2, "au", 0.0))
                    rate = projected_range_rate(topo.position.km, topo.velocity.km_per_s)
                    rate_source = "Skyfield · SGP4"

            elif obj_type in ("Radio Source", "Spacecraft"):
                vantage = self._vantage()
                star = self._fixed_direction_star(obj_type, name, t=t)
                if obj_type == "Spacecraft":
                    if star is None:
                        if local := self._topocentric_spice_payload(name, t):
                            return {**metadata, **local}
                        star, dist_km = self._spacecraft_spice_star(name, t)
                        if dist_km is not None:
                            dist_au = dist_km / AU_KM
                            metadata.update(ephemeris_source="Local SPICE", distance_reference="geocentric")
                        if star is None and self._sc_repo is not None:
                            data_error = self._sc_repo.last_error(name) or "No dated spacecraft ephemeris available"
                    else:
                        metadata.update(ephemeris_source="Horizons", distance_reference="geocentric")
                        range_au = self._spacecraft_horizons_range_au(name, t)
                        # Skyfield's fixed-direction Star has a synthetic distance.
                        if range_au is not None:
                            range_km = range_au * AU_KM
                            if math.isfinite(range_km):
                                dist_au, dist_km = range_au, range_km
                if star is not None and vantage is not None:
                    app = vantage.at(t).observe(star).apparent()
                    alt, azm, distance = app.altaz()
                    ra, dec, radec_distance = app.radec()
                    az = float(azm.degrees)
                    el = float(alt.degrees)
                    if obj_type == "Radio Source":
                        dist_km = float(getattr(distance, "km", None)) if hasattr(distance, "km") else None
                        dist_au = (
                            float(getattr(radec_distance, "au", 0.0))
                            if hasattr(radec_distance, "au")
                            else None
                        )
                    ra_hms = convert_float_to_hms(float(getattr(ra, "hours", 0.0)))
                    dec_dms = decimal_degrees_to_dms(float(getattr(dec, "degrees", 0.0)))

        except Exception as e:
            if self.logger:
                self.logger.error(f"[Ephemeris] _compute_payload error for '{name}': {e}")

        if "doppler" not in metadata:
            reason = "catalog_has_no_velocity" if obj_type in {"Radio Source", "Star"} else None
            metadata["doppler"] = doppler_payload(when, rate, source=rate_source, reason=reason,
                                                  is_spacecraft=obj_type == "Spacecraft")
        return {
            **metadata,
            'az': az, 'el': el,
            'dist_km': dist_km,
            'ra_hms': ra_hms,
            'dec_dms': dec_dms,
            'dist_au': dist_au,
            'el_now_deg': el,
            'data_error': data_error,
        }

    # ---------- Passes ----------
    def _compute_pass_info(self, obj_type: str, name: str, t_now):
        """Toujours retourne un dict, sans lever d'exception."""
        try:
            ts = self.observer.timescale
            horizon = getattr(self, "horizon_profile", None)
            custom = lookup(self, name)
            if custom:
                obj_type = {"norad": "Artificial Satellite", "horizons": "Spacecraft"}.get(custom.source, "Custom")

            if obj_type == "Artificial Satellite":
                hours_fwd, step_s, lookback_s = 24.0, 10.0, 3600.0
            elif obj_type == "Spacecraft":
                hours_fwd, step_s, lookback_s = 24.0, 120.0, 24 * 3600.0
            elif obj_type == "Solar System":
                hours_fwd, step_s, lookback_s = 36.0, 120.0, 12 * 3600.0
            else:  # Star / Radio Source
                hours_fwd, step_s, lookback_s = 24.0, 120.0, 12 * 3600.0

            times = self._build_time_array(ts, t_now, hours_fwd, step_s, lookback_s)
            tt = np.atleast_1d(np.asarray(times.tt, dtype=float))
            now_tt = float(t_now.tt)
            flyby_epochs = self.spacecraft_precision_epochs(name, tt[0], tt[-1]) if obj_type == "Spacecraft" and tt.size else ()
            if custom:
                if custom.source == "csv" and (table := self.custom_targets.csv.get(custom)):
                    knots = ts.from_datetimes(table.epochs).tt
                    tt = np.union1d(tt, knots[(knots >= tt[0]) & (knots <= tt[-1])])
                tt = np.unique(np.concatenate((tt, flyby_epochs, [now_tt])))
                times = ts.tt_jd(tt)
                azimuths, alt_deg = self.custom_targets.series(self, custom, times)
            elif len(flyby_epochs) or (obj_type == "Spacecraft" and hasattr(self._sc_repo, "cached_spice_site_positions")):
                tt = np.unique(np.concatenate((tt, flyby_epochs, [now_tt])))
                times = ts.tt_jd(tt)
                azimuths, alt_deg = self.cached_spacecraft_az_el(name, times, pass_search=True)
            elif horizon is not None:
                index = int(np.searchsorted(tt, now_tt))
                if index == len(tt) or tt[index] != now_tt:
                    tt = np.insert(tt, index, now_tt)
                    times = ts.tt_jd(tt)
                azimuths, alt_deg = self._az_el_series(obj_type, name, times)
            else:
                azimuths = None
                alt_deg = self._altitude_series(obj_type, name, times)
            if not len(alt_deg):
                return self._empty_pass_info()

            now_idx = int(np.clip(np.searchsorted(tt, now_tt, side='right') - 1, 0, len(tt) - 1))
            elevations = np.asarray(alt_deg, dtype=float)
            clearance = elevations if horizon is None else elevations - horizon_elevations(horizon, azimuths)
            valid = np.isfinite(clearance)
            above = valid & (clearance >= 0.0)
            visible_now = bool(above[now_idx])
            el_now = float(elevations[now_idx]) if np.isfinite(elevations[now_idx]) else None

            pass_status = None
            forecast_end = int(np.searchsorted(tt, now_tt + 1.0, side="left"))
            if tt[0] <= now_tt and forecast_end < tt.size and valid[now_idx:forecast_end + 1].all():
                next_day_above = above[now_idx:forecast_end + 1]
                if next_day_above.all():
                    pass_status = "above_horizon_all_day"
                elif not next_day_above.any():
                    pass_status = "below_horizon_all_day"

            if above.all():
                max_i = self._argmax_safe(alt_deg, 0, len(alt_deg) - 1)
                max_el = float(alt_deg[max_i]) if max_i is not None else None
                max_time = self._time_from_tt(tt[max_i]) if max_i is not None else None
                return {
                    'visible_now': True, 'el_now_deg': el_now,
                    'pass_status': pass_status,
                    'aos_utc': None, 'los_utc': None, 'dur_str': None,
                    'max_el_deg': max_el,
                    'max_el_time_utc': self._fmt_time_utc(max_time) if max_time else None,
                    # numériques
                    'aos_tt': None,
                    'los_tt': None,
                    'max_tt': float(max_time.tt) if max_time is not None else None,
                }

            if (~above).all():
                out = self._empty_pass_info()
                out.update({'el_now_deg': el_now, 'visible_now': False, 'pass_status': pass_status})
                return out

            valid_pairs = valid[:-1] & valid[1:]
            rises = np.flatnonzero(valid_pairs & ~above[:-1] & above[1:]) + 1
            sets_ = np.flatnonzero(valid_pairs & above[:-1] & ~above[1:]) + 1
            gaps = np.flatnonzero(~valid)
            next_aos = None
            for index in rises[rises > now_idx]:
                crossing = self._interpolate_crossing(times, clearance, int(index) - 1, int(index), 0.0)
                if float(crossing.tt) > now_tt:
                    next_aos = crossing
                    break

            aos_time = los_time = None
            dur_s = None
            max_el = None
            max_time = None

            if visible_now:
                previous_gaps = gaps[gaps < now_idx]
                next_gaps = gaps[gaps > now_idx]
                first = int(previous_gaps[-1]) + 1 if previous_gaps.size else 0
                last = int(next_gaps[0]) if next_gaps.size else tt.size
                current_rises = rises[(rises >= first) & (rises <= now_idx)]
                current_sets = sets_[(sets_ > now_idx) & (sets_ < last)]
                rise_idx = int(current_rises[-1]) if current_rises.size else None
                set_idx = int(current_sets[0]) if current_sets.size else None
                if rise_idx is not None:
                    aos_time = self._interpolate_crossing(times, clearance, rise_idx - 1, rise_idx, 0.0)
                if set_idx is not None:
                    los_time = self._interpolate_crossing(times, clearance, set_idx - 1, set_idx, 0.0)
                if (aos_time is not None) and (los_time is not None):
                    dur_s = (los_time.tt - aos_time.tt) * 86400.0
                    max_i = self._argmax_safe(alt_deg, rise_idx, set_idx - 1)
                    if max_i is not None and alt_deg[max_i] is not None:
                        max_el = float(alt_deg[max_i])
                        max_time = self._time_from_tt(tt[max_i])
            else:
                if rises.size and (rises > now_idx).any():
                    rise_idx = int(rises[rises > now_idx][0])
                    aos_time = self._interpolate_crossing(times, clearance, rise_idx - 1, rise_idx, 0.0)
                    next_gaps = gaps[gaps > rise_idx]
                    last = int(next_gaps[0]) if next_gaps.size else tt.size
                    current_sets = sets_[(sets_ > rise_idx) & (sets_ < last)]
                    if current_sets.size:
                        set_idx = int(current_sets[0])
                        los_time = self._interpolate_crossing(times, clearance, set_idx - 1, set_idx, 0.0)
                        dur_s = (los_time.tt - aos_time.tt) * 86400.0
                        max_i = self._argmax_safe(alt_deg, rise_idx, set_idx - 1)
                        if max_i is not None and alt_deg[max_i] is not None:
                            max_el = float(alt_deg[max_i])
                            max_time = self._time_from_tt(tt[max_i])

            return {
                'visible_now': visible_now,
                'el_now_deg': el_now,
                'pass_status': pass_status,
                'aos_utc': self._fmt_time_utc(aos_time) if (aos_time is not None) else None,
                'next_aos_utc': self._fmt_time_utc(next_aos),
                'los_utc': self._fmt_time_utc(los_time) if (los_time is not None) else None,
                'dur_str': self._fmt_duration(dur_s) if (dur_s is not None) else None,
                'max_el_deg': max_el,
                'max_el_time_utc': self._fmt_time_utc(max_time) if (max_time is not None) else None,
                # numériques
                'aos_tt': float(aos_time.tt) if (aos_time is not None) else None,
                'next_aos_tt': float(next_aos.tt) if next_aos is not None else None,
                'los_tt': float(los_time.tt) if (los_time is not None) else None,
                'max_tt': float(max_time.tt) if (max_time is not None) else None,
            }

        except Exception as e:
            if self.logger:
                self.logger.debug(f"[Ephemeris] pass-info fallback for {name}: {e}")
            fallback = self._empty_pass_info()
            try:
                if getattr(self, "horizon_profile", None) is None:
                    az_now, el_now = None, self._altitude_now(obj_type, name, t_now)
                else:
                    azimuths, elevations = self._az_el_series(obj_type, name, t_now)
                    az_now = azimuths[0] if len(azimuths) else None
                    el_now = elevations[0] if len(elevations) else None
                fallback.update(self.visibility_at(az_now, el_now), el_now_deg=el_now)
            except Exception as exc:
                if self.logger:
                    self.logger.debug("[Ephemeris] no fallback position for %s: %s", name, exc)
            return fallback

    # ---------- Helpers altitude ----------
    def _ensure_vector_time(self, times):
        try:
            tt = np.atleast_1d(np.array(times.tt, dtype=float))
            if tt.size >= 2:
                return times
            ts = self.observer.timescale
            base = float(tt.reshape(()))
            return ts.tt_jd(np.array([base, base + 1.0 / 86400.0], dtype=float))  # +1s
        except Exception:
            return times

    def _altitude_series(self, obj_type: str, name: str, times):
        if custom := lookup(self, name):
            return self.custom_targets.series(self, custom, times)[1]
        times = self._ensure_vector_time(times)
        n = int(np.size(getattr(times, 'tt', [])))
        vantage = self._vantage()

        try:
            if obj_type == "Artificial Satellite":
                sat = self._resolve_sat(name)
                if sat is not None and self.observer.topocentric is not None:
                    topo = (sat - self.observer.topocentric).at(times)
                    alt, _, _ = topo.altaz()
                    vals = np.atleast_1d(alt.degrees).astype(float)
                    return self._normalize_series(vals.tolist(), n)

            elif obj_type == "Solar System":
                target = self._resolve_ss_body(name)
                if target is not None and vantage is not None:
                    app = vantage.at(times).observe(target).apparent()
                    alt, _, _ = app.altaz()
                    vals = np.atleast_1d(alt.degrees).astype(float)
                    return self._normalize_series(vals.tolist(), n)

            elif obj_type == "Star":
                star = self._resolve_star(name)
                if star is not None and vantage is not None:
                    app = vantage.at(times).observe(star).apparent()
                    alt, _, _ = app.altaz()
                    vals = np.atleast_1d(alt.degrees).astype(float)
                    return self._normalize_series(vals.tolist(), n)

            elif obj_type == "Radio Source":
                star = self._fixed_direction_star(obj_type, name)
                if star is not None and vantage is not None:
                    app = vantage.at(times).observe(star).apparent()
                    alt, _, _ = app.altaz()
                    vals = np.atleast_1d(alt.degrees).astype(float)
                    return self._normalize_series(vals.tolist(), n)

            elif obj_type == "Spacecraft":
                # Horizons and SPICE targets vary with time, so sample each requested instant.
                tt = np.atleast_1d(np.array(times.tt, dtype=float))
                out: List[Optional[float]] = []
                for jd in tt:
                    try:
                        t = self._time_from_tt(jd)
                        star = self._spacecraft_catalog_star(name, t=t)
                        if star is None:
                            star, _ = self._spacecraft_spice_star(name, t)
                        if star is None or vantage is None:
                            out.append(None); continue
                        app = vantage.at(t).observe(star).apparent()
                        alt, _, _ = app.altaz()
                        out.append(float(alt.degrees))
                    except Exception:
                        out.append(None)
                return self._normalize_series(out, n)

        except Exception as e:
            if self.logger:
                self.logger.debug(f"[Ephemeris] vector alt series failed ({obj_type} {name}): {e}")

        return self._altitude_series_scalar(obj_type, name, times, n)

    def _altitude_series_scalar(self, obj_type: str, name: str, times, n_expected: int):
        tt = np.atleast_1d(np.array(times.tt, dtype=float))
        out: List[Optional[float]] = []
        for jd in tt:
            t = self._time_from_tt(jd)
            alt_deg: Optional[float] = None
            try:
                if obj_type == "Artificial Satellite":
                    sat = self._resolve_sat(name)
                    if sat is not None and self.observer.topocentric is not None:
                        topo = (sat - self.observer.topocentric).at(t)
                        alt, _, _ = topo.altaz()
                        alt_deg = float(alt.degrees)
                elif obj_type == "Star":
                    vantage = self._vantage()
                    star = self._resolve_star(name)
                    if star is not None and vantage is not None:
                        app = vantage.at(t).observe(star).apparent()
                        alt, _, _ = app.altaz()
                        alt_deg = float(alt.degrees)
                elif obj_type == "Solar System":
                    vantage = self._vantage()
                    target = self._resolve_ss_body(name)
                    if target is not None and vantage is not None:
                        app = vantage.at(t).observe(target).apparent()
                        alt, _, _ = app.altaz()
                        alt_deg = float(alt.degrees)
                elif obj_type == "Radio Source":
                    vantage = self._vantage()
                    star = self._resolve_radio_source(name)
                    if star is not None and vantage is not None:
                        app = vantage.at(t).observe(star).apparent()
                        alt, _, _ = app.altaz()
                        alt_deg = float(alt.degrees)
                elif obj_type == "Spacecraft":
                    # Fallback déjà couvert dans la voie “scalaire” ci-dessus via boucle
                    pass
            except Exception:
                alt_deg = None
            out.append(alt_deg)

        return self._normalize_series(out, n_expected)

    def _altitude_now(self, obj_type: str, name: str, t):
        if custom := lookup(self, name):
            return self.custom_targets.pose(self, custom, t)["el"]
        try:
            if obj_type == "Artificial Satellite":
                sat = self._resolve_sat(name)
                if sat is not None and self.observer.topocentric is not None:
                    topo = (sat - self.observer.topocentric).at(t)
                    alt, _, _ = topo.altaz()
                    return float(alt.degrees)
            elif obj_type == "Star":
                vantage = self._vantage()
                star = self._resolve_star(name)
                if star is not None and vantage is not None:
                    app = vantage.at(t).observe(star).apparent()
                    alt, _, _ = app.altaz()
                    return float(alt.degrees)
            elif obj_type == "Solar System":
                vantage = self._vantage()
                target = self._resolve_ss_body(name)
                if target is not None and vantage is not None:
                    app = vantage.at(t).observe(target).apparent()
                    alt, _, _ = app.altaz()
                    return float(alt.degrees)
            elif obj_type in ("Radio Source", "Spacecraft"):
                star = self._fixed_direction_star(obj_type, name, t=t)
                if star is None and obj_type == "Spacecraft":
                    star, _ = self._spacecraft_spice_star(name, t)
                vantage = self._vantage()
                if star is None or vantage is None:
                    return None
                app = vantage.at(t).observe(star).apparent()
                alt, _, _ = app.altaz()
                return float(alt.degrees)
        except Exception:
            return None
        return None

    # ---------- NEW: séries AZ/EL vectorisées ----------
    def _az_el_series(self, obj_type: str, name: str, times):
        """
        Séries vectorisées AZ/EL (en degrés). Retourne (az_list, el_list) de même longueur que times.
        Utilise les mêmes résolutions que _altitude_series. Fallback scalaire si besoin.
        """
        if custom := lookup(self, name):
            return self.custom_targets.series(self, custom, times)
        times = self._ensure_vector_time(times)
        n = int(np.size(getattr(times, 'tt', [])))
        vantage = self._vantage()

        def norm2(a, b, n):
            a = self._normalize_series(a, n)
            b = self._normalize_series(b, n)
            return a, b

        try:
            if obj_type == "Artificial Satellite":
                sat = self._resolve_sat(name)
                if sat is not None and self.observer.topocentric is not None:
                    topo = (sat - self.observer.topocentric).at(times)
                    alt, azm, _ = topo.altaz()
                    az = np.atleast_1d(azm.degrees).astype(float).tolist()
                    el = np.atleast_1d(alt.degrees).astype(float).tolist()
                    return norm2(az, el, n)

            elif obj_type == "Solar System":
                target = self._resolve_ss_body(name)
                if target is not None and vantage is not None:
                    app = vantage.at(times).observe(target).apparent()
                    alt, azm, _ = app.altaz()
                    az = np.atleast_1d(azm.degrees).astype(float).tolist()
                    el = np.atleast_1d(alt.degrees).astype(float).tolist()
                    return norm2(az, el, n)

            elif obj_type == "Star":
                star = self._resolve_star(name)
                if star is not None and vantage is not None:
                    app = vantage.at(times).observe(star).apparent()
                    alt, azm, _ = app.altaz()
                    az = np.atleast_1d(azm.degrees).astype(float).tolist()
                    el = np.atleast_1d(alt.degrees).astype(float).tolist()
                    return norm2(az, el, n)

            elif obj_type == "Radio Source":
                star = self._fixed_direction_star(obj_type, name)
                if star is not None and vantage is not None:
                    app = vantage.at(times).observe(star).apparent()
                    alt, azm, _ = app.altaz()
                    az = np.atleast_1d(azm.degrees).astype(float).tolist()
                    el = np.atleast_1d(alt.degrees).astype(float).tolist()
                    return norm2(az, el, n)

            elif obj_type == "Spacecraft":
                # Scalar path for time-dependent Horizons or SPICE coordinates.
                tt = np.atleast_1d(np.array(times.tt, dtype=float))
                AZ, EL = [], []
                for jd in tt:
                    t = self._time_from_tt(jd)
                    try:
                        star = self._spacecraft_catalog_star(name, t=t)
                        if star is None:
                            star, _ = self._spacecraft_spice_star(name, t)
                        if star is None or vantage is None:
                            AZ.append(None); EL.append(None); continue
                        app = vantage.at(t).observe(star).apparent()
                        alt, azm, _ = app.altaz()
                        AZ.append(float(azm.degrees)); EL.append(float(alt.degrees))
                    except Exception:
                        AZ.append(None); EL.append(None)
                return norm2(AZ, EL, n)

        except Exception as e:
            if self.logger:
                self.logger.debug(f"[Ephemeris] vector az/el failed ({obj_type} {name}): {e}")

        # Fallback scalaire générique
        tt = np.atleast_1d(np.array(times.tt, dtype=float))
        AZ, EL = [], []
        for jd in tt:
            t = self._time_from_tt(jd)
            az = el = None
            try:
                if obj_type == "Artificial Satellite":
                    sat = self._resolve_sat(name)
                    if sat is not None and self.observer.topocentric is not None:
                        topo = (sat - self.observer.topocentric).at(t)
                        alt, azm, _ = topo.altaz()
                        az = float(azm.degrees); el = float(alt.degrees)
                elif obj_type in ("Solar System", "Star", "Radio Source"):
                    vantage = self._vantage()
                    target = None
                    if obj_type == "Solar System":
                        target = self._resolve_ss_body(name)
                    elif obj_type == "Star":
                        target = self._resolve_star(name)
                    else:
                        target = self._resolve_radio_source(name)
                    if target is not None and vantage is not None:
                        app = vantage.at(t).observe(target).apparent()
                        alt, azm, _ = app.altaz()
                        az = float(azm.degrees); el = float(alt.degrees)
            except Exception:
                pass
            AZ.append(az); EL.append(el)
        return self._normalize_series(AZ, len(tt)), self._normalize_series(EL, len(tt))

    # ---------- NEW: construction de la trace AOS→LOS ----------
    def build_pass_track(self, obj_type: str, name: str, t_now, step_s: float = 1.0) -> Dict[str, object]:
        """
        Construit la trace du passage courant (si visible) ou du prochain :
        retourne un dict avec: {'times': Time, 'tt': np.array, 'utc': [str], 'az': [deg], 'el': [deg],
                                'aos_tt': float, 'los_tt': float}
        Lève ValueError si aucun passage AOS→LOS déterminé.
        """
        info = self._compute_pass_info(obj_type, name, t_now)
        aos_tt = info.get('aos_tt')
        los_tt = info.get('los_tt')

        # Cas "always above": visible sans AOS/LOS -> fenêtre courte autour de now
        if info.get('visible_now') and (aos_tt is None or los_tt is None):
            center = float(t_now.tt)
            span_s = 20 * 60.0  # 20 minutes
            ts = self.observer.timescale
            n = max(2, int(round(span_s / max(1.0, float(step_s))))) + 1
            tt = np.linspace(center - span_s/2.0/86400.0, center + span_s/2.0/86400.0, n)
            times = ts.tt_jd(tt)
            az, el = self._az_el_series(obj_type, name, times)
            utc = [self._fmt_time_utc(self._time_from_tt(x)) for x in tt]
            return {'times': times, 'tt': tt, 'utc': utc, 'az': az, 'el': el,
                    'aos_tt': None, 'los_tt': None}

        # Passage normal
        if (aos_tt is None) or (los_tt is None) or (los_tt <= aos_tt):
            raise ValueError("Aucun passage AOS→LOS déterminé")

        ts = self.observer.timescale
        n = max(2, int(round(((los_tt - aos_tt) * 86400.0) / max(1.0, float(step_s))))) + 1
        tt = np.linspace(aos_tt, los_tt, n)
        times = ts.tt_jd(tt)

        az, el = self._az_el_series(obj_type, name, times)
        utc = [self._fmt_time_utc(self._time_from_tt(x)) for x in tt]

        return {'times': times, 'tt': tt, 'utc': utc, 'az': az, 'el': el,
                'aos_tt': aos_tt, 'los_tt': los_tt}

    def build_pass_track_for_key(self, key: str, step_s: float = 1.0) -> Dict[str, object]:
        sel = self._targets.get(key, {})
        obj_type = sel.get('obj_type')
        name = sel.get('name')
        if not obj_type or not name:
            raise ValueError(f"Key '{key}': aucun objet sélectionné")
        t_now = self.observer.timescale.now()
        return self.build_pass_track(obj_type, name, t_now, step_s=step_s)

    # ---------- Utils ----------
    @staticmethod
    def _normalize_series(values: List[Optional[float]], n: int) -> List[Optional[float]]:
        if values is None or n <= 0:
            return []
        if len(values) == n:
            return values
        if len(values) == 1 and n > 1:
            return [values[0]] * n
        if len(values) < n:
            return (values + [None] * n)[:n]
        return values[:n]

    def _interpolate_crossing(self, times, alts, i0: int, i1: int, thr: float):
        try:
            a0 = None if alts[i0] is None else float(alts[i0])
            a1 = None if alts[i1] is None else float(alts[i1])
        except Exception:
            tt = np.atleast_1d(np.array(times.tt, dtype=float))
            return self._time_from_tt(tt[min(i1, len(tt) - 1)])
        if (a0 is None) or (a1 is None) or (a1 == a0):
            tt = np.atleast_1d(np.array(times.tt, dtype=float))
            return self._time_from_tt(tt[min(i1, len(tt) - 1)])
        r = (thr - a0) / (a1 - a0)
        r = max(0.0, min(1.0, r))
        tt = np.atleast_1d(np.array(times.tt, dtype=float))
        t_cross = tt[i0] + r * (tt[i1] - tt[i0])
        return self._time_from_tt(t_cross)

    def _fmt_time_utc(self, t):
        if t is None:
            return None
        try:
            dt = t.utc_datetime()
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return None

    def _fmt_duration(self, seconds):
        if seconds is None or seconds < 0:
            return None
        s = int(round(seconds))
        h, r = divmod(s, 3600)
        m, s = divmod(r, 60)
        return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

    def _time_from_tt(self, tt_scalar):
        ts = self.observer.timescale
        try:
            return ts.tt_jd(float(np.array(tt_scalar).reshape(())))
        except Exception:
            return None

    @staticmethod
    def _argmax_safe(seq: List[Optional[float]], i0: int, i1: int) -> Optional[int]:
        if seq is None:
            return None
        i0 = max(0, int(i0))
        i1 = min(len(seq) - 1, int(i1))
        if i1 < i0:
            return None
        best_i = None
        best_v = None
        for i in range(i0, i1 + 1):
            v = seq[i]
            if v is None:
                continue
            if (best_v is None) or (v > best_v):
                best_v = v
                best_i = i
        return best_i

    def _build_time_array(self, ts, t_now, hours_fwd: float, step_s: float, lookback_s: float):
        step_days = float(step_s) / 86400.0
        start_tt = float(t_now.tt) - float(lookback_s) / 86400.0
        end_tt = float(t_now.tt) + float(hours_fwd) / 24.0

        # Snap the sampling grid to fixed step boundaries so pass maxima do not
        # drift simply because "now" advanced by a few seconds between refreshes.
        start_tt = math.floor(start_tt / step_days) * step_days
        end_tt = math.ceil(end_tt / step_days) * step_days

        tt = np.arange(start_tt, end_tt + (step_days * 0.5), step_days, dtype=float)
        if tt.size < 2:
            tt = np.array([start_tt, start_tt + step_days], dtype=float)
        return ts.tt_jd(tt)

    @staticmethod
    def _empty_pass_info():
        return {
            'visible_now': False,
            'el_now_deg': None,
            'pass_status': None,
            'aos_utc': None,
            'next_aos_utc': None,
            'los_utc': None,
            'dur_str': None,
            'max_el_deg': None,
            'max_el_time_utc': None,
            # numériques (ajouts)
            'aos_tt': None,
            'next_aos_tt': None,
            'los_tt': None,
            'max_tt': None,
        }

    @staticmethod
    def _pass_payload_for_emit(payload: dict) -> dict:
        data = dict(payload or {})
        data.pop('visible_now', None)
        data.pop('el_now_deg', None)
        data.pop('clearance_deg', None)
        data.pop('horizon_el_deg', None)
        data.setdefault('pass_status', None)
        return data

    @staticmethod
    def _next_pass_info_refresh_tt(obj_type: str, payload: dict, now_tt: float) -> float:
        payload = dict(payload or {})
        future_events = [
            float(value)
            for value in (payload.get('aos_tt'), payload.get('los_tt'))
            if isinstance(value, (int, float)) and float(value) > float(now_tt)
        ]
        if future_events:
            return max(future_events) + (2.0 / 86400.0)
        fallback_s = 60.0 if obj_type == "Artificial Satellite" else 300.0
        return float(now_tt) + (fallback_s / 86400.0)


class _CachedBrowseEphemeris(EphemerisService):
    """Reuse the pointing and pass math with cache-only resolvers and a fixed observer."""

    def __init__(self, live: EphemerisService, object_type: str):
        self.logger = None
        self.observer = SimpleNamespace(
            topocentric=getattr(live.observer, "topocentric", None),
            timescale=getattr(live.observer, "timescale", None),
        )
        self.horizon_profile = getattr(live, "horizon_profile", None)
        self.planets = live.planets
        self._tle_repo = live._tle_repo
        self._rs_catalog = live._rs_catalog
        self._sc_repo = live._sc_repo
        self.custom_targets = getattr(live, "custom_targets", None)
        self._live_range_rate_cache = getattr(live, "_live_range_rate_cache", None)
        self._occultation_cache = getattr(live, "_occultation_cache", None)
        self._precision_cache = getattr(live, "_precision_cache", None)
        self._hip_df = live._cached_hipparcos() if object_type == "Star" else None
        self._star_cache = {}
        self._radio_cache = {}

    def _resolve_sat(self, name):
        return self.cached_satellite(name)

    def _altitude_series(self, obj_type, name, times):
        if obj_type == "Spacecraft" and not lookup(self, name):
            return self.cached_spacecraft_az_el(name, times)[1]
        return super()._altitude_series(obj_type, name, times)

    def _altitude_now(self, obj_type, name, t):
        if obj_type == "Spacecraft" and not lookup(self, name):
            return self.cached_spacecraft_az_el(name, t)[1][0]
        return super()._altitude_now(obj_type, name, t)

    def _az_el_series(self, obj_type, name, times):
        if obj_type == "Spacecraft" and not lookup(self, name):
            return self.cached_spacecraft_az_el(name, times)
        return super()._az_el_series(obj_type, name, times)

    def pointing(self, obj_type, name, *, include_pass):
        result = {"object_type": obj_type, "name": name, "az": None, "el": None, "visible_now": None}
        if self.observer.topocentric is None or self.observer.timescale is None:
            return {**result, "data_error": "No observer location"}
        now = self.observer.timescale.now()
        if lookup(self, name):
            result.update(self._compute_payload(obj_type, name, now))
            if result.get("data_error"):
                return result
            az, el = result["az"], result["el"]
        elif obj_type == "Spacecraft":
            result.update(self._occultation_payload(name, now))
            precise = self._precise_spacecraft_payload(name, now)
            result.update(precise)
            if "az" in precise:
                az, el = precise["az"], precise["el"]
            else:
                azimuths, elevations = self.cached_spacecraft_az_el(name, now)
                az, el = azimuths[0], elevations[0]
        else:
            payload = self._compute_payload(obj_type, name, now)
            az, el = payload["az"], payload["el"]
        if az is None or el is None or not (np.isfinite(az) and np.isfinite(el)):
            return {**result, "data_error": "No cached ephemeris covers this time"}
        result.update(az=az, el=el, data_error=None)
        result.update(self.visibility_at(az, el))
        if include_pass:
            result.update(self._pass_payload_for_emit(self._compute_pass_info(obj_type, name, now)))
        return result
