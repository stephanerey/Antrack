# gui/calibration.py
import math
import numpy as np
from datetime import datetime, timezone
from PyQt5.QtCore import QRectF, Qt
from PyQt5.QtGui import QPainterPath
from PyQt5.QtWidgets import QGraphicsPathItem, QHBoxLayout, QLabel, QVBoxLayout, QWidget
import pyqtgraph as pg


_POLAR_HORIZON_RADIUS = 90.0
_ELEVATION_COLOR = '#69caff'


class CalibrationPlots(QWidget):
    """
    Deux graphes:
      1) time_plot : Az/El vs échantillons (AOS→LOS) + marqueurs AOS/NOW/LOS
      2) polar_plot : trajectoire polaire (r = 90 - el, az 0°=Nord 90°=Est) + mêmes marqueurs.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        self.title = QLabel("Current / Next Pass")
        self.title.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        lay.addWidget(self.title)
        charts = QHBoxLayout()
        lay.addLayout(charts, 1)

        # ===== Courbes temporelles =====
        self.time_plot = pg.PlotWidget()
        self.time_plot.showGrid(x=True, y=False, alpha=0.3)
        self.time_plot.setLabel('left', 'Azimuth (°)')
        self.time_plot.setLabel('bottom', 'Minutes from start')
        time_legend = self.time_plot.addLegend()
        pi_t = self.time_plot.getPlotItem()
        pi_t.setMenuEnabled(False)
        pi_t.setMouseEnabled(x=False, y=False)

        self._elevation_view = pg.ViewBox(enableMenu=False)
        self._elevation_view.setMouseEnabled(x=False, y=False)
        self._elevation_view.setYRange(-5, 95, padding=0)
        pi_t.scene().addItem(self._elevation_view)
        pi_t.showAxis('right')
        elevation_axis = pi_t.getAxis('right')
        elevation_axis.linkToView(self._elevation_view)
        elevation_axis.setLabel('Elevation (°)', color=_ELEVATION_COLOR)
        elevation_axis.setPen(_ELEVATION_COLOR)
        elevation_axis.setTextPen(_ELEVATION_COLOR)
        elevation_axis.setTicks([[(degrees, str(degrees)) for degrees in range(0, 91, 15)]])
        elevation_axis.setStyle(hideOverlappingLabels=False)
        azimuth_view = pi_t.getViewBox()
        self._elevation_view.setXLink(azimuth_view)
        azimuth_view.sigResized.connect(self._sync_elevation_view)
        self._sync_elevation_view()
        guide_color = pg.mkColor(_ELEVATION_COLOR)
        guide_color.setAlpha(48)
        for degrees in range(15, 90, 15):
            guide = pg.InfiniteLine(pos=degrees, angle=0, pen=pg.mkPen(guide_color))
            guide.setZValue(-20)
            self._elevation_view.addItem(guide, ignoreBounds=True)

        site_pen = pg.mkPen('#ffb967', width=2)
        site_brush = pg.mkBrush(255, 185, 103, 52)
        self._time_horizon_fill = pg.PlotCurveItem(pen=None, brush=site_brush, connect='finite')
        self._time_horizon_fill.setZValue(-10)
        self.curve_az = self.time_plot.plot([], [], pen=pg.mkPen(width=2), name="Azimuth", connect='finite')
        self.curve_el = pg.PlotDataItem(pen=pg.mkPen(_ELEVATION_COLOR, width=2, style=Qt.DashLine),
                                        name="Elevation", connect='finite')
        self.curve_zero = pg.PlotDataItem(pen=pg.mkPen('#8195a7', style=Qt.DotLine),
                                          name="0° horizon", connect='finite')
        self.curve_horizon = pg.PlotDataItem(pen=site_pen, connect='finite')
        self.curve_horizon.setZValue(-1)
        for item in (self._time_horizon_fill, self.curve_horizon):
            self._elevation_view.addItem(item, ignoreBounds=True)

        # Points + repères verticaux
        self.t_aos = pg.PlotDataItem(pen=None, symbol='o', symbolSize=9,
                                     symbolBrush=pg.mkBrush(220, 50, 47), name="AOS")
        self.vline_aos = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen(220, 50, 47, 120))
        self.time_plot.addItem(self.vline_aos)

        self.t_los = pg.PlotDataItem(pen=None, symbol='o', symbolSize=9,
                                     symbolBrush=pg.mkBrush(255, 215, 0), name="LOS")
        self.vline_los = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen(255, 215, 0, 120))
        self.time_plot.addItem(self.vline_los)

        self.t_peak = pg.PlotDataItem(pen=None, symbol='d', symbolSize=8,
                                      symbolBrush=pg.mkBrush('#39d5e4'), name="Max EL")

        # NOW dessiné en dernier + bord blanc pour rester visible en cas de superposition
        self.t_now = pg.PlotDataItem(pen=None, symbol='o', symbolSize=10,
                                     symbolBrush=pg.mkBrush(80, 200, 120),
                                     symbolPen=pg.mkPen(255, 255, 255), name="Now")
        self.vline_now = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen(80, 200, 120, 120))
        self.time_plot.addItem(self.vline_now)

        for item in (self.curve_el, self.curve_zero, self.t_aos, self.t_los, self.t_peak, self.t_now):
            self._elevation_view.addItem(item, ignoreBounds=True)
            time_legend.addItem(item, item.name())

        # Z-order pour garantir que NOW est au-dessus
        for it in (self.t_aos, self.t_los, self.vline_aos, self.vline_los):
            it.setZValue(10)
        self.t_now.setZValue(20)
        self.vline_now.setZValue(15)

        charts.addWidget(self.time_plot, stretch=3)

        # ===== Diagramme polaire =====
        self.polar_plot = pg.PlotWidget()
        pi = self.polar_plot.getPlotItem()
        pi.setAspectLocked(True, ratio=1)
        pi.setMenuEnabled(False)
        pi.setMouseEnabled(x=False, y=False)
        pi.hideAxis('left')
        pi.hideAxis('bottom')
        pi.addLegend(offset=(10, 10))

        self._polar_horizon_fill = QGraphicsPathItem()
        self._polar_horizon_fill.setPen(pg.mkPen(None))
        self._polar_horizon_fill.setBrush(site_brush)
        self._polar_horizon_fill.setZValue(-10)
        self.polar_plot.addItem(self._polar_horizon_fill, ignoreBounds=True)
        self.curve_track = self.polar_plot.plot([], [], pen=pg.mkPen(width=2), name="Polar track", connect='finite')
        self.curve_polar_horizon = self.polar_plot.plot([], [], pen=site_pen, connect='finite')
        self.curve_polar_horizon.setZValue(-1)
        self.p_peak = self.polar_plot.plot([], [], pen=None, symbol='d', symbolSize=8,
                                           symbolBrush=pg.mkBrush('#39d5e4'), name="Max EL")
        self.p_aos = self.polar_plot.plot([], [], pen=None, symbol='o', symbolSize=10,
                                          symbolBrush=pg.mkBrush(220, 50, 47), name="AOS")
        self.p_los = self.polar_plot.plot([], [], pen=None, symbol='o', symbolSize=10,
                                          symbolBrush=pg.mkBrush(255, 215, 0), name="LOS")
        self.p_now = self.polar_plot.plot([], [], pen=None, symbol='o', symbolSize=11,
                                          symbolBrush=pg.mkBrush(80, 200, 120),
                                          symbolPen=pg.mkPen(255, 255, 255),
                                          name="Now")
        # NOW au-dessus
        self.p_now.setZValue(20)
        for it in (self.p_aos, self.p_los):
            it.setZValue(10)

        charts.addWidget(self.polar_plot, stretch=2)
        self.polar_plot.setRange(xRange=(-108.0, 108.0), yRange=(-108.0, 108.0), padding=0)

        # Grille polaire
        self._grid_items = []
        self._build_polar_grid()

        self._have_data = False
        self._showing_site_horizon = False

    def _sync_elevation_view(self) -> None:
        azimuth_view = self.time_plot.getViewBox()
        self._elevation_view.setGeometry(azimuth_view.mapRectToScene(azimuth_view.rect()))
        self._elevation_view.linkedViewChanged(azimuth_view, pg.ViewBox.XAxis)

    def _show_site_horizon_legend(self, show: bool) -> None:
        if show == self._showing_site_horizon:
            return
        for plot, curve in ((self.time_plot, self.curve_horizon), (self.polar_plot, self.curve_polar_horizon)):
            legend = plot.getPlotItem().legend
            if show:
                legend.addItem(curve, "Site horizon")
            else:
                legend.removeItem(curve)
        self._showing_site_horizon = show

    # ---------- API ----------
    def clear(self):
        # time plot
        self.curve_az.setData([], [])
        self.curve_el.setData([], [])
        self.curve_zero.setData([], [])
        self.curve_horizon.setData([], [])
        self._time_horizon_fill.setData([], [])
        for it in (self.t_aos, self.t_now, self.t_los, self.t_peak):
            it.setData([], [])
        for vl in (self.vline_aos, self.vline_now, self.vline_los):
            vl.hide()
        # polar
        self.curve_track.setData([], [])
        self.curve_polar_horizon.setData([], [])
        self._polar_horizon_fill.setPath(QPainterPath())
        self._show_site_horizon_legend(False)
        for it in (self.p_aos, self.p_now, self.p_los, self.p_peak):
            it.setData([], [])
        self._have_data = False

    def update_from_track(self, track: dict):
        """
        track:
          - 'utc': [str 'YYYY-MM-DD HH:MM:SS']
          - 'az':  [float]   - 'el': [float]
          - 'aos_idx','los_idx','now_idx' (optionnels)
        """
        if not isinstance(track, dict):
            self.clear(); return

        az = list(track.get('az') or [])
        el = list(track.get('el') or [])
        n = min(len(az), len(el))
        if n < 2:
            self.clear(); return

        idx_aos = track.get('aos_idx', 0)
        idx_los = track.get('los_idx', n - 1)
        idx_now = track.get('now_idx') if 'now_idx' in track else self._infer_now_idx_from_utc(track.get('utc') or [], n)
        idx_peak = track.get('max_idx')

        # ===== time plot =====
        minutes = track.get('minutes')
        x = np.asarray(minutes[:n], dtype=float) if minutes is not None else np.arange(n, dtype=float)
        self.time_plot.setLabel('bottom', 'Minutes from start' if minutes is not None else 'Samples')
        az_arr = np.array([np.nan if v is None else float(v) for v in az], dtype=float)
        el_arr = np.array([np.nan if v is None else float(v) for v in el], dtype=float)
        self.curve_az.setData(x, az_arr)
        self.curve_el.setData(x, el_arr)
        self.curve_zero.setData(x, np.zeros(n))
        horizon = track.get('site_horizon_el')
        horizon_arr = np.asarray(horizon[:n], dtype=float) if horizon is not None else np.empty(0)
        horizon_x = x[:len(horizon_arr)]
        self.curve_horizon.setData(horizon_x, horizon_arr)
        self._show_site_horizon_legend(horizon is not None)
        finite_azimuths = az_arr[np.isfinite(az_arr)]
        if finite_azimuths.size:
            self.time_plot.setYRange(math.floor(finite_azimuths.min()) - 5,
                                     math.ceil(finite_azimuths.max()) + 5, padding=0)
        else:
            self.time_plot.setYRange(0, 360, padding=0)
        self._time_horizon_fill.setData(horizon_x, horizon_arr, fillLevel=0)

        def set_point(item, i):
            if i is not None and 0 <= i < n and np.isfinite(el_arr[i]):
                item.setData([x[i]], [el_arr[i]])
            else:
                item.setData([], [])

        set_point(self.t_aos, idx_aos)
        set_point(self.t_los, idx_los)
        set_point(self.t_peak, idx_peak)
        set_point(self.t_now, idx_now)

        for line, index in ((self.vline_aos, idx_aos), (self.vline_los, idx_los), (self.vline_now, idx_now)):
            line.setVisible(index is not None and 0 <= index < n)
            if line.isVisible():
                line.setPos(x[index])
        self.time_plot.setXRange(float(x[0]), float(x[-1]), padding=0.02)

        # ===== polar plot =====
        X, Y = [], []
        for i in range(n):
            a = az[i]; e = el[i]
            if not np.isfinite(az_arr[i]) or not np.isfinite(el_arr[i]):
                X.append(np.nan); Y.append(np.nan); continue
            x_i, y_i = self._az_el_to_xy(a, e)
            X.append(x_i); Y.append(y_i)
        self.curve_track.setData(X, Y)
        mask = track.get('polar_horizon')
        mask_coordinates = [] if mask is None else [self._az_el_to_xy(az, el) for az, el in zip(*mask)]
        if mask_coordinates:
            self.curve_polar_horizon.setData(*zip(*mask_coordinates))
        else:
            self.curve_polar_horizon.setData([], [])

        radii = [
            math.hypot(x, y)
            for x, y in [*zip(X, Y), *mask_coordinates]
            if math.isfinite(x) and math.isfinite(y)
        ]
        radius = max(108.0, max(radii, default=0.0) + 5.0)
        self.polar_plot.setRange(xRange=(-radius, radius), yRange=(-radius, radius), padding=0)
        self._shade_polar_horizon(mask_coordinates)

        def set_point_xy(item, i):
            if i is not None and 0 <= i < n and np.isfinite(az_arr[i]) and np.isfinite(el_arr[i]):
                x_i, y_i = self._az_el_to_xy(az[i], el[i])
                item.setData([x_i], [y_i])
            else:
                item.setData([], [])

        set_point_xy(self.p_aos, idx_aos)
        set_point_xy(self.p_los, idx_los)
        set_point_xy(self.p_peak, idx_peak)
        set_point_xy(self.p_now, idx_now)  # au-dessus

        self._have_data = True

    # ---------- Helpers ----------
    def _shade_polar_horizon(self, contour: list[tuple[float, float]]) -> None:
        path = QPainterPath()
        if len(contour) >= 3 and all(math.isfinite(x) and math.isfinite(y) for x, y in contour):
            radius = _POLAR_HORIZON_RADIUS
            path.addEllipse(QRectF(-radius, -radius, 2 * radius, 2 * radius))
            visible = QPainterPath()
            visible.moveTo(*contour[0])
            for x, y in contour[1:]:
                visible.lineTo(x, y)
            visible.closeSubpath()
            path = path.subtracted(visible)
        self._polar_horizon_fill.setPath(path)

    @staticmethod
    def _infer_now_idx_from_utc(utc_list, n):
        """Trouve l'index le plus proche de maintenant (UTC) dans la liste 'utc'."""
        try:
            if not utc_list:
                return None
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if not utc_list[0] <= now.strftime("%Y-%m-%d %H:%M:%S") <= utc_list[n - 1]:
                return None
            best_i, best_dt = 0, None
            for i, s in enumerate(utc_list[:n]):
                try:
                    dt = datetime.strptime(str(s), "%Y-%m-%d %H:%M:%S")
                except Exception:
                    continue
                diff = abs((dt - now).total_seconds())
                if best_dt is None or diff < best_dt:
                    best_dt, best_i = diff, i
            return best_i
        except Exception:
            return None

    @staticmethod
    def _az_el_to_xy(az: float, el: float):
        """Skyfield: az 0°=Nord, 90°=Est (sens horaire). X=Est, Y=Nord, r=90-el."""
        if not math.isfinite(az) or not math.isfinite(el):
            return math.nan, math.nan
        r = max(0.0, _POLAR_HORIZON_RADIUS - float(el))
        th = math.radians(float(az))
        x = r * math.sin(th)   # Est +
        y = r * math.cos(th)   # Nord +
        return x, y

    def _build_polar_grid(self):
        """Grille polaire (anneaux + radiales + labels cardinaux)."""
        max_r = _POLAR_HORIZON_RADIUS
        for it in getattr(self, "_grid_items", []):
            try:
                self.polar_plot.removeItem(it)
            except Exception:
                pass
        self._grid_items = []

        pen = pg.mkPen(120, 160, 200, 120)

        theta = np.linspace(0, 2 * np.pi, 361)
        for rr in (15, 30, 45, 60, 75, max_r):
            r = float(rr)
            x = r * np.cos(theta)
            y = r * np.sin(theta)
            ring = pg.PlotDataItem(x, y, pen=pen)
            self.polar_plot.addItem(ring)
            self._grid_items.append(ring)

        for az in (0, 90, 180, 270):
            xs, ys = [], []
            th = math.radians(az)
            for r in (0.0, max_r):
                xs.append(r * math.sin(th))
                ys.append(r * math.cos(th))
            rad = pg.PlotDataItem(xs, ys, pen=pen)
            self.polar_plot.addItem(rad)
            self._grid_items.append(rad)

        for txt, az in (("0°", 0), ("90°", 90), ("180°", 180), ("270°", 270)):
            th = math.radians(float(az))
            x = (max_r + 2) * math.sin(th)
            y = (max_r + 2) * math.cos(th)
            ti = pg.TextItem(txt, anchor=(0.5, 0.5), color=(180, 220, 255))
            ti.setPos(x, y)
            self.polar_plot.addItem(ti)
            self._grid_items.append(ti)
