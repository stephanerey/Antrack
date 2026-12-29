"""Read-only view of the solar system and spacecraft trajectories."""

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from math import hypot
from threading import Event
from time import monotonic

from PyQt5.QtCore import QDate, QDateTime, QSignalBlocker, Qt, QTime, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDateTimeEdit, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QSlider, QStackedWidget, QVBoxLayout, QWidget,
)

from antrack.gui.planetary_orbit_plot import PlanetaryOrbitPlot
from antrack.gui.solar_system_plot import MapTrack, SolarSystemPlot
from antrack.tracking.planetary_orbit import PLANETARY_CENTERS


_REFRESH_MS = 60_000
_RETRY_SECONDS = 300
_VOYAGERS = ("Voyager 1", "Voyager 2")
_VOYAGER_KEYS = frozenset(name.casefold() for name in _VOYAGERS)
_SPACECRAFT_COLOR = "#ffcc78"
_PLANET_COLORS = {
    "Mercury": "#a7afbb", "Venus": "#e5ba91", "Earth": "#73c6fb",
    "Mars": "#f28476", "Jupiter": "#dca87b", "Saturn": "#e6cb83", "Uranus": "#7dd8d5",
    "Neptune": "#8fa8ff",
}


def _unique_names(names) -> tuple[str, ...]:
    return tuple(sorted({name.casefold(): name for name in names}.values(), key=str.casefold))


def _display_track(track, *, spacecraft: bool) -> MapTrack:
    x, y, z = track.position_au
    lines = [
        track.name,
        track.epoch_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        f"Heliocentric X {x:+.4f}, Y {y:+.4f}, Z {z:+.4f} AU",
        f"Distance from the Sun {hypot(x, y, z):.4f} AU",
    ]
    if spacecraft:
        if track.name.casefold() in _VOYAGER_KEYS:
            lines.append("Interstellar space")
        distance = track.earth_distance_au
        lines.append(f"Distance from Earth {distance:.4f} AU" if distance is not None else "Distance from Earth unavailable")
        factor = track.doppler_factor
        lines.append(
            f"Estimated geocentric Doppler factor {factor:.10f}"
            if factor is not None else "Estimated geocentric Doppler unavailable"
        )
    color = _SPACECRAFT_COLOR if spacecraft else _PLANET_COLORS.get(track.name, "#b7c3d0")
    return MapTrack(track.name, x, y, tuple((tx, ty) for tx, ty, _ in track.trajectory_au),
                    color, "\n".join(lines), spacecraft)


