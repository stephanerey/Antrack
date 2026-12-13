"""Equal-scale ecliptic projection for the Solar System view."""

from dataclasses import dataclass
from math import isfinite

import pyqtgraph as pg
from PyQt5.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFontMetricsF
from PyQt5.QtWidgets import QApplication


@dataclass(frozen=True, slots=True)
class MapTrack:
    name: str
    x_au: float
    y_au: float
    trail: tuple[tuple[float, float], ...]
    color: str
    tooltip: str
    is_spacecraft: bool = False


_SUN = MapTrack("Sun", 0.0, 0.0, (), "#ffd674", "Sun\nHeliocentric origin")
_EXTENTS = ("inner", "planetary", "all")


class SolarSystemPlot(pg.PlotWidget):
    """Plot geometric positions, retaining manual zoom and pan as data arrive."""

    spacecraft_clicked = pyqtSignal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent, background="#0a1828", enableMenu=False)
        self.setAccessibleName("Solar System map")
        self.getPlotItem().hideButtons()
        self.setLabel("bottom", "Ecliptic X", units="AU")
        self.setLabel("left", "Ecliptic Y", units="AU")
        for orientation in ("bottom", "left"):
            axis = self.getAxis(orientation)
            axis.enableAutoSIPrefix(False)
            axis.setPen("#648198")
            axis.setTextPen("#b7cbd9")
        self.showGrid(x=True, y=True, alpha=0.14)

        self._view = self.getViewBox()
        self._view.setAspectLocked(True)
        self._view.disableAutoRange()
        self._view.setMouseMode(self._view.PanMode)
        self._extent = "planetary"
        self._follow_extent = True
        self._may_fit_selection = True
        self._tracks: tuple[MapTrack, ...] = ()
        self._orbits: dict[tuple[str, bool], pg.PlotDataItem] = {}
        self._labels: dict[tuple[str, bool], pg.TextItem] = {}
        self._label_font = QApplication.font()
        self._label_font.setPixelSize(12)
        self._label_metrics = QFontMetricsF(self._label_font)

        self._selected_key: tuple[str, bool] | None = None
        self._selected_bounds: tuple[float, float, float, float] | None = None
        self._selected_curve = pg.PlotDataItem(antialias=True)
        self._selected_curve.setZValue(1)
        self._selected_curve.hide()
        self.addItem(self._selected_curve, ignoreBounds=True)

        self._markers = pg.ScatterPlotItem(
            hoverable=True, hoverPen=pg.mkPen("#f2fbff", width=2),
            tip=lambda x, y, data: data.tooltip or data.name,
        )
        self._markers.setZValue(2)
        self._markers.sigClicked.connect(self._marker_clicked)
        self.addItem(self._markers, ignoreBounds=True)
        self._view.sigRangeChanged.connect(self._position_labels)
        self._view.sigRangeChangedManually.connect(self._stop_following_extent)
        self.set_tracks(())

    @staticmethod
    def _key(track: MapTrack) -> tuple[str, bool]:
        return track.name, track.is_spacecraft

    def set_tracks(self, tracks: tuple[MapTrack, ...]) -> None:
        """Replace visible bodies without interrupting a navigation gesture."""
        self._tracks = (_SUN, *tracks)
        keys = {self._key(track) for track in self._tracks}
        orbit_keys = {self._key(track) for track in self._tracks if len(track.trail) > 1}
        for key in self._orbits.keys() - orbit_keys:
            self.removeItem(self._orbits.pop(key))
        for key in self._labels.keys() - keys:
            self.removeItem(self._labels.pop(key))

        spots = []
        for track in self._tracks:
            key = self._key(track)
            if key in orbit_keys:
                self._set_orbit(track)
            if key not in self._labels:
                label = pg.TextItem(text=track.name, anchor=(0, 1))
                label.setFont(self._label_font)
                label.setZValue(3)
                self.addItem(label, ignoreBounds=True)
                self._labels[key] = label
            self._labels[key].setColor(track.color if track.is_spacecraft else "#d0e1eb")
            spots.append({
                "pos": (track.x_au, track.y_au), "data": track,
                "symbol": "d" if track.is_spacecraft else "o",
                "size": 16 if track is _SUN else 10,
                "brush": pg.mkBrush(track.color), "pen": pg.mkPen("#21364c", width=1),
            })
        self._markers.setData(spots=spots)
        self._view.setToolTip("")
        if self._follow_extent:
            self._fit_extent()
        self._position_labels()

    def _set_orbit(self, track: MapTrack) -> None:
        key = self._key(track)
        orbit = self._orbits.get(key)
        if orbit is None:
            orbit = pg.PlotDataItem(antialias=True)
            self.addItem(orbit, ignoreBounds=True)
            self._orbits[key] = orbit
        color = QColor(track.color)
        color.setAlpha(170 if track.is_spacecraft else 105)
        pen = pg.mkPen(color, width=1.4 if track.is_spacecraft else 1.1,
                       style=Qt.DashLine if track.is_spacecraft else Qt.SolidLine)
        x, y = zip(*track.trail)
        orbit.setData(x=x, y=y, pen=pen, connect="finite")

    def _position_labels(self, *_args) -> None:
        if not self._labels:
            return
        panel = self._view.sceneBoundingRect().adjusted(2, 2, -2, -2)
        x_pixel, y_pixel = self._view.viewPixelSize()
        used: list[QRectF] = []
        # Prefer the names of the bodies when several probes are in orbit near them.
        for track in sorted(self._tracks, key=lambda entry: entry.is_spacecraft):
            label = self._labels[self._key(track)]
            if not (isfinite(track.x_au) and isfinite(track.y_au)):
                label.hide()
                continue
            marker = self._view.mapViewToScene(QPointF(track.x_au, track.y_au))
            box = QRectF(marker.x() + 5, marker.y() - 21,
                         self._label_metrics.horizontalAdvance(track.name) + 10, 19)
            visible = panel.contains(marker) and panel.contains(box) and not any(box.intersects(other) for other in used)
            label.setVisible(visible)
            if visible:
                label.setPos(track.x_au + 5 * x_pixel, track.y_au + 2 * y_pixel)
                used.append(box)

    def _marker_clicked(self, _item, spots, event) -> None:
        spacecraft = [spot for spot in spots if spot.data().is_spacecraft]
        if spacecraft:
            click = event.pos()
            closest = min(spacecraft, key=lambda spot: (spot.pos() - click).manhattanLength())
            self.spacecraft_clicked.emit(closest.data().name)

    def _stop_following_extent(self, *_args) -> None:
        self._follow_extent = False
        self._may_fit_selection = False

    def set_selected_curve(
        self, name: str, points_xy_au: tuple[tuple[float, float], ...], *, osculating: bool,
    ) -> None:
        """Highlight an ephemeris trace or a curve computed from a single state."""
        finite = tuple((x, y) for x, y in points_xy_au if isfinite(x) and isfinite(y))
        if len(finite) < 2:
            self.clear_selected_curve()
            return

        finite_x, finite_y = zip(*finite)
        self._selected_bounds = min(finite_x), max(finite_x), min(finite_y), max(finite_y)
        x, y = zip(*points_xy_au)
        style = Qt.DashLine if osculating else Qt.SolidLine
        self._selected_curve.setData(x=x, y=y, pen=pg.mkPen("#ffcc78", width=2, style=style), connect="finite")
        description = "Osculating ellipse" if osculating else "Sampled trajectory"
        self._selected_curve.setToolTip(f"{name}\n{description}")
        self._selected_curve.show()

        key = name, osculating
        selection_changed = key != self._selected_key
        self._selected_key = key
        if selection_changed and self._may_fit_selection:
            self.fit_selected_curve()
        elif self._follow_extent and self._extent == "all":
            self._fit_extent()

    def fit_selected_curve(self) -> bool:
        """Center the view on the highlighted curve if one is available."""
        if self._selected_bounds is None:
            return False
        self._follow_extent = False
        left, right, bottom, top = self._selected_bounds
        half_span = 0.6 * max(right - left, top - bottom, 0.08)
        self._set_window((left + right) / 2, (bottom + top) / 2, half_span)
        return True

    def clear_selected_curve(self) -> None:
        """Hide the highlighted curve without moving a manually positioned view."""
        self._selected_curve.hide()
        self._selected_key = None
        self._selected_bounds = None
        if self._follow_extent and self._extent == "all":
            self._fit_extent()

    def set_extent(self, extent: str) -> None:
        """Center the plot on the Sun at one of the three viewing scales."""
        if extent not in _EXTENTS:
            raise ValueError(f"Unknown Solar System extent: {extent!r}")
        self._extent = extent
        self._follow_extent = True
        self._may_fit_selection = False
        self._fit_extent()

    def _fit_extent(self) -> None:
        radius = 1.8 if self._extent == "inner" else 32.0
        if self._extent != "inner":
            for track in self._tracks:
                if self._extent == "planetary" and track.is_spacecraft:
                    continue
                for x, y in ((track.x_au, track.y_au), *track.trail):
                    if isfinite(x) and isfinite(y):
                        radius = max(radius, 1.12 * abs(x), 1.12 * abs(y))
        if self._extent == "all" and self._selected_bounds is not None:
            radius = max(radius, *(1.12 * abs(value) for value in self._selected_bounds))
        self._set_window(0.0, 0.0, radius)

    def focus_spacecraft(self, name: str) -> bool:
        """Center a local view on the current position of a visible spacecraft."""
        for track in self._tracks:
            if track.is_spacecraft and track.name == name and isfinite(track.x_au) and isfinite(track.y_au):
                self._stop_following_extent()
                self._set_window(track.x_au, track.y_au, 0.25)
                return True
        return False

    def _set_window(self, x: float, y: float, radius: float) -> None:
        self._view.setRange(xRange=(x - radius, x + radius), yRange=(y - radius, y + radius), padding=0)
