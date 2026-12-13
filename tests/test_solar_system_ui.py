"""Switching the map filter must not display a late result from another filter."""

import os
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QDateTime, QSettings, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from antrack.gui.favorites import FavoriteTargets
from antrack.gui.solar_system_ui import SolarSystemPage
from antrack.tracking.solar_system import SolarTrack, SolarTrajectory


def _wait_until(predicate):
    for _ in range(120):
        if predicate():
            return
        QTest.qWait(10)
    assert predicate()


def test_solar_map_applies_filters_while_data_arrives(tmp_path):
    app = QApplication.instance() or QApplication([])
    favorites = FavoriteTargets(QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat),
                                defaults={"Spacecraft": ["Voyager 1"]})
    started = Event()
    release = Event()

    class Ephemeris:
        planetary_orbits = None

        def planet_tracks(self, epoch):
            return (SolarTrack("Earth", epoch, (1.0, 0.0, 0.0), ()),)

        def spacecraft_track(self, name, epoch):
            if name == "Voyager 1":
                started.set()
                assert release.wait(2)
            return SolarTrack(name, epoch, (20.0, 19.0, 0.2), (), 27.0, 0.99997)

        def spacecraft_trajectory(self, name, epoch):
            return SolarTrajectory(self.spacecraft_track(name, epoch), ((1., 0., 0.), (20., 19., 0.2)),
                                   "history", epoch - timedelta(days=20_000), epoch)

    def catalog(group):
        active = ["Voyager 1", "Voyager 2"]
        return active if group == "Active" else [*active, "Historic Probe"]

    page = SolarSystemPage(Ephemeris(), catalog, favorites)
    page.show()
    try:
        _wait_until(started.is_set)
        page.mode.setCurrentIndex(page.mode.findData("manual"))
        page._items["Voyager 2"].setCheckState(Qt.Checked)
        release.set()
        _wait_until(lambda: page.status.text().startswith("1 of 1 spacecraft shown"))
        assert [track.name for track in page.plot._tracks if track.is_spacecraft] == ["Voyager 2"]
        assert "Estimated geocentric Doppler factor" in page._items["Voyager 2"].toolTip()

        page.mode.setCurrentIndex(page.mode.findData("active"))
        _wait_until(lambda: page.status.text().startswith("2 of 2 spacecraft shown"))
        assert "Historic Probe" not in page._items
        page.extent.setCurrentIndex(page.extent.findData("all"))

        page.mode.setCurrentIndex(page.mode.findData("favorites"))
        assert [track.name for track in page.plot._tracks if track.is_spacecraft] == ["Voyager 1"]
    finally:
        release.set()
        page.dispose()
        page.close()
        app.processEvents()