class SolarSystemPage(QWidget):
    """Request one map ephemeris at a time without using the tracking workers."""

    _work_finished = pyqtSignal(str, str, int, str, object, object)

    def __init__(self, ephemeris, list_spacecraft, favorites, parent=None):
        super().__init__(parent)
        self._ephemeris = ephemeris
        self._orbits = ephemeris.planetary_orbits
        self._list_spacecraft = list_spacecraft
        self._favorites = favorites
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="SolarSystemMap")
        self._closed = Event()
        self._inflight: Future | None = None
        self._inflight_name = ""
        self._epoch = datetime.now(timezone.utc)
        self._epoch_revision = 0
        self._refresh_catalog = True
        self._refresh_planets = True
        self._active_names = _VOYAGERS
        self._catalog_names = _VOYAGERS
        self._manual_names: set[str] = set()
        self._selected: tuple[str, ...] = ()
        self._items: dict[str, QListWidgetItem] = {}
        self._planet_tracks: tuple[MapTrack, ...] = ()
        self._spacecraft_tracks: dict[str, MapTrack] = {}
        self._updated: set[str] = set()
        self._failures: dict[str, tuple[float, str]] = {}
        self._planet_error = False
        self._orbit_name = ""
        self._orbit_center = ""
        self._orbit_due = False
        self._orbit_status = ""
        self._path_name = ""
        self._path_due = False
        self._path_status = ""

        self.plot = SolarSystemPlot(self)
        self.orbit_plot = PlanetaryOrbitPlot(self)
        self._views = QStackedWidget(self)
        self._views.addWidget(self.plot)
        self._views.addWidget(self.orbit_plot)
        self.mode = QComboBox(self)
        self.mode.addItem("Favorites", "favorites")
        self.mode.addItem("All active", "active")
        self.mode.addItem("Manual selection", "manual")
        self.frame = QComboBox(self)
        self.frame.addItem("Heliocentric", "sun")
        self.frame.addItem("Planet-centered", "body")
        self.center = QComboBox(self)
        self.center.setAccessibleName("Planetary center")
        self.center.addItem("Automatic", "")
        for body in PLANETARY_CENTERS.values():
            self.center.addItem(body.name, body.id)
        self._center_label = QLabel("Center", self)
        self._center_label.hide()
        self.center.hide()
        self.extent = QComboBox(self)
        self.extent.addItem("Planetary orbits", "planetary")
        self.extent.addItem("Inner planets", "inner")
        self.extent.addItem("All displayed positions", "all")
        self._extent_label = QLabel("View", self)
        self.search = QLineEdit(self)
        self.search.setPlaceholderText("Find a spacecraft")
        self.spacecraft = QListWidget(self)
        self.spacecraft.setMinimumWidth(155)
        self.spacecraft.setMaximumWidth(235)
        self.spacecraft.setAccessibleName("Spacecraft")
        self.status = QLabel(self)
        self.status.setWordWrap(True)

        self.live = QCheckBox("Live", self)
        self.live.setChecked(True)
        self.live.setToolTip("Use the current UTC time on this map.")
        self.epoch_edit = QDateTimeEdit(self)
        self.epoch_edit.setAccessibleName("Map date and time in UTC")
        self.epoch_edit.setTimeSpec(Qt.UTC)
        self.epoch_edit.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.epoch_edit.setDateTimeRange(QDateTime(QDate(1850, 1, 1), QTime(0, 0), Qt.UTC),
                                        QDateTime(QDate(2149, 12, 31), QTime(23, 59), Qt.UTC))
        self.epoch_edit.setCalendarPopup(True)
        self.epoch_edit.setKeyboardTracking(False)
        self.time_slider = QSlider(Qt.Horizontal, self)
        self.time_slider.setAccessibleName("Minute of the selected UTC day")
        self.time_slider.setRange(0, 24 * 60 - 1)
        self.time_slider.setPageStep(60)
        self.time_slider.setToolTip("Move within the selected UTC day. The map updates when you release the slider.")
        self.time_slider.setTracking(False)
        self._show_epoch()
        self.epoch_edit.setEnabled(False)
        self.time_slider.setEnabled(False)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("Spacecraft", self))
        controls.addWidget(self.mode)
        controls.addSpacing(8)
        controls.addWidget(QLabel("Frame", self))
        controls.addWidget(self.frame)
        controls.addSpacing(8)
        controls.addWidget(self._center_label)
        controls.addWidget(self.center)
        controls.addWidget(self._extent_label)
        controls.addWidget(self.extent)
        controls.addStretch()
        time_controls = QHBoxLayout()
        time_controls.addWidget(self.live)
        time_controls.addWidget(QLabel("UTC", self))
        time_controls.addWidget(self.epoch_edit)
        time_controls.addWidget(self.time_slider, 1)
        sidebar = QVBoxLayout()
        sidebar.addWidget(self.search)
        sidebar.addWidget(self.spacecraft)
        content = QHBoxLayout()
        content.addWidget(self._views, 1)
        content.addLayout(sidebar)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addLayout(time_controls)
        layout.addLayout(content, 1)
        layout.addWidget(self.status)

        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_MS)
        self._timer.timeout.connect(self._refresh)
        self._work_finished.connect(self._receive, Qt.QueuedConnection)
        self.mode.currentIndexChanged.connect(self._rebuild_list)
        self.frame.currentIndexChanged.connect(self._frame_changed)
        self.center.currentIndexChanged.connect(self._frame_changed)
        self.live.toggled.connect(self._live_toggled)
        self.epoch_edit.dateTimeChanged.connect(self._epoch_edited)
        self.time_slider.sliderMoved.connect(self._preview_time)
        self.time_slider.valueChanged.connect(self._time_scrubbed)
        self.extent.currentIndexChanged.connect(lambda: self.plot.set_extent(self.extent.currentData()))
        self.search.textChanged.connect(self._apply_search)
        self.spacecraft.itemChanged.connect(self._manual_item_changed)
        self.spacecraft.currentItemChanged.connect(self._spacecraft_selection_changed)
        self.spacecraft.itemDoubleClicked.connect(self._open_spacecraft_view)
        self.plot.spacecraft_clicked.connect(self._select_item)
        self._favorites.changed.connect(self._favorites_changed)
        self._rebuild_list()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._closed.is_set():
            if self.live.isChecked():
                self._timer.start()
            self._refresh()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def dispose(self):
        self._closed.set()
        self._timer.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _favorites_changed(self, kind, _name, _enabled):
        if kind == "Spacecraft" and self.mode.currentData() == "favorites":
            self._rebuild_list()

    def _rebuild_list(self):
        mode = self.mode.currentData()
        if mode == "favorites":
            targets = getattr(self._ephemeris, "custom_targets", None)
            labels = targets.map_labels(self._epoch) if targets else {}
            self._selected = _unique_names(
                labels.get(favorite.query, favorite.query)
                for favorite in self._favorites.entries("Spacecraft")
                if not favorite.query.startswith("user:") or favorite.query in labels
            )
            names = self._selected
        elif mode == "manual":
            names = self._catalog_names
            self._selected = tuple(name for name in names if name in self._manual_names)
        else:
            self._selected = names = self._active_names

        current = self.spacecraft.currentItem()
        previous_name = current.text() if current else None
        self.search.setVisible(mode == "manual")
        self.spacecraft.blockSignals(True)
        self.spacecraft.clear()
        self._items = {}
        for name in names:
            item = QListWidgetItem(name, self.spacecraft)
            if mode == "manual":
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked if name in self._manual_names else Qt.Unchecked)
            self._items[name] = item
        self._select_item(previous_name)
        self.spacecraft.blockSignals(False)
        self._apply_search()
        self._spacecraft_selection_changed(self.spacecraft.currentItem(), None)
        self._render()
        self._launch_next()

    def _apply_search(self):
        query = self.search.text().strip().casefold() if self.mode.currentData() == "manual" else ""
        for name, item in self._items.items():
            item.setHidden(query not in name.casefold())

    def _manual_item_changed(self, item):
        if self.mode.currentData() != "manual":
            return
        name = item.text()
        checked = item.checkState() == Qt.Checked
        if checked == (name in self._manual_names):
            return
        if checked:
            self._manual_names.add(name)
        else:
            self._manual_names.discard(name)
        self._selected = tuple(name for name in self._catalog_names if name in self._manual_names)
        self._render()
        self._launch_next()

    def _select_item(self, name):
        item = self._items.get(name)
        if item is not None:
            self.spacecraft.setCurrentItem(item)
            self.spacecraft.scrollToItem(item)

    def _primary_for(self, item):
        return self._orbits.primary_for(item.text()) if item is not None and self._orbits is not None else None

    def _spacecraft_selection_changed(self, item, _previous):
        primary = self._primary_for(item)
        body_option = self.frame.model().item(self.frame.findData("body"))
        body_option.setEnabled(item is not None and self._orbits is not None)
        automatic_center = primary.name if primary else "Earth"
        self.center.setItemText(0, f"Automatic · {automatic_center}")
        if self.frame.currentData() == "body":
            if item is None:
                self.frame.setCurrentIndex(self.frame.findData("sun"))
            else:
                self._frame_changed()
        else:
            self._select_solar_path(item)

    def _frame_changed(self):
        item = self.spacecraft.currentItem()
        if self.frame.currentData() == "body" and item is not None and self._orbits is not None:
            primary = self._primary_for(item)
            center_id = self.center.currentData() or (primary.id if primary else "399")
            self._show_orbit(item.text(), center_id)
        else:
            self._show_solar_system()

    def _open_spacecraft_view(self, item):
        if self._orbit_name:
            self.orbit_plot.fit_orbit()
        elif not self.plot.fit_selected_curve():
            self.plot.focus_spacecraft(item.text())

    def _select_solar_path(self, item):
        name = item.text() if item is not None else ""
        if name != self._path_name:
            self.plot.clear_selected_curve()
            self._path_name = name
            self._path_status = f"Loading trajectory for {name}…" if name else ""
            self._path_due = bool(name)
        self._render()
        self._launch_next()

    def _show_orbit(self, name, center_id):
        if (self._orbit_name, self._orbit_center) == (name, center_id):
            return
        self._orbit_name = name
        self._orbit_center = center_id
        self._orbit_due = True
        self._orbit_status = f"Loading {PLANETARY_CENTERS[center_id].name}-centered trajectory for {name}…"
        self.orbit_plot.clear_orbit()
        self._views.setCurrentWidget(self.orbit_plot)
        self._center_label.show()
        self.center.show()
        self._extent_label.hide()
        self.extent.hide()
        self._render()
        self._launch_next()

    def _show_solar_system(self):
        if self._orbit_name and self.live.isChecked():
            self._refresh_planets = True
            self._updated.clear()
            self._path_due = bool(self._path_name)
        self._orbit_name = ""
        self._orbit_center = ""
        self._orbit_due = False
        self._views.setCurrentWidget(self.plot)
        self._center_label.hide()
        self.center.hide()
        self._extent_label.show()
        self.extent.show()
        self._select_solar_path(self.spacecraft.currentItem())

    def _show_epoch(self):
        value = QDateTime.fromSecsSinceEpoch(int(self._epoch.timestamp()), Qt.UTC)
        with QSignalBlocker(self.epoch_edit), QSignalBlocker(self.time_slider):
            self.epoch_edit.setDateTime(value)
            self.time_slider.setValue(value.time().hour() * 60 + value.time().minute())

    def _live_toggled(self, live):
        self.epoch_edit.setEnabled(not live)
        self.time_slider.setEnabled(not live)
        if live and self.isVisible():
            self._timer.start()
        elif not live:
            self._timer.stop()
        self._select_epoch(datetime.now(timezone.utc))

    def _epoch_edited(self, value):
        if not self.live.isChecked():
            self._select_epoch(datetime.fromtimestamp(value.toSecsSinceEpoch(), timezone.utc))

    def _preview_time(self, minute):
        with QSignalBlocker(self.epoch_edit):
            self.epoch_edit.setTime(QTime(*divmod(minute, 60)))

    def _time_scrubbed(self, minute):
        if not self.live.isChecked():
            value = QDateTime(self.epoch_edit.date(), QTime(*divmod(minute, 60)), Qt.UTC)
            self._epoch_edited(value)

    def _select_epoch(self, epoch):
        self._epoch = epoch
        self._epoch_revision += 1
        self._show_epoch()
        self._planet_tracks = ()
        self._planet_error = False
        self._refresh_planets = True
        self._spacecraft_tracks.clear()
        self._updated.clear()
        self._failures.clear()
        self.plot.clear_selected_curve()
        self.orbit_plot.clear_orbit()
        self._path_due = bool(self._path_name)
        self._path_status = f"Loading trajectory for {self._path_name}…" if self._path_name else ""
        self._orbit_due = bool(self._orbit_name)
        self._orbit_status = f"Loading trajectory for {self._orbit_name}…" if self._orbit_name else ""
        self._render()
        self._launch_next()

    def _refresh(self):
        if self.live.isChecked() and self._inflight is None:
            self._epoch = datetime.now(timezone.utc)
            self._show_epoch()
            if self._orbit_name:
                self._orbit_due = True
            else:
                self._refresh_catalog = self._refresh_planets = True
                self._updated.clear()
                self._path_due = bool(self._path_name)
        self._launch_next()

    def _catalog(self):
        targets = getattr(self._ephemeris, "custom_targets", None)
        names = targets.map_labels(self._epoch).values() if targets else ()
        active = _unique_names((*self._list_spacecraft("Active"), *names, *_VOYAGERS))
        return active, _unique_names((*self._list_spacecraft(None), *active))

    def _launch_next(self):
        if self._closed.is_set() or not self.isVisible() or self._inflight is not None:
            return
        epoch = self._epoch
        revision = self._epoch_revision
        center = ""
        name = ""
        if self._orbit_name:
            if not self._orbit_due:
                return
            self._orbit_due = False
            name = self._orbit_name
            center = self._orbit_center
            kind, callback, args = "orbit", self._orbits.orbit_track, (name, epoch, center)
        elif self._path_due and self._path_name:
            self._path_due = False
            name = self._path_name
            kind, callback, args = "path", self._ephemeris.spacecraft_trajectory, (name, epoch)
        elif self._refresh_catalog:
            self._refresh_catalog = False
            kind, callback, args = "catalog", self._catalog, ()
        elif self._refresh_planets:
            self._refresh_planets = False
            kind, callback, args = "planets", self._ephemeris.planet_tracks, (epoch,)
        else:
            now = monotonic()
            name = next((name for name in self._selected
                         if name not in self._updated and self._failures.get(name, (0, ""))[0] <= now), "")
            if not name:
                self._render()
                return
            kind, callback, args = "spacecraft", self._ephemeris.spacecraft_track, (name, epoch)

        self._inflight_name = name
        self._inflight = self._executor.submit(callback, *args)
        self._inflight.add_done_callback(lambda future: self._notify(kind, name, revision, center, future))
        self._render()

    def _notify(self, kind, name, revision, center, future):
        if not self._closed.is_set():
            error = future.exception()
            self._work_finished.emit(kind, name, revision, center, None if error else future.result(), error)

    def _receive(self, kind, name, revision, center, result, error):
        if self._closed.is_set():
            return
        self._inflight = None
        self._inflight_name = ""
        if kind != "catalog" and revision != self._epoch_revision:
            self._launch_next()
            return
        if kind == "catalog" and error is None:
            if result != (self._active_names, self._catalog_names):
                self._active_names, self._catalog_names = result
                self._rebuild_list()
        elif kind == "planets":
            self._planet_error = error is not None
            if error is None:
                self._planet_tracks = tuple(
                    _display_track(track, spacecraft=False) for track in result if track.name != "Sun"
                )
        elif kind == "spacecraft":
            self._updated.add(name)
            if error is None:
                self._failures.pop(name, None)
                self._spacecraft_tracks[name] = _display_track(result, spacecraft=True)
            else:
                self._failures[name] = (monotonic() + _RETRY_SECONDS, str(error))
        elif kind == "orbit" and (name, center) == (self._orbit_name, self._orbit_center):
            if error is None:
                self._display_orbit(result)
            else:
                self.orbit_plot.clear_orbit()
                reason = next(iter(str(error).splitlines()), "No usable vectors")
                self._orbit_status = f"Trajectory unavailable for {name} · {reason}"
        elif kind == "path" and name == self._path_name:
            if error is None:
                self._display_solar_path(name, result)
            else:
                self.plot.clear_selected_curve()
                self._path_status = f"Extended trajectory unavailable for {name}"
        self._render()
        self._launch_next()

    def _display_solar_path(self, name, path):
        if path.track is not None:
            self._spacecraft_tracks[name] = _display_track(path.track, spacecraft=True)
            self._updated.add(name)
            self._failures.pop(name, None)
        curve = tuple((x, y) for x, y, _z in path.points_au)
        self.plot.set_selected_curve(name, curve, osculating=path.kind == "osculating")
        if path.kind == "osculating":
            epoch = path.track.epoch_utc.strftime("%Y-%m-%d %H:%M UTC")
            caption = f"Osculating ellipse at {epoch}"
        elif path.kind == "history":
            caption = f"JPL trajectory {path.start_utc:%Y-%m-%d} to {path.end_utc:%Y-%m-%d} UTC"
            if path.launch_utc is not None and path.start_utc.date() > path.launch_utc.date():
                caption += f" · Launch {path.launch_utc:%Y-%m-%d}"
        else:
            caption = "Recent trajectory · Mission history unavailable"
        self._path_status = f"{name} · {caption}"

    def _display_orbit(self, orbit):
        altitude = f"{orbit.altitude_km:,.0f} km above reference radius"
        epoch = orbit.epoch_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
        start = orbit.start_utc.strftime("%Y-%m-%d %H:%M UTC")
        end = orbit.end_utc.strftime("%Y-%m-%d %H:%M UTC")
        tooltip = (
            f"{orbit.name}\n{epoch}\n{altitude}\nJPL Horizons · {orbit.body_name} center"
            f"\nSampled trajectory from {start} to {end}"
        )
        self.orbit_plot.set_orbit(
            probe_name=orbit.name, body_name=orbit.body_name, body_radius_km=orbit.radius_km,
            position_km=orbit.pos_xy_km, trail_km=orbit.trail_xy_km, tooltip=tooltip,
        )
        self._orbit_status = (
            f"{orbit.name} · {orbit.body_name}-centered orbital plane · {altitude}"
            f" · {epoch}\nJPL trajectory {start} to {end}"
        )
        if orbit.period_s is None:
            self._orbit_status += " · Unbound trajectory"
        else:
            self._orbit_status += f" · Estimated period {orbit.period_s / 60:,.1f} min"

    def _render(self):
        if self._orbit_name:
            self.status.setText(self._orbit_status)
            return
        tracks = tuple(self._spacecraft_tracks[name] for name in self._selected if name in self._spacecraft_tracks)
        self.plot.set_tracks(self._planet_tracks + tracks)
        self.spacecraft.blockSignals(True)
        for name, item in self._items.items():
            track = self._spacecraft_tracks.get(name)
            failure = self._failures.get(name)
            if name == self._inflight_name:
                note = "Fetching trajectory from JPL Horizons…"
            elif failure:
                note = f"Trajectory unavailable: {failure[1]}"
            else:
                note = track.tooltip if track is not None else ""
            item.setToolTip(note)
        self.spacecraft.blockSignals(False)
        summary = (
            f"{len(tracks)} of {len(self._selected)} spacecraft shown · Heliocentric ecliptic projection"
            f" · {self._epoch:%Y-%m-%d %H:%M UTC}"
        )
        if self._planet_error:
            summary += " · Planetary ephemerides unavailable"
        if self._inflight is not None:
            summary += f" · Loading {self._inflight_name or 'ephemerides'}…"
        self.status.setText(f"{summary}\n{self._path_status}" if self._path_status else summary)
