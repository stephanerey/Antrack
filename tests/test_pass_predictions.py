from concurrent.futures import CancelledError
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest
from skyfield.api import EarthSatellite, load, wgs84

from antrack.tracking.horizon import ArtificialHorizon
from antrack.tracking.pass_predictions import (
    _SAMPLE_BLOCK_INTERVALS, _sampled_windows, build_window_track, forecast_passes,
)


def test_sampled_windows_interpolate_and_do_not_fabricate_a_crossing_in_a_data_gap():
    windows = _sampled_windows(np.arange(9.0), np.array([-5, 5, 20, 0, -5, np.nan, 30, 10, -10]))
    first, second = windows
    assert (first.aos_tt, first.los_tt, first.peak_tt, first.peak_elevation_deg) == (0.5, 3.0, 2.0, 20.0)
    assert second.aos_tt is None
    assert second.los_tt == 7.5
    assert second.duration_s is None


def test_satellite_forecast_orders_complete_passes_and_builds_only_selected_trace():
    timescale = load.timescale(builtin=True)
    satellite = EarthSatellite(
        "1 25544U 98067A   24128.16060821  .00016717  00000+0  30104-3 0  9990",
        "2 25544  51.6393 160.4574 0003580  43.9095  66.1830 15.50969097451803",
        ts=timescale,
    )
    site = wgs84.latlon(48.0, 7.5)
    service = SimpleNamespace(observer=SimpleNamespace(timescale=timescale, topocentric=site),
                              cached_satellite=lambda name: satellite)
    now = timescale.utc(2024, 5, 7, 12)
    target = ("Artificial Satellite", "25544")
    one_day = forecast_passes(service, target, now, 1)
    seven_days = forecast_passes(service, target, now, 7)
    assert len(seven_days.windows) > len(one_day.windows) >= 1
    assert one_day.windows[0].aos_tt == pytest.approx(seven_days.windows[0].aos_tt, abs=1 / 86400, rel=0)
    window = seven_days.windows[-1]
    assert window.aos_tt < window.peak_tt < window.los_tt
    track = build_window_track(service, target, now, window, step_s=2.0)
    assert track["now_idx"] is None
    assert track["aos_idx"] == 0
    assert 0 < track["max_idx"] < track["los_idx"] == len(track["el"]) - 1
    assert 0 < window.duration_s < 3600
    masked_service = SimpleNamespace(
        observer=service.observer,
        cached_satellite=service.cached_satellite,
        horizon_profile=ArtificialHorizon(((0, 20),)),
    )
    masked = forecast_passes(masked_service, target, now, 1)
    assert masked.coverage == "complete"
    assert 0 < len(masked.windows) <= len(one_day.windows)
    for visible in masked.windows:
        complete = next(item for item in one_day.windows if item.first_tt < visible.first_tt < item.last_tt)
        assert visible.duration_s < complete.duration_s
        assert visible.peak_elevation_deg >= 20
    masked_track = build_window_track(masked_service, target, now, masked.windows[0], step_s=2.0)
    assert set(masked_track["horizon_el"]) == {20.0}
    assert min(masked_track["clearance_el"]) > -0.05
    assert masked_track["start_tt"] == masked.windows[0].aos_tt
    month = forecast_passes(service, target, now, 30)
    assert len(month.windows) > len(seven_days.windows)
    assert month.coverage == "complete"
    assert month.coverage_start_tt == float(now.tt)
    assert month.coverage_end_tt == float(now.tt) + 30
    assert month.tle_extrapolation
    assert all(left.last_tt <= right.first_tt for left, right in zip(month.windows, month.windows[1:]))


def test_sampled_forecast_uses_mask_for_passes_even_with_constant_geometric_elevation():
    timescale = load.timescale(builtin=True)
    now = timescale.utc(2024, 5, 7)

    def pointing(_type, _name, times):
        phase = (times.tt - now.tt) * 360.0 + 90.0
        return np.mod(phase, 360.0), np.full_like(phase, 20.0)

    service = SimpleNamespace(
        observer=SimpleNamespace(timescale=timescale),
        horizon_profile=ArtificialHorizon(((0, 0), (90, 40), (180, 40), (270, 0))),
        _az_el_series=pointing,
    )
    target = ("Star", "Test")
    forecast = forecast_passes(service, target, now, 1)
    visible, = forecast.windows

    assert forecast.coverage == "complete"
    assert visible.aos_tt == pytest.approx(float(now.tt) + 0.375, rel=0, abs=1e-8)
    assert visible.los_tt == pytest.approx(float(now.tt) + 0.875, rel=0, abs=1e-8)
    assert visible.duration_s == pytest.approx(12 * 3600)
    assert visible.peak_elevation_deg == 20
    chart = build_window_track(service, target, now, visible, 2.0)
    assert chart["horizon_el"][0] == pytest.approx(20)
    assert chart["horizon_el"][-1] == pytest.approx(20)
    assert min(chart["clearance_el"]) >= 0


def test_spacecraft_without_dated_ephemerides_has_missing_coverage():
    timescale = load.timescale(builtin=True)
    service = SimpleNamespace(
        observer=SimpleNamespace(timescale=timescale),
        cached_spacecraft_az_el=lambda name, times, *, forecast: ([None] * len(times), [None] * len(times)),
    )
    forecast = forecast_passes(service, ("Spacecraft", "Unknown"), timescale.utc(2024, 5, 7), 2)
    assert forecast.windows == ()
    assert forecast.coverage == "missing"


def test_year_spacecraft_forecast_streams_blocks_and_keeps_real_coverage_without_false_crossings():
    timescale = load.timescale(builtin=True)
    now = timescale.utc(2024, 5, 7)
    coverage_start = float(now.tt) + 8
    coverage_end = float(now.tt) + 32
    blocks = []

    def spacecraft(name, times, *, forecast):
        assert forecast
        assert name == "BepiColombo"
        blocks.append(len(times))
        tt = times.tt
        elevation = np.where((tt >= coverage_start) & (tt <= coverage_end), 32.0, np.nan)
        return np.full_like(tt, 25.0).tolist(), elevation.tolist()

    service = SimpleNamespace(
        observer=SimpleNamespace(timescale=timescale), cached_spacecraft_az_el=spacecraft,
    )
    target = ("Spacecraft", "BepiColombo")
    forecast = forecast_passes(service, target, now, 365)
    assert len(blocks) > 100
    assert max(blocks) <= _SAMPLE_BLOCK_INTERVALS + 1
    assert forecast.coverage == "partial"
    assert forecast.coverage_start_tt == pytest.approx(coverage_start, abs=1 / 86400, rel=0)
    assert forecast.coverage_end_tt == pytest.approx(coverage_end, abs=1 / 86400, rel=0)
    window, = forecast.windows
    assert window.aos_tt is None
    assert window.los_tt is None
    track = build_window_track(service, target, now, window, 2.0)
    assert set(track["el"]) == {32.0}
    assert track["aos_idx"] is None and track["los_idx"] is None


def test_forecast_stops_after_the_first_in_flight_block_when_cancelled():
    timescale = load.timescale(builtin=True)
    cancelled = Event()
    blocks = []

    def altitude(object_type, name, times):
        blocks.append(len(times))
        cancelled.set()
        return np.zeros(len(times))

    service = SimpleNamespace(observer=SimpleNamespace(timescale=timescale), _altitude_series=altitude)
    with pytest.raises(CancelledError):
        forecast_passes(
            service, ("Star", "Vega"), timescale.utc(2024, 5, 7), 365, cancelled=cancelled.is_set,
        )
    assert blocks == [_SAMPLE_BLOCK_INTERVALS + 1]
