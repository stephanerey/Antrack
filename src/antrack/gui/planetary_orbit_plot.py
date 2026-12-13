"""Equal-scale view of a spacecraft in its planet-centered orbital plane."""

from math import isfinite

import pyqtgraph as pg
from PyQt5.QtWidgets import QGraphicsEllipseItem


class PlanetaryOrbitPlot(pg.PlotWidget):
    """Render the sampled orbit and retain the user's zoom across updates."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent, background="#0a1828", enableMenu=False)
        self.setAccessibleName("Planetary orbit map")
        self.getPlotItem().hideButtons()
        self.setLabel("bottom", "Orbital X", units="km")
        self.setLabel("left", "Orbital Y", units="km")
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

        self._body = QGraphicsEllipseItem()
        self._body.setBrush(pg.mkBrush("#18354b"))
        self._body.setPen(pg.mkPen("#456c85", width=1.4))
        self._body_label = pg.TextItem(color="#cfe2ee", anchor=(0.5, 0.5))
        self._trail = pg.PlotDataItem(antialias=True, pen=pg.mkPen("#69bfe1", width=1.6))
        self._probe = pg.ScatterPlotItem(
            symbol="d", size=12, brush=pg.mkBrush("#ffcc78"), pen=pg.mkPen("#21364c", width=1),
            hoverable=True, hoverPen=pg.mkPen("#f2fbff", width=2), tip=lambda x, y, data: data,
        )
        self._probe_label = pg.TextItem(color="#ffcc78", anchor=(0, 1))
        self._items = (self._body, self._body_label, self._trail, self._probe, self._probe_label)
        for order, item in enumerate(self._items):
            item.setZValue(order)
            self.addItem(item, ignoreBounds=True)

        self._orbit_key: tuple[str, str] | None = None
        self._position: tuple[float, float] | None = None
        self._radius = 1.0
        self._follow_orbit = True
        self.clear_orbit()
        self._view.sigRangeChanged.connect(self._position_probe_label)
        self._view.sigRangeChangedManually.connect(self._stop_following_orbit)

    def set_orbit(
        self, *, probe_name: str, body_name: str, body_radius_km: float,
        position_km: tuple[float, float], trail_km: tuple[tuple[float, float], ...], tooltip: str,
    ) -> None:
        """Display a trace in time order without joining its two endpoints."""
        key = body_name, probe_name
        if self._orbit_key != key:
            self._orbit_key = key
            self._follow_orbit = True
        self._position = position_km
        self._radius = body_radius_km
        for x, y in (*trail_km, position_km):
            if isfinite(x) and isfinite(y):
                self._radius = max(self._radius, abs(x), abs(y))

        diameter_km = 2 * body_radius_km
        self._body.setRect(-body_radius_km, -body_radius_km, diameter_km, diameter_km)
        self._body.setToolTip(f"{body_name}\nReference radius {body_radius_km:,.1f} km")
        self._body_label.setText(body_name)
        trail_x, trail_y = zip(*trail_km) if trail_km else ((), ())
        self._trail.setData(x=trail_x, y=trail_y, connect="finite")
        self._probe.setData(spots=[{"pos": position_km, "data": tooltip or probe_name}])
        self._probe_label.setText(probe_name)
        for item in self._items:
            item.show()

        if self._follow_orbit:
            self.fit_orbit()
        self._position_probe_label()

    def clear_orbit(self) -> None:
        """Hide the geometry when the requested trajectory is unavailable."""
        self._orbit_key = None
        self._position = None
        self._radius = 1.0
        self._view.setToolTip("")
        for item in self._items:
            item.hide()

    def fit_orbit(self) -> None:
        """Fit the planet and all available trajectory points at the same scale."""
        self._follow_orbit = True
        extent = 1.18 * self._radius
        self._view.setRange(xRange=(-extent, extent), yRange=(-extent, extent), padding=0)

    def _stop_following_orbit(self, _axes) -> None:
        self._follow_orbit = False

    def _position_probe_label(self, *_args) -> None:
        if self._position is not None:
            x, y = self._position
            pixel_x, pixel_y = self._view.viewPixelSize()
            self._probe_label.setPos(x + 8 * pixel_x, y + 2 * pixel_y)
