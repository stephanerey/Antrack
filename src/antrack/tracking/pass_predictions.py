"""Read-only pass forecasts and horizon geometry for a selected target."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import datetime
from math import ceil, inf, isfinite, nextafter

import numpy as np

from antrack.tracking.custom_tracking import lookup


SECONDS_PER_DAY = 86_400.0
FORECAST_DAYS = (1, 2, 5, 7, 30, 365)
FORECAST_MARGIN_DAYS = 1.0
_SATELLITE_BLOCK_DAYS = 7.0
_SATELLITE_OVERLAP_DAYS = 1.0 / 24.0
_SATELLITE_HORIZON_STEP_S = 5.0
_SAMPLES_PER_DAY = 720
_SAMPLE_BLOCK_INTERVALS = 2048


@dataclass(frozen=True, slots=True)
class PassWindow:
    first_tt: float
    last_tt: float
    aos_tt: float | None
    los_tt: float | None
    peak_tt: float | None
    peak_elevation_deg: float | None

    @property
    def duration_s(self) -> float | None:
        if self.aos_tt is None or self.los_tt is None:
            return None
        return (self.los_tt - self.aos_tt) * SECONDS_PER_DAY


@dataclass(frozen=True, slots=True)
class PassForecast:
    windows: tuple[PassWindow, ...]
    coverage: str
    coverage_start_tt: float | None = None
    coverage_end_tt: float | None = None
    tle_extrapolation: bool = False


@dataclass(slots=True)
class _Coverage:
    first: float | None = None
    last: float | None = None
    complete: bool = True

    def add(self, tt: np.ndarray, valid: np.ndarray) -> None:
        self.complete &= bool(valid.all())
        available = np.flatnonzero(valid)
        if available.size:
            if self.first is None:
                self.first = float(tt[available[0]])
            self.last = float(tt[available[-1]])


def _check_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise CancelledError()


def horizon_elevations(horizon_profile, azimuth_deg) -> np.ndarray:
    """Return the effective horizon at each azimuth, in degrees."""
    azimuth = np.asarray(azimuth_deg, dtype=float)
    if horizon_profile is None:
        return np.zeros(azimuth.shape, dtype=float)
    valid = np.isfinite(azimuth)
    elevation = horizon_profile.elevations_at(np.where(valid, azimuth, 0.0))
    return np.where(valid, np.maximum(elevation, 0.0), np.nan)


def _prediction_target(service, target):
    """Keep one immutable definition across all blocks of a forecast."""
    obj = lookup(service, target[1])
    if obj is None:
        kind = "Missing" if target[1].startswith("user:") else target[0]
        return kind, target[1], None
    if obj.source == "norad":
        return "Artificial Satellite", obj.target_id, obj
    kind = "Spacecraft" if obj.source == "horizons" else "Custom"
    return kind, obj.query, obj


def _valid_until(service, obj) -> float:
    if obj is None or not obj.expires_utc:
        return inf
    expiry = service.observer.timescale.from_datetime(datetime.fromisoformat(obj.expires_utc))
    # A validity deadline is exclusive and is not a LOS event.
    return nextafter(float(expiry.tt), -inf)


def forecast_passes(
    service,
    target: tuple[str, str],
    now,
    days: int,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> PassForecast:
    """Find passes in the chosen range, including one already in progress."""
    if days not in FORECAST_DAYS:
        raise ValueError("Unsupported forecast range")
    _check_cancelled(cancelled)
    start = float(now.tt)
    end = start + days
    target = _prediction_target(service, target)
    object_type, name, obj = target
    limit = _valid_until(service, obj)
    if object_type == "Missing" or limit <= start:
        return PassForecast((), "missing")
    coverage = _Coverage(complete=end <= limit)
    horizon = getattr(service, "horizon_profile", None)
    tle_extrapolation = object_type == "Artificial Satellite" and days >= 30
    if object_type == "Artificial Satellite":
        satellite = service.cached_satellite(name)
        if satellite is None or service.observer.topocentric is None:
            return PassForecast((), "missing")
        windows = _satellite_forecast(service, satellite, start, min(end, limit), coverage, cancelled, horizon, limit)
    else:
        windows = _sampled_forecast(service, target, start, end, coverage, cancelled, horizon)
    _check_cancelled(cancelled)
    if obj is not None and lookup(service, obj.query) != obj:
        return PassForecast((), "missing")
    available = "missing" if coverage.first is None else "complete" if coverage.complete else "partial"
    return PassForecast(
        tuple(window for window in _merge_windows(windows) if window.last_tt >= start and window.first_tt <= end),
        available,
        coverage.first,
        coverage.last,
        tle_extrapolation,
    )


def _csv_grid(service, obj, start, end, coverage) -> np.ndarray:
    """Include actual CSV epochs, even for passes shorter than the two-minute grid."""
    table = service.custom_targets.csv.get(obj)
    if table is None:
        return np.empty(0)
    ts = service.observer.timescale
    tt = np.asarray(ts.from_datetimes(table.epochs).tt)
    coverage.complete &= bool(tt[0] <= start and tt[-1] >= end)
    # Float Julian dates can round a few microseconds outside a table's endpoints.
    if ts.tt_jd(tt[0]).utc_datetime() < table.start:
        tt[0] = nextafter(tt[0], inf)
    if ts.tt_jd(tt[-1]).utc_datetime() > table.end:
        tt[-1] = nextafter(tt[-1], -inf)
    left = max(tt[0], start - FORECAST_MARGIN_DAYS)
    right = min(tt[-1], end + FORECAST_MARGIN_DAYS, _valid_until(service, obj))
    if right <= left or right < start or left > end:
        return np.empty(0)
    grid = np.linspace(left, right, ceil((right - left) * _SAMPLES_PER_DAY) + 1)
    knots = np.r_[tt, start, end]
    return np.union1d(grid, knots[(knots >= left) & (knots <= right)])


def _sampled_forecast(service, target, start, end, coverage, cancelled, horizon) -> list[PassWindow]:
    object_type, name, obj = target
    first_tt = start - FORECAST_MARGIN_DAYS
    intervals = round((end + FORECAST_MARGIN_DAYS - first_tt) * _SAMPLES_PER_DAY)
    grid = None
    if obj is not None and obj.source == "csv":
        grid = _csv_grid(service, obj, start, end, coverage)
        intervals = len(grid) - 1
    windows = []
    for first in range(0, intervals, _SAMPLE_BLOCK_INTERVALS):
        _check_cancelled(cancelled)
        last = min(intervals, first + _SAMPLE_BLOCK_INTERVALS)
        # Neighboring blocks share one sample, including when that sample is missing.
        tt = grid[first:last + 1] if grid is not None else first_tt + np.arange(first, last + 1) / _SAMPLES_PER_DAY
        if object_type == "Spacecraft" and (precision_epochs := getattr(service, "spacecraft_precision_epochs", None)) is not None:
            extra = precision_epochs(name, float(tt[0]), float(tt[-1]))
            if len(extra):
                tt = np.union1d(tt, extra)
        times = service.observer.timescale.tt_jd(tt)
        if obj is not None:
            azimuth, values = service.custom_targets.series(service, obj, times, forecast=True)
        elif object_type == "Spacecraft":
            azimuth, values = service.cached_spacecraft_az_el(name, times, forecast=True)
        elif horizon is not None:
            azimuth, values = service._az_el_series(object_type, name, times)
        else:
            azimuth = None
            values = service._altitude_series(object_type, name, times)
        _check_cancelled(cancelled)
        altitude = np.asarray(values, dtype=float).reshape(-1)
        if altitude.shape != tt.shape:
            altitude = np.full_like(tt, np.nan)
        clearance = altitude if horizon is None else altitude - horizon_elevations(horizon, azimuth)
        required = (tt >= start) & (tt <= end)
        coverage.add(tt[required], np.isfinite(clearance[required]))
        windows.extend(_sampled_windows(tt, clearance, altitude))
    return windows


def _satellite_forecast(service, satellite, start, end, coverage, cancelled, horizon, limit=inf) -> list[PassWindow]:
    ts = service.observer.timescale
    orbit = satellite - service.observer.topocentric
    windows = []
    for index in range(ceil((end - start) / _SATELLITE_BLOCK_DAYS)):
        _check_cancelled(cancelled)
        left = start + index * _SATELLITE_BLOCK_DAYS
        right = min(end, left + _SATELLITE_BLOCK_DAYS)
        # Check whether the propagator can still produce geometry, e.g. after orbital decay.
        tt = np.linspace(left, right, ceil(right - left) + 1)
        altitude, _, _ = orbit.at(ts.tt_jd(tt)).altaz()
        valid = np.isfinite(altitude.degrees)
        coverage.add(tt, valid)
        if valid.all():
            # Overlap event searches so cuts at block boundaries do not truncate a pass.
            query_left = left - (FORECAST_MARGIN_DAYS if left == start else _SATELLITE_OVERLAP_DAYS)
            query_right = right + (FORECAST_MARGIN_DAYS if right == end else _SATELLITE_OVERLAP_DAYS)
            spans = [(query_left, min(limit, query_right))]
        else:
            edges = np.flatnonzero(np.diff(np.r_[False, valid, False]))
            spans = [(float(tt[first]), float(tt[after - 1])) for first, after in edges.reshape(-1, 2)]
        for first, last in spans:
            _check_cancelled(cancelled)
            if first < last:
                geometric = _satellite_windows(service, satellite, first, last)
                if horizon is None:
                    windows.extend(geometric)
                else:
                    windows.extend(_masked_satellite_windows(orbit, ts, geometric, horizon, cancelled))
    return windows


def _masked_satellite_windows(orbit, ts, geometric, horizon, cancelled) -> list[PassWindow]:
    windows = []
    step = _SATELLITE_HORIZON_STEP_S / SECONDS_PER_DAY
    for window in geometric:
        # Include a sample just beyond each known geometric crossing to bracket a zero-degree mask.
        left = window.first_tt - step if window.aos_tt is not None else window.first_tt
        right = window.last_tt + step if window.los_tt is not None else window.last_tt
        intervals = max(1, ceil((right - left) / step))
        for first in range(0, intervals, _SAMPLE_BLOCK_INTERVALS):
            _check_cancelled(cancelled)
            last = min(intervals, first + _SAMPLE_BLOCK_INTERVALS)
            tt = left + (right - left) * np.arange(first, last + 1) / intervals
            elevation, azimuth, _ = orbit.at(ts.tt_jd(tt)).altaz()
            altitude = np.asarray(elevation.degrees, dtype=float)
            clearance = altitude - horizon_elevations(horizon, azimuth.degrees)
            windows.extend(_sampled_windows(tt, clearance, altitude))
    return windows


def _merge_windows(windows: list[PassWindow]) -> list[PassWindow]:
    merged: list[PassWindow] = []
    for window in sorted(windows, key=lambda item: item.first_tt):
        if not merged or window.first_tt > merged[-1].last_tt:
            merged.append(window)
            continue
        previous = merged[-1]
        aos = previous.aos_tt
        if aos is None and window.first_tt == previous.first_tt:
            aos = window.aos_tt
        ending = window if window.last_tt >= previous.last_tt else previous
        los = ending.los_tt
        if los is None and window.last_tt == previous.last_tt:
            los = previous.los_tt
        peak = previous
        if window.peak_elevation_deg is not None and (
            previous.peak_elevation_deg is None or window.peak_elevation_deg > previous.peak_elevation_deg
        ):
            peak = window
        merged[-1] = PassWindow(
            previous.first_tt, ending.last_tt, aos, los, peak.peak_tt, peak.peak_elevation_deg,
        )
    return merged


def _satellite_windows(service, satellite, start: float, end: float) -> list[PassWindow]:
    site = service.observer.topocentric
    ts = service.observer.timescale
    times, events = satellite.find_events(site, ts.tt_jd(start), ts.tt_jd(end), altitude_degrees=0.0)
    peaks = times.tt[events == 1]
    altitude, _, _ = (satellite - site).at(ts.tt_jd(np.r_[start, peaks])).altaz()
    peak_elevations = iter(altitude.degrees[1:])
    visible = float(altitude.degrees[0]) >= 0.0
    first = start
    aos = peak_time = peak_elevation = None
    windows = []
    for tt, event in zip(times.tt, events):
        instant = float(tt)
        if event == 0:
            first = aos = instant
            peak_time = peak_elevation = None
            visible = True
        elif event == 1:
            elevation = float(next(peak_elevations))
            if visible and isfinite(elevation) and (peak_elevation is None or elevation > peak_elevation):
                peak_time, peak_elevation = instant, elevation
        elif visible:
            windows.append(PassWindow(first, instant, aos, instant, peak_time, peak_elevation))
            visible = False
    if visible:
        windows.append(PassWindow(first, end, aos, None, peak_time, peak_elevation))
    return windows


def _sampled_windows(tt: np.ndarray, clearance: np.ndarray, altitude: np.ndarray | None = None) -> list[PassWindow]:
    if altitude is None:
        altitude = clearance
    valid = np.isfinite(clearance)
    visible = valid & (clearance >= 0.0)
    edges = np.flatnonzero(np.diff(np.r_[False, visible, False]))
    windows = []
    for first, after in edges.reshape(-1, 2):
        last = after - 1
        aos = _crossing(tt, clearance, first - 1, first) if first and valid[first - 1] else None
        los = _crossing(tt, clearance, last, after) if after < tt.size and valid[after] else None
        peak = first + int(np.argmax(altitude[first:after]))
        windows.append(PassWindow(
            float(tt[first]) if aos is None else aos,
            float(tt[last]) if los is None else los,
            aos,
            los,
            float(tt[peak]),
            float(altitude[peak]),
        ))
    return windows


def _crossing(tt: np.ndarray, altitude: np.ndarray, a: int, b: int) -> float:
    fraction = -altitude[a] / (altitude[b] - altitude[a])
    return float(tt[a] + fraction * (tt[b] - tt[a]))


def build_window_track(service, target: tuple[str, str], now, window: PassWindow, step_s: float) -> dict:
    """Build chart samples for one forecast row, with a bounded point count."""
    current_tt = float(now.tt)
    object_type, name, obj = _prediction_target(service, target)
    if object_type == "Missing":
        return {}
    start, end = window.first_tt, min(window.last_tt, _valid_until(service, obj))
    if window.aos_tt is None or window.los_tt is None:
        start = max(start, current_tt - 600.0 / SECONDS_PER_DAY)
        end = min(end, start + 1200.0 / SECONDS_PER_DAY)
    if end <= start:
        return {}
    count = min(2401, max(2, round((end - start) * SECONDS_PER_DAY / max(1.0, step_s)) + 1))
    tt = np.linspace(start, end, count)
    times = service.observer.timescale.tt_jd(tt)
    if obj is not None and object_type != "Artificial Satellite":
        az, el = service.custom_targets.series(service, obj, times, forecast=True)
    elif object_type == "Spacecraft":
        az, el = service.cached_spacecraft_az_el(name, times, forecast=True)
    elif object_type == "Artificial Satellite":
        satellite = service.cached_satellite(name)
        if satellite is None:
            return {}
        altitude, azimuth, _ = (satellite - service.observer.topocentric).at(times).altaz()
        az, el = azimuth.degrees.tolist(), altitude.degrees.tolist()
    else:
        az, el = service._az_el_series(object_type, name, times)
    if not np.isfinite(np.asarray(el, dtype=float)).any():
        return {}
    horizon = getattr(service, "horizon_profile", None)
    horizon_el = horizon_elevations(horizon, az)
    clearance = np.asarray(el, dtype=float) - horizon_el

    def sample_at(value):
        if value is None or not start <= value <= end:
            return None
        return int(round((value - start) / (end - start) * (count - 1)))

    track = {
        "az": az, "el": el,
        "horizon_el": horizon_el.tolist(), "clearance_el": clearance.tolist(),
        "start_tt": float(tt[0]), "minutes": ((tt - start) * 1440.0).tolist(),
        "aos_idx": sample_at(window.aos_tt), "los_idx": sample_at(window.los_tt),
        "now_idx": sample_at(current_tt), "max_idx": sample_at(window.peak_tt),
    }
    if object_type == "Spacecraft" and (occultation := getattr(service, "cached_occultations", None)) is not None:
        track["occulted"] = occultation(name, times)
    if obj is not None and lookup(service, obj.query) != obj:
        return {}
    return track