def test_open_host_centered_orbit_and_return_to_solar_map(tmp_path):
    app = QApplication.instance() or QApplication([])
    favorites = FavoriteTargets(QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat),
                                defaults={"Spacecraft": ["MRO", "Voyager 1"]})
    started = Event()
    release = Event()

    class OrbitEphemeris:
        def primary_for(self, name):
            return SimpleNamespace(name="Mars", id="499") if name == "MRO" else None

        def orbit_track(self, name, epoch, center):
            started.set()
            assert release.wait(2)
            return SimpleNamespace(
                name=name, body_name={"399": "Earth", "499": "Mars", "599": "Jupiter"}[center],
                radius_km=3390.0, altitude_km=280.0,
                pos_xy_km=(3670.0, 0.0), trail_xy_km=((0.0, -3670.0), (3670.0, 0.0)),
                period_s=6720.0 if center == "499" else None, epoch_utc=epoch,
                start_utc=epoch - timedelta(minutes=112), end_utc=epoch,
            )

    class Ephemeris:
        planetary_orbits = OrbitEphemeris()

        def planet_tracks(self, epoch):
            return (SolarTrack("Mars", epoch, (1.5, 0, 0), ()),)

        def spacecraft_track(self, name, epoch):
            return SolarTrack(name, epoch, (1.5, 0, 0), ())

        def spacecraft_trajectory(self, name, epoch):
            return SolarTrajectory(self.spacecraft_track(name, epoch), ((1., 0., 0.), (1.5, 0., 0.)),
                                   "history", epoch - timedelta(days=100), epoch)

    page = SolarSystemPage(Ephemeris(), lambda _group: ("MRO", "Voyager 1"), favorites)
    page.show()
    try:
        _wait_until(lambda: page.status.text().startswith("2 of 2 spacecraft shown"))
        page.spacecraft.setCurrentItem(page._items["MRO"])
        _wait_until(lambda: "MRO · JPL trajectory" in page.status.text())
        body = page.frame.findData("body")
        sun = page.frame.findData("sun")
        assert page.center.itemText(0) == "Automatic · Mars"
        page.frame.setCurrentIndex(body)
        _wait_until(started.is_set)
        assert page._views.currentWidget() == page.orbit_plot

        page.frame.setCurrentIndex(sun)
        release.set()
        _wait_until(lambda: page.status.text().startswith("2 of 2 spacecraft shown"))
        assert page._views.currentWidget() == page.plot

        page.frame.setCurrentIndex(body)
        _wait_until(lambda: "280 km above reference radius" in page.status.text())
        assert "Mars-centered" in page.status.text()
        assert "Estimated period" in page.status.text()
        page.center.setCurrentIndex(page.center.findData("599"))
        _wait_until(lambda: "Jupiter-centered orbital plane" in page.status.text())
        assert "Unbound trajectory" in page.status.text()
        assert "Estimated period" not in page.status.text()
        page.center.setCurrentIndex(0)
        page.spacecraft.setCurrentItem(page._items["Voyager 1"])
        _wait_until(lambda: "Voyager 1 · Earth-centered orbital plane" in page.status.text())
        assert page._views.currentWidget() == page.orbit_plot
        assert page.frame.currentData() == "body"
        assert page.frame.model().item(body).isEnabled()
    finally:
        release.set()
        page.dispose()
        page.close()
        app.processEvents()


def test_date_and_utc_scrubbing_ignore_results_for_prior_epoch(tmp_path):
    app = QApplication.instance() or QApplication([])
    favorites = FavoriteTargets(QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat),
                                defaults={"Spacecraft": ["Voyager 1"]})
    started = Event()
    release = Event()
    recorded = []

    class Ephemeris:
        planetary_orbits = None

        def planet_tracks(self, epoch):
            return (SolarTrack("Earth", epoch, (1.0, 0.0, 0.0), ()),)

        def spacecraft_track(self, name, epoch):
            recorded.append(epoch)
            if len(recorded) == 1:
                started.set()
                assert release.wait(2)
            return SolarTrack(name, epoch, (float(epoch.hour), float(epoch.minute), 0.2), ())

    page = SolarSystemPage(Ephemeris(), lambda _group: ("Voyager 1",), favorites)
    page.show()
    try:
        _wait_until(started.is_set)
        assert not page.epoch_edit.isEnabled()
        page.live.setChecked(False)
        assert page.epoch_edit.isEnabled()
        assert not page._timer.isActive()
        historic = datetime(1979, 3, 5, 12, 34, tzinfo=UTC)
        page.epoch_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(historic.timestamp()), Qt.UTC))
        assert page.time_slider.value() == 12 * 60 + 34
        release.set()
        _wait_until(lambda: page.status.text().startswith("1 of 1 spacecraft shown"))
        assert recorded[-1] == historic
        assert "1979-03-05 12:34:00 UTC" in page._spacecraft_tracks["Voyager 1"].tooltip
        page.time_slider.setValue(12 * 60 + 54)
        assert not page._spacecraft_tracks
        _wait_until(lambda: page.status.text().startswith("1 of 1 spacecraft shown"))
        assert recorded[-1] == historic.replace(minute=54)
        assert page.epoch_edit.time().minute() == 54

        page.live.setChecked(True)
        assert page._timer.isActive()
        assert not page.epoch_edit.isEnabled()
        _wait_until(lambda: page.status.text().startswith("1 of 1 spacecraft shown"))
        assert recorded[-1] > historic
    finally:
        release.set()
        page.dispose()
        page.close()
        app.processEvents()
