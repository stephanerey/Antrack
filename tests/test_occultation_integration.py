from datetime import datetime, timedelta, timezone
from threading import Event, get_ident
from types import SimpleNamespace

import numpy as np
import pytest
from PyQt5.QtWidgets import QApplication, QGroupBox, QLabel, QPushButton, QWidget
from skyfield.api import load

from antrack.gui.calibration_ui import CalibrationUiMixin, _PreviewInputs
from antrack.gui.tracking_ui import TrackingUiMixin
from antrack.tracking import ephemeris_service
from antrack.tracking.doppler import doppler_payload
from antrack.tracking.ephemeris_service import EphemerisService
from antrack.tracking.horizons import _datetime_to_jd
from antrack.tracking.pass_predictions import PassWindow
from antrack.tracking.pass_trackability import PreviewLimits


TARGET = ("Spacecraft", "Mars Reconnaissance Orbiter")
UTC = timezone.utc


@pytest.fixture
def qt_application(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def test_selected_target_shows_three_doppler_factors_and_signed_radial_velocity(qt_application):
    class TargetPanel(QGroupBox, TrackingUiMixin):
        pass

    panel = TargetPanel()
    panel.groupBox_SelectedTarget = panel
    panel.pushButton_antenna_track = QPushButton(panel)
    panel._setup_selected_target_groupbox()

    when = datetime(2026, 12, 16, tzinfo=UTC)
    terms = doppler_payload(when, -24.0, is_spacecraft=True, primary_name="Mars",
                            planet_rate_km_s=-19.0, spacecraft_rate_km_s=-5.0)
    try:
        panel._update_doppler_details({"object_type": "Spacecraft", "doppler": terms})
        assert [title.text() for title, _ in panel._spacecraft_doppler_rows] == ["Observer – Planet", "Spacecraft – Planet"]
        assert all(not value.isHidden() for _, value in panel._spacecraft_doppler_rows)
        assert panel.target_doppler_title.text() == "Observer – Spacecraft"
        assert panel.target_doppler_label.text() == format(terms["factor"], ".10f")
        assert panel.target_doppler_planet_label.text() == format(terms["planet"]["factor"], ".10f")
        assert panel.target_doppler_probe_label.text() == format(terms["spacecraft"]["factor"], ".10f")
        assert panel.target_radial_velocity_label.text() == "-24.000000 km/s"

        total_only = doppler_payload(when, 2.5, is_spacecraft=True)
        panel._update_doppler_details({"object_type": "Spacecraft", "doppler": total_only})
        assert panel.target_radial_velocity_label.text() == "+2.500000 km/s"
        assert panel.target_doppler_planet_label.text() == "—"
        assert panel.target_doppler_probe_label.text() == "—"

        panel._update_doppler_details({"object_type": "Star"})
        assert all(value.isHidden() for _, value in panel._spacecraft_doppler_rows)
        assert panel.target_doppler_title.text() == "Doppler factor"
        assert panel.target_radial_velocity_label.text() == "—"
    finally:
        panel.close()


@pytest.fixture
def service(tmp_path, monkeypatch):
    spacecraft = tmp_path / "spacecraft"
    spacecraft.mkdir()
    (spacecraft / "spacecrafts.txt").write_text(
        "Name,RA_hms,Dec_dms,Horizons_ID\nMars Reconnaissance Orbiter,10:13:56.5,+13:21:22.7,-74\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ephemeris_service, "TLERepository", lambda **_: None)
    monkeypatch.setattr(ephemeris_service, "RadioSourceCatalog", lambda *_, **__: SimpleNamespace(refresh=lambda **_: None))
    monkeypatch.setattr(EphemerisService, "schedule_data_refresh", lambda _self: False)
    monkeypatch.setattr(EphemerisService, "cached_spacecraft_az_el", lambda self, name, times, **_: (
        [125.0] * np.size(times.tt), [40.0] * np.size(times.tt),
    ))
    timescale = load.timescale(builtin=True)
    observer = SimpleNamespace(longitude=7.5, latitude=48.0, altitude=200, timescale=timescale)
    manager = SimpleNamespace(start_thread=lambda *_: None)
    service = EphemerisService(
        manager, observer, object(), tle_dir=str(tmp_path / "tle"), radiosrc_dir=str(tmp_path / "radio"),
        spacecraft_dir=str(spacecraft),
    )
    monkeypatch.setattr(service, "_compute_payload", lambda *_: {"az": 125.0, "el": 40.0})
    monkeypatch.setattr(service, "_compute_pass_info", lambda *_: service._empty_pass_info())
    monkeypatch.setattr(service._sc_repo.horizons, "queue_tracks", lambda *_, **__: None)
    try:
        yield service
    finally:
        service.close_spacecraft_refresh()


def _fixture_response(start):
    rows = "\n".join(
        f"{(start + timedelta(minutes=index)).timestamp() / 86400.0 + 2440587.5:.9f}, , , 1.3, {code},"
        for index, code in enumerate(("*", "*", "O", "U", "t", "t"))
    )
    return (
        "Target body name: Mars Reconnaissance Orbiter (spacecraft) (-74) {source: MRO_MERGED}\n"
        "Target primary  : Mars\nCenter body name: Earth (399)\nCenter geodetic : 7.5, 48.0, .200\n"
        "Date_________JDUT, , , ang-sep, vis.,\n"
        f"$$SOE\n{rows}\n$$EOE\n"
    )


def test_real_queue_feeds_primary_target_details_and_pass_preview(qt_application, service, monkeypatch):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    running = Event()
    release = Event()
    requests = []
    caller = get_ident()
    client = service._sc_repo.horizons

    def request(params):
        requests.append((get_ident(), params["QUANTITIES"]))
        running.set()
        assert release.wait(5)
        if params["QUANTITIES"] == "1,4,20":
            rows = [
                f"{_datetime_to_jd(now + timedelta(seconds=seconds))}, ,m,270,-16,91,44,0.01,2.5,"
                for seconds in range(20, 281, 10)
            ]
            return "\n".join(["$$SOE", *rows, "$$EOE"])
        return _fixture_response(now)

    monkeypatch.setattr(client, "_request", request)
    service.start_object("primary", *TARGET)
    payloads = []
    service.pose_updated.connect(lambda _key, payload: payloads.append(payload))
    selected = service._snapshot_active_targets()["primary"]
    timescale = service.observer.timescale

    def timestamp(seconds):
        return timescale.from_datetime(now + timedelta(seconds=seconds))

    try:
        service._step_object("primary", selected, t_now=timestamp(30))
        assert running.wait(5)
        assert payloads[-1]["occultation_state"] == "unknown"
        assert requests[0][0] != caller
    finally:
        release.set()
    service._spacecraft_geometry_executor.submit(lambda: None).result(timeout=5)
    assert [quantity for _, quantity in requests] == ["12", "1,4,20"]
    assert all(thread != caller for thread, _ in requests)

    for seconds in (30, 90, 150, 210, 270):
        service._step_object("primary", selected, t_now=timestamp(seconds))
    published = payloads[-5:]
    assert [item["occultation_state"] for item in published] == ["clear", "transition", "occulted", "transition", "clear"]
    assert {item["occulting_body"] for item in published} == {"Mars"}
    assert all(item["doppler"]["radial_velocity_km_s"] == 2.5 for item in published)

    page = QWidget()
    value = QLabel(page)
    details = SimpleNamespace(
        _spacecraft_detail_rows=((QLabel("Occultation", page), value),),
        target_occultation_label=value,
        target_occultation_event_label=QLabel(page),
        target_trajectory_label=QLabel(page),
        format_event_time_for_ui=lambda value: value,
    )
    TrackingUiMixin._update_spacecraft_details(details, published[2])
    assert value.text() == "Occulted by Mars"
    assert "JPL Horizons" in value.toolTip()
    assert details.target_occultation_event_label.text().startswith("Egress ~")
    TrackingUiMixin._update_spacecraft_details(details, published[3])
    assert value.text() == "Transition"
    assert "Egress bracket" in value.toolTip()
    TrackingUiMixin._update_spacecraft_details(details, {"object_type": "Star"})
    assert value.isHidden()
    page.close()

    first, last = timestamp(30), timestamp(270)
    window = PassWindow(first.tt, last.tt, first.tt, last.tt, timestamp(150).tt, 40.0)
    result = CalibrationUiMixin._build_calibration_track(
        SimpleNamespace(), 30.0, TARGET, 1, window, Event(), inputs=_PreviewInputs(service, None, PreviewLimits()),
    )
    assert result.track["occulted"][::2] == [False, None, True, None, False]
    assert result.track["occulted"][1] is False
    assert result.track["occulted"][3] is True
    assert result.track["occulted"][7] is False
    assert any(row.state == "Blocked" and row.reason == "Occulted" for row in result.trackability)
    assert any(row.state == "Unknown" for row in result.trackability)
    assert [quantity for _, quantity in requests] == ["12", "1,4,20"]


def test_close_during_real_worker_fetch_discards_late_occultation(service, monkeypatch):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    client = service._sc_repo.horizons
    running = Event()
    release = Event()
    completed = Event()
    jobs = service._spacecraft_geometry_executor

    def request(_params):
        running.set()
        try:
            assert release.wait(5)
            return _fixture_response(now)
        finally:
            completed.set()

    monkeypatch.setattr(client, "_request", request)
    service.queue_spacecraft_refresh([TARGET[1]])
    try:
        assert running.wait(5)
        service.close_spacecraft_refresh()
        assert not completed.is_set()
        assert service._occultation_cache.state_at(TARGET[1], now).status == "unknown"
    finally:
        release.set()
    jobs.shutdown(wait=True)

    assert service._occultation_cache.state_at(TARGET[1], now).status == "unknown"
    assert not list(client.cache_dir.glob("occultation_*.csv"))
