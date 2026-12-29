from types import SimpleNamespace

import numpy as np
import pytest
from skyfield.api import EarthSatellite, load, wgs84

from antrack.tracking.custom_objects import CustomObject
from antrack.tracking.custom_tracking import CustomTargets, KAMO
from antrack.tracking.pass_predictions import PassWindow, build_window_track, forecast_passes


@pytest.fixture
def service(tmp_path):
    return SimpleNamespace(
        observer=SimpleNamespace(timescale=load.timescale(builtin=True), topocentric=wgs84.latlon(48, 7.5)),
        custom_targets=CustomTargets(tmp_path / "settings.json", None),
    )


def test_short_csv_window_uses_actual_epochs_without_extrapolating(tmp_path, service):
    source = tmp_path / "short.csv"
    source.write_text(
        "UTC,RA_hms,DEC_dms\n"
        "2026-12-29T12:00:20Z,23:59:00,+80:00:00\n"
        "2026-12-29T12:00:30Z,00:00:00,+82:00:00\n"
        "2026-12-29T12:00:50Z,00:01:00,+80:00:00\n",
        encoding="utf-8",
    )
    obj = CustomObject("Short window", "Star", "csv", csv_path=str(source))
    service.custom_targets.store.save(obj)
    target = obj.category, obj.query
    ts = service.observer.timescale
    now = ts.utc(2026, 12, 29, 12)
    forecast = forecast_passes(service, target, now, 1)
    assert forecast.coverage == "partial"
    assert (forecast.coverage_start_tt - now.tt) * 86400 == pytest.approx(20, abs=0.001)
    assert (forecast.coverage_end_tt - now.tt) * 86400 == pytest.approx(50, abs=0.001)
    window, = forecast.windows
    assert window.aos_tt is None and window.los_tt is None
    track = build_window_track(service, target, now, window, 1.0)
    assert min(track["el"]) > 0
    assert forecast_passes(service, target, ts.utc(2026, 12, 30), 1).coverage == "missing"


def test_removed_object_cannot_reappear_under_display_category(service):
    now = service.observer.timescale.utc(2026, 12, 29)
    obj = CustomObject("Transient", "Star", "azel", az_deg=15, el_deg=25)
    service.custom_targets.store.save(obj)
    target = obj.category, obj.query
    seen = []

    def series(_service, definition, times, *, forecast):
        assert forecast and definition == obj
        if not seen:
            service.custom_targets.store.delete(obj.query)
        seen.append(len(times))
        return [15] * len(times), [25] * len(times)

    service.custom_targets.series = series
    result = forecast_passes(service, target, now, 7)
    assert result.coverage == "missing" and not result.windows
    assert forecast_passes(service, target, now, 1).coverage == "missing"
    window = PassWindow(now.tt, now.tt + 0.1, None, None, None, None)
    assert build_window_track(service, target, now, window, 1) == {}


def test_expiring_norad_uses_satellite_events_and_does_not_invent_los(service):
    ts = service.observer.timescale
    satellite = EarthSatellite(
        "1 25544U 98067A   24128.16060821  .00016717  00000+0  30104-3 0  9990",
        "2 25544  51.6393 160.4574 0003580  43.9095  66.1830 15.50969097451803",
        ts=ts,
    )
    service.cached_satellite = lambda name: satellite if name == "25544" else None
    now = ts.utc(2024, 5, 7, 12)
    original = forecast_passes(service, ("Artificial Satellite", "25544"), now, 1)
    first = next(window for window in original.windows if window.first_tt > now.tt)
    deadline = ts.tt_jd((first.first_tt + first.last_tt) / 2)
    obj = CustomObject("Temporary ISS", "Spacecraft", "norad", target_id="25544",
                       expires_utc=deadline.utc_datetime().isoformat())
    service.custom_targets.store.save(obj)
    target = obj.category, obj.query
    report = forecast_passes(service, target, now, 30)
    assert report.coverage == "partial" and report.tle_extrapolation
    window = report.windows[-1]
    assert window.aos_tt == pytest.approx(first.aos_tt, rel=0, abs=1 / 86400)
    assert window.los_tt is None
    assert deadline.tt - 0.001 / 86400 <= window.last_tt < deadline.tt
    assert forecast_passes(service, target, deadline, 1).coverage == "missing"


def test_horizons_alias_uses_precision_epochs_and_occultations(service):
    now = service.observer.timescale.utc(2026, 12, 29)
    peak = float(now.tt) + 35 / 86400

    def coordinates(name, times, *, forecast, pass_search):
        assert name == KAMO.query and forecast and pass_search
        return np.full_like(times.tt, 75.0), np.where(abs(times.tt - peak) < 1 / 86400, 25.0, -5.0)

    service.spacecraft_precision_epochs = lambda name, left, right: [peak] if left <= peak <= right else []
    service.cached_spacecraft_az_el = coordinates
    service.cached_occultations = lambda name, times: [False] * len(times)
    target = KAMO.category, KAMO.query
    window, = forecast_passes(service, target, now, 1).windows
    assert window.peak_tt == peak
    track = build_window_track(service, target, now, window, 1)
    assert track["occulted"] == [False] * len(track["el"])
