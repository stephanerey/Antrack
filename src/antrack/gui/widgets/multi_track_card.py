from __future__ import annotations

# gui/multi_track_card.py
from datetime import datetime, timezone
from html import escape
import math
import time

from PyQt5.QtCore import QEvent, QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFont, QFontMetrics
from PyQt5.QtWidgets import (
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMenu,
    QSizePolicy,
    QStyle,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from antrack.gui.event_countdown import format_next_event_countdown, next_event_tooltip
from antrack.gui.spacecraft_visibility import occultation_tooltip
from antrack.gui.favorites import FavoriteTarget, FavoriteTargets
from antrack.gui.target_categories import TARGET_CATEGORIES, USER_REFERENCES_LABEL
from antrack.tracking.hipparcos_catalog import hipparcos_star_id
from antrack.tracking.motion_constraints import point_in_azimuth_ranges, point_in_linear_ranges

# Preserve these names for callers comparing the semantic card states.
PASTEL_GREEN = "#12352e"
PASTEL_RED = "#382735"
PASTEL_BLUE = "#343045"
CARD_IDLE = "#102236"
BORDER_CSS = "border:1px solid #29465d; border-radius:8px;"
CARD_WIDTH = 150
CARDS_PER_PAGE = 9
_SPACECRAFT_WARMUP_INTERVAL_S = 5.0
_SPACECRAFT_FAVORITE_PRIORITY = 10
_FAVORITE_TABS = (*TARGET_CATEGORIES, ("Reference", USER_REFERENCES_LABEL))


def _target_card_key(object_type: str, query: str) -> str:
    hip = hipparcos_star_id(query) if object_type == "Star" else None
    return f"mt:{object_type}:{hip if hip is not None else query}".casefold()


def _card_style(background: str) -> str:
    accent = {
        PASTEL_GREEN: "#74e5b9",
        PASTEL_RED: "#ff9dad",
        PASTEL_BLUE: "#ffcc78",
    }.get(background, "#dceaf4")
    return (
        f"QGroupBox {{ {BORDER_CSS}; color:#dceaf4; background:{background}; "
        "margin-top:8px; }"
        f"QGroupBox::title {{ color:{accent}; subcontrol-origin:margin; left:10px; padding:0 3px; font-weight:600; }}"
        "QLabel { color:#dceaf4; background:transparent; }"
    )


def _set_card_title(card: QGroupBox, name: str) -> None:
    title_font = QFont(card.font())
    title_font.setWeight(QFont.DemiBold)
    title = QFontMetrics(title_font).elidedText(name, Qt.ElideRight, card.minimumWidth() - 26)
    card.setTitle(title)
    card.setToolTip(f"<p>{escape(name)}</p>")


def load_fixed_references(settings: dict, max_references: int = 9) -> list[dict]:
    """Load numbered fixed sky references from the REFERENCES settings section."""
    if not isinstance(settings, dict):
        return []
    section = settings.get("REFERENCES", settings.get("references", {}))
    if not isinstance(section, dict):
        return []

    references = []
    for index in range(1, max(0, int(max_references)) + 1):
        prefix = f"reference_{index}_"
        name = str(section.get(f"{prefix}name", "") or "").strip()
        if not name:
            continue
        description = str(section.get(f"{prefix}description", "") or "").strip()
        try:
            azimuth = float(section.get(f"{prefix}azimuth"))
            elevation = float(section.get(f"{prefix}elevation"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(azimuth) or not math.isfinite(elevation):
            continue
        references.append(
            {
                "name": name,
                "description": description,
                "azimuth": azimuth % 360.0,
                "elevation": elevation,
            }
        )
    return references


def format_elevation_summary(payload: dict) -> str:
    """Format current and maximum elevation for a tracking card."""
    el_now = payload.get("el_now_deg", payload.get("el"))
    max_el = payload.get("max_el_deg")
    current_text = f"{el_now:.1f}°" if isinstance(el_now, (int, float)) else "-"
    maximum_text = f"{max_el:.1f}°" if isinstance(max_el, (int, float)) else "-"
    return f"{current_text} / max: {maximum_text}"


def format_current_azimuth(payload: dict) -> str:
    """Format the current target azimuth for a tracking card."""
    az_now = payload.get("az")
    return f"{az_now:.1f}°" if isinstance(az_now, (int, float)) else "-"


def position_is_reachable(payload: dict, az_forbidden_ranges, el_forbidden_ranges) -> bool:
    """Return whether the current target position is outside forbidden zones."""
    az_now = payload.get("az")
    el_now = payload.get("el_now_deg", payload.get("el"))
    if not isinstance(az_now, (int, float)) or not isinstance(el_now, (int, float)):
        return True
    return not (
        point_in_azimuth_ranges(az_now, az_forbidden_ranges)
        or point_in_linear_ranges(el_now, el_forbidden_ranges)
    )


def card_background_color(payload: dict, az_forbidden_ranges, el_forbidden_ranges) -> str:
    """Color the card by visibility, reachability, and data availability."""
    el_now = payload.get("el_now_deg", payload.get("el"))
    visible = payload.get("visible_now")
    if isinstance(el_now, (int, float)) and math.isfinite(el_now):
        visible = el_now > 0.0 and visible is not False
    if not isinstance(visible, bool):
        return CARD_IDLE
    if not visible or payload.get("occultation_state") == "occulted":
        return PASTEL_RED
    if payload.get("occulting_body") and payload.get("occultation_state") in {"unknown", "transition"}:
        return PASTEL_BLUE
    if not position_is_reachable(payload, az_forbidden_ranges, el_forbidden_ranges):
        return PASTEL_BLUE
    return PASTEL_GREEN


class MultiTrackCard(QGroupBox):
    """Compact clickable card showing pass summary for one object."""

    clicked = pyqtSignal(str, str)

    def __init__(
        self,
        ephem,
        key: str,
        obj_type: str,
        name: str,
        parent=None,
        time_formatter=None,
        time_tooltip_formatter=None,
        az_forbidden_ranges=None,
        el_forbidden_ranges=None,
        *,
        own_ephemeris: bool = True,
        query: str | None = None,
    ):
        super().__init__(name, parent)
        self.ephem = ephem
        self.key = key
        self.obj_type = obj_type
        self.target_name = name
        self.target_query = query or name
        self.owns_ephemeris = own_ephemeris
        self._background = None
        self.browse_payload = {}
        self.browse_pass_due = 0.0
        self.browse_received_at = 0.0
        self._spacecraft_refreshing = False
        self._empty_pose = True
        self._pose_error: str | None = None
        self._time_formatter = time_formatter
        self._time_tooltip_formatter = time_tooltip_formatter
        self._az_forbidden_ranges = list(az_forbidden_ranges or [])
        self._el_forbidden_ranges = list(el_forbidden_ranges or [])

        self.setMinimumWidth(CARD_WIDTH)
        self.setMaximumWidth(CARD_WIDTH)
        sp = self.sizePolicy()
        sp.setHorizontalPolicy(QSizePolicy.Fixed)
        sp.setVerticalPolicy(QSizePolicy.Minimum)
        self.setSizePolicy(sp)
        self.setCursor(Qt.PointingHandCursor)
        _set_card_title(self, name)

        self._set_bg(CARD_IDLE)

        form = QFormLayout()
        form.setContentsMargins(8, 6, 8, 4)
        form.setHorizontalSpacing(6)
        form.setVerticalSpacing(1)

        self.lbl_aos = QLabel("-")
        self.lbl_los = QLabel("-")
        self.lbl_next = QLabel("-")
        self.lbl_dur = QLabel("-")
        self.lbl_maxel = QLabel("-")
        self.lbl_now = QLabel("-")
        for label in (
            self.lbl_aos,
            self.lbl_los,
            self.lbl_next,
            self.lbl_dur,
            self.lbl_maxel,
            self.lbl_now,
        ):
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)

        form.addRow("AOS:", self.lbl_aos)
        form.addRow("LOS:", self.lbl_los)
        form.addRow("NEXT:", self.lbl_next)
        form.addRow("DUR:", self.lbl_dur)
        form.addRow("AZ:", self.lbl_now)
        form.addRow("EL:", self.lbl_maxel)
        self.setLayout(form)

        self._press_ts = None
        self._press_pos = None
        for label in (
            self.lbl_aos,
            self.lbl_los,
            self.lbl_next,
            self.lbl_dur,
            self.lbl_maxel,
            self.lbl_now,
        ):
            label.installEventFilter(self)

        if self.owns_ephemeris:
            self.ephem.pose_updated.connect(self._on_pose_updated)
            self.ephem.start_object(self.key, self.obj_type, self.target_query, interval=0.5)

    def _compact_time(self, utc_str: str) -> str | None:
        if not utc_str:
            return None
        if callable(self._time_formatter):
            try:
                return self._time_formatter(utc_str, compact=True)
            except Exception:
                pass
        try:
            dt = datetime.strptime(utc_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            d_days = (dt.date() - now.date()).days
            hhmm = dt.strftime("%H:%M")
            if d_days == 0:
                return hhmm
            if -2 <= d_days <= 2:
                sign = "+" if d_days > 0 else "-"
                return f"{sign}{abs(d_days)}d {hhmm}"
            return dt.strftime("%m-%d %H:%M")
        except Exception:
            return utc_str

    def _tooltip_time(self, utc_str: str) -> str:
        if not utc_str:
            return "-"
        if callable(self._time_tooltip_formatter):
            try:
                return self._time_tooltip_formatter(utc_str)
            except Exception:
                pass
        return utc_str

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            self._press_ts = time.monotonic()
            self._press_pos = ev.globalPos()
        elif ev.type() == QEvent.MouseButtonRelease and ev.button() == Qt.LeftButton:
            if self._press_ts is not None and self._press_pos is not None:
                dt = time.monotonic() - self._press_ts
                moved = (ev.globalPos() - self._press_pos).manhattanLength()
                if dt < 0.35 and moved <= 6:
                    self.clicked.emit(self.obj_type, self.target_query)
        return False

    def _on_pose_updated(self, key: str, payload: dict):
        if key != self.key or not isinstance(payload, dict):
            return
        self.show_pose(payload)

    def show_pose(self, payload: dict) -> None:
        self._empty_pose = False
        aos_full = payload.get("aos_utc")
        los_full = payload.get("los_utc")

        self.lbl_aos.setText(self._compact_time(aos_full) or "-")
        self.lbl_los.setText(self._compact_time(los_full) or "-")
        self.lbl_aos.setToolTip(self._tooltip_time(aos_full))
        self.lbl_los.setToolTip(self._tooltip_time(los_full))

        next_text = format_next_event_countdown(payload)
        details = next_event_tooltip(payload)
        if self.obj_type == "Spacecraft":
            state = payload.get("occultation_state")
            if state == "occulted":
                next_text = "Occulted"
            elif state == "transition":
                next_text = "Occ. transition"
            elif state == "unknown" and payload.get("occulting_body"):
                next_text = "Occ. unknown"
            details = "\n".join(filter(None, (details, occultation_tooltip(payload))))
        self.lbl_next.setText(next_text)
        self.lbl_next.setToolTip(details)

        self.lbl_dur.setText(payload.get("dur_str") or "-")
        self.lbl_maxel.setText(format_elevation_summary(payload))
        self.lbl_now.setText(format_current_azimuth(payload))

        self._set_bg(
            card_background_color(
                payload,
                self._az_forbidden_ranges,
                self._el_forbidden_ranges,
            )
        )

    def clear_pose(self, error: str | None = None) -> None:
        for label in (self.lbl_aos, self.lbl_los, self.lbl_dur, self.lbl_maxel, self.lbl_now):
            label.setText("-")
            label.setToolTip("")
        self._empty_pose = True
        self._pose_error = error
        self._show_empty_status()
        self._set_bg(CARD_IDLE)

    def set_spacecraft_refreshing(self, refreshing: bool) -> None:
        if refreshing == self._spacecraft_refreshing:
            return
        self._spacecraft_refreshing = refreshing
        if self._empty_pose:
            self._show_empty_status()

    def _show_empty_status(self) -> None:
        if self._spacecraft_refreshing:
            text, tooltip = "Loading…", "Refreshing the spacecraft trajectory."
        elif self._pose_error:
            text, tooltip = "Unavailable", self._pose_error
        else:
            text, tooltip = "-", ""
        self.lbl_next.setText(text)
        self.lbl_next.setToolTip(f"<p>{escape(tooltip)}</p>" if tooltip else "")

    def show_cached_pose(self) -> None:
        payload = self.browse_payload
        if payload and time.monotonic() - self.browse_received_at < 15.0:
            self.show_available_pose(payload)
        else:
            self.clear_pose()

    def show_available_pose(self, payload: dict) -> None:
        error = payload.get("data_error")
        az = payload.get("az")
        el = payload.get("el_now_deg", payload.get("el"))
        if error or not all(isinstance(angle, (float, int)) and math.isfinite(angle) for angle in (az, el)):
            self.clear_pose(str(error or "Ephemeris unavailable in the local cache."))
        else:
            self.show_pose(payload)

    def set_forbidden_ranges(self, az_ranges, el_ranges) -> None:
        """Update reachability limits, for settings or future live RS485 data."""
        self._az_forbidden_ranges = list(az_ranges or [])
        self._el_forbidden_ranges = list(el_ranges or [])

    def _set_bg(self, color: str):
        if color != self._background:
            self._background = color
            self.setStyleSheet(_card_style(color))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.obj_type, self.target_query)
        super().mousePressEvent(event)

    def stop_updates(self) -> None:
        if self.owns_ephemeris:
            try:
                self.ephem.stop_object(self.key)
            except Exception:
                pass

    def closeEvent(self, event):
        self.stop_updates()
        super().closeEvent(event)


class FixedReferenceCard(QGroupBox):
    """Clickable static card for a configured fixed AZ/EL sky reference."""

    clicked = pyqtSignal(str, str)

    def __init__(
        self,
        name: str,
        description: str,
        azimuth: float,
        elevation: float,
        parent=None,
        az_forbidden_ranges=None,
        el_forbidden_ranges=None,
    ):
        super().__init__(name, parent)
        self.target_name = str(name)
        self.description = str(description or "-")
        self.azimuth = float(azimuth)
        self.elevation = float(elevation)
        self._az_forbidden_ranges = list(az_forbidden_ranges or [])
        self._el_forbidden_ranges = list(el_forbidden_ranges or [])

        self.setMinimumWidth(CARD_WIDTH)
        self.setMaximumWidth(CARD_WIDTH)
        policy = self.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Fixed)
        policy.setVerticalPolicy(QSizePolicy.Minimum)
        self.setSizePolicy(policy)
        self.setCursor(Qt.PointingHandCursor)
        _set_card_title(self, self.target_name)

        layout = QFormLayout(self)
        layout.setContentsMargins(8, 6, 8, 4)
        layout.setHorizontalSpacing(6)
        layout.setVerticalSpacing(1)
        self.description_label = QLabel(self.description, self)
        self.description_label.setToolTip(self.description)
        self.azimuth_label = QLabel(f"AZ: {self.azimuth:.1f}\N{DEGREE SIGN}", self)
        self.elevation_label = QLabel(f"EL: {self.elevation:.1f}\N{DEGREE SIGN}", self)
        for label in (self.description_label, self.azimuth_label, self.elevation_label):
            label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout.addRow(self.description_label)
        layout.addRow(self.azimuth_label)
        layout.addRow(self.elevation_label)
        spacer_line = QLabel(" ", self)
        spacer_line.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout.addRow(spacer_line)

        self._refresh_background()

    def _payload(self) -> dict:
        return {"az": self.azimuth, "el": self.elevation, "el_now_deg": self.elevation}

    def _refresh_background(self) -> None:
        color = card_background_color(
            self._payload(),
            self._az_forbidden_ranges,
            self._el_forbidden_ranges,
        )
        self.setStyleSheet(_card_style(color))

    def set_forbidden_ranges(self, az_ranges, el_ranges) -> None:
        self._az_forbidden_ranges = list(az_ranges or [])
        self._el_forbidden_ranges = list(el_ranges or [])
        self._refresh_background()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit("Reference", self.target_name)
        super().mousePressEvent(event)


class MultiTrackStrip(QWidget):
    """Show a page of complete cards, up to the width of the window."""

    page_changed = pyqtSignal()

    def __init__(
        self,
        ephem,
        on_pick,
        parent=None,
        time_formatter=None,
        time_tooltip_formatter=None,
        az_forbidden_ranges=None,
        el_forbidden_ranges=None,
    ):
        super().__init__(parent)
        self.ephem = ephem
        self.on_pick = on_pick
        self.cards = {}
        self._page_size = CARDS_PER_PAGE
        self._page_index = 0
        self._page_bounds = (0, 0, 0)
        self._time_formatter = time_formatter
        self._time_tooltip_formatter = time_tooltip_formatter
        self._az_forbidden_ranges = list(az_forbidden_ranges or [])
        self._el_forbidden_ranges = list(el_forbidden_ranges or [])

        content = QWidget(self)
        content.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.row = QHBoxLayout(content)
        self.row.setSizeConstraint(QLayout.SetNoConstraint)
        self.row.setContentsMargins(8, 2, 8, 2)
        self.row.setSpacing(8)
        self.row.setAlignment(Qt.AlignLeft | Qt.AlignTop)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(content, 1)
        self._controls = QWidget(self)
        controls = QHBoxLayout(self._controls)
        controls.setContentsMargins(8, 0, 8, 2)
        controls.setSpacing(6)
        controls.addStretch(1)
        self.previous_button = QToolButton(self._controls)
        self.previous_button.setArrowType(Qt.LeftArrow)
        self.previous_button.setToolTip("Previous page")
        self.previous_button.setAccessibleName("Previous page")
        self.page_label = QLabel(self._controls)
        self.next_button = QToolButton(self._controls)
        self.next_button.setArrowType(Qt.RightArrow)
        self.next_button.setToolTip("Next page")
        self.next_button.setAccessibleName("Next page")
        for widget in (self.previous_button, self.page_label, self.next_button):
            controls.addWidget(widget)
        outer.addWidget(self._controls)
        self._controls.hide()
        self._favorite_picker = None
        self.previous_button.clicked.connect(lambda: self._change_page(-1))
        self.next_button.clicked.connect(lambda: self._change_page(1))

    def _entry_count(self) -> int:
        return len(self.cards)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._fit_page_width()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.isVisible():
            self._fit_page_width()

    def _fit_page_width(self) -> None:
        margins = self.row.contentsMargins()
        spacing = self.row.spacing()
        available = self.width() - margins.left() - margins.right()
        capacity = max(1, min(CARDS_PER_PAGE, (available + spacing) // (CARD_WIDTH + spacing)))
        if capacity != self._page_size:
            self._page_index = self._page_index * self._page_size // capacity
            self._page_size = capacity
            self._update_page()

    def _change_page(self, offset: int) -> None:
        page = self._page_index + offset
        if 0 <= page * self._page_size < self._entry_count():
            self._page_index = page
            self._update_page()

    def _update_page(self, *, entries_changed: bool = False) -> None:
        count = self._entry_count()
        self._page_index = min(self._page_index, max(0, (count - 1) // self._page_size))
        start = self._page_index * self._page_size
        end = min(count, start + self._page_size)
        bounds = (start, end, count)
        if bounds == self._page_bounds and not entries_changed:
            return
        self._page_bounds = bounds
        self._render_page(start, end)
        paged = count > self._page_size
        for widget in (self.previous_button, self.page_label, self.next_button):
            widget.setVisible(paged)
        self._controls.setVisible(paged or self._favorite_picker is not None)
        self.previous_button.setEnabled(start > 0)
        self.next_button.setEnabled(end < count)
        self.page_label.setText(f"{start + 1}–{end} of {count}" if count else "")
        self.page_changed.emit()

    def _render_page(self, start: int, end: int) -> None:
        for index, card in enumerate(self.cards.values()):
            card.setVisible(start <= index < end)

    def add_target(
        self, obj_type: str, name: str, key: str = None, *, own_ephemeris: bool = True, query: str | None = None,
    ):
        key = key or _target_card_key(obj_type, query or name)
        if key in self.cards:
            return self.cards[key]

        card = MultiTrackCard(
            self.ephem,
            key,
            obj_type,
            name,
            time_formatter=self._time_formatter,
            time_tooltip_formatter=self._time_tooltip_formatter,
            az_forbidden_ranges=self._az_forbidden_ranges,
            el_forbidden_ranges=self._el_forbidden_ranges,
            own_ephemeris=own_ephemeris,
            query=query,
        )
        card.clicked.connect(lambda t=obj_type, n=name: self.on_pick(t, n))
        self.row.addWidget(card, 0, Qt.AlignTop)
        self.cards[key] = card
        self._update_page()
        return card

    def add_reference(self, name: str, description: str, azimuth: float, elevation: float, key: str = None):
        key = key or f"reference:{name}".lower().replace(" ", "_")
        if key in self.cards:
            return self.cards[key]
        card = FixedReferenceCard(
            name,
            description,
            azimuth,
            elevation,
            az_forbidden_ranges=self._az_forbidden_ranges,
            el_forbidden_ranges=self._el_forbidden_ranges,
        )
        card.clicked.connect(lambda obj_type, target_name: self.on_pick(obj_type, target_name))
        self.row.addWidget(card, 0, Qt.AlignTop)
        self.cards[key] = card
        self._update_page()
        return card

    def set_forbidden_ranges(self, az_ranges, el_ranges) -> None:
        self._az_forbidden_ranges = list(az_ranges or [])
        self._el_forbidden_ranges = list(el_ranges or [])
        for card in self.cards.values():
            card.set_forbidden_ranges(self._az_forbidden_ranges, self._el_forbidden_ranges)

    def stop_all(self):
        for card in self.cards.values():
            if isinstance(card, MultiTrackCard):
                card.stop_updates()


class FavoriteTrackStrip(MultiTrackStrip):
    """Display one page of saved targets without starting ephemeris subscriptions."""

    def __init__(
        self, ephem, on_pick, favorites, parent=None, *, references=None,
        save_reference=None, delete_reference=None, **card_options,
    ):
        super().__init__(ephem, on_pick, parent=parent, **card_options)
        self._entries = ()
        self._references = references
        self._reference_actions = {}
        self._delete_reference_button = None
        self._empty = QLabel("No favorites. Use the Favorite column in Target.", self)
        self.row.addWidget(self._empty)
        self.row.setContentsMargins(2, 2, 2, 2)
        if references is not None:
            button = QToolButton(self._controls)
            button.setText("Choose favorites")
            button.setPopupMode(QToolButton.InstantPopup)
            menu = QMenu(button)
            button.setMenu(menu)
            self._favorite_picker = button
            self._controls.layout().insertWidget(0, button)
            if delete_reference is not None:
                delete = QToolButton(self._controls)
                delete.setObjectName("deleteUserReference")
                delete.setText("Delete Reference…")
                delete.setToolTip("Remove a saved reference, including one hidden from favorites.")
                delete.clicked.connect(delete_reference)
                self._controls.layout().insertWidget(0, delete)
                self._delete_reference_button = delete
            if save_reference is not None:
                save = QToolButton(self._controls)
                save.setText("Save Current Position…")
                save.setToolTip("Save the live antenna position as a fixed reference.")
                save.clicked.connect(save_reference)
                self._controls.layout().insertWidget(0, save)
            self.update_references(references, favorites)

    def update_references(self, references, favorites) -> None:
        self._references = references
        menu = self._favorite_picker.menu()
        menu.clear()
        self._reference_actions.clear()
        for reference in references.values():
            name = reference["name"]
            action = menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(favorites.contains("Reference", name))
            action.toggled.connect(lambda enabled, name=name: favorites.set_favorite("Reference", name, enabled))
            self._reference_actions[name.casefold()] = action
        self._favorite_picker.setVisible(bool(references))
        if self._delete_reference_button is not None:
            self._delete_reference_button.setEnabled(bool(references))
        self._entries = ()
        self.set_entries(favorites.entries("Reference"))

    def set_entries(self, entries: tuple[FavoriteTarget, ...]) -> None:
        if self._references is not None:
            entries = tuple(entry for entry in entries if entry.query.casefold() in self._references)
            selected = {entry.query.casefold() for entry in entries}
            for name, action in self._reference_actions.items():
                with QSignalBlocker(action):
                    action.setChecked(name in selected)
        if entries != self._entries or not self.cards:
            self._entries = entries
            self._update_page(entries_changed=True)

    def _entry_count(self) -> int:
        return len(self._entries)

    def _render_page(self, start: int, end: int) -> None:
        for card in self.cards.values():
            self.row.removeWidget(card)
            card.hide()
            card.deleteLater()
        self.cards.clear()
        for favorite in self._entries[start:end]:
            if self._references is None:
                self.add_target(favorite.object_type, favorite.label, query=favorite.query, own_ephemeris=False)
            else:
                reference = self._references[favorite.query.casefold()]
                self.add_reference(reference["name"], reference["description"], reference["azimuth"], reference["elevation"])
        self._empty.setVisible(not self._entries)
        if self._references is not None:
            self._empty.setText("No favorite references." if self._references else "No references configured.")


class MultiTrackTabsManager:
    """Manage one MultiTrackStrip per page in a QTabWidget."""

    def __init__(
        self,
        ephem,
        on_pick,
        tab_widget: QTabWidget,
        time_formatter=None,
        time_tooltip_formatter=None,
        az_forbidden_ranges=None,
        el_forbidden_ranges=None,
    ):
        self.ephem = ephem
        self.on_pick = on_pick
        self.tab_widget = tab_widget
        self._strips_by_page = {}
        self._favorite_strips = {}
        self._favorites = None
        self._primary_pose = {}
        self._submit_browse = None
        self._browse_job = None
        self._browse_index = 0
        self._next_browse_pass = 0.0
        self._spacecraft_interest: tuple[str, ...] = ()
        self._next_spacecraft_warmup = 0.0
        self._browse_timer = QTimer(tab_widget)
        self._browse_timer.setInterval(400)
        self._browse_timer.timeout.connect(self._browse_tick)
        self._time_formatter = time_formatter
        self._time_tooltip_formatter = time_tooltip_formatter
        self._az_forbidden_ranges = list(az_forbidden_ranges or [])
        self._el_forbidden_ranges = list(el_forbidden_ranges or [])

    def _page_for(self, tab) -> QWidget | None:
        if isinstance(tab, QWidget):
            return tab
        if isinstance(tab, str):
            text = tab.strip().lower()
            for index in range(self.tab_widget.count()):
                if self.tab_widget.tabText(index).strip().lower() == text:
                    return self.tab_widget.widget(index)
        return None

    def _ensure_strip(self, page: QWidget) -> MultiTrackStrip:
        strip = self._strips_by_page.get(page)
        if strip is not None:
            return strip

        strip = MultiTrackStrip(
            self.ephem,
            self.on_pick,
            parent=page,
            time_formatter=self._time_formatter,
            time_tooltip_formatter=self._time_tooltip_formatter,
            az_forbidden_ranges=self._az_forbidden_ranges,
            el_forbidden_ranges=self._el_forbidden_ranges,
        )
        self._mount_strip(page, strip)
        return strip

    def _mount_strip(self, page: QWidget, strip: MultiTrackStrip) -> None:
        layout = page.layout()
        if layout is None:
            layout = QVBoxLayout(page)
            layout.setContentsMargins(4, 2, 4, 2)
            layout.setSpacing(4)
        layout.addWidget(strip)
        self._strips_by_page[page] = strip
        strip.page_changed.connect(lambda: self._on_strip_page_changed(strip))

    def add_target(self, tab, obj_type: str, name: str, key: str = None, *, own_ephemeris: bool = True):
        page = self._page_for(tab)
        if page is None:
            raise ValueError(f"Unknown tab {tab!r}")
        strip = self._ensure_strip(page)
        return strip.add_target(obj_type=obj_type, name=name, key=key, own_ephemeris=own_ephemeris)

    def bind_favorites(
        self, favorites: FavoriteTargets, *, fixed_references=(), submit_task=None,
        save_reference=None, delete_reference=None,
    ) -> None:
        """Populate the favorite tabs and schedule local previews in a separate worker."""
        if self._favorites is not None:
            return
        self._favorites = favorites
        self._submit_browse = submit_task
        references = {reference["name"].casefold(): reference for reference in fixed_references}
        for object_type, title in _FAVORITE_TABS:
            page = self._page_for(title)
            if page is None:
                page = QWidget(self.tab_widget)
                name = "references" if object_type == "Reference" else object_type.casefold().replace(" ", "_")
                page.setObjectName(f"tab_{name}")
                self.tab_widget.addTab(page, title)
            strip = FavoriteTrackStrip(
                self.ephem,
                self.on_pick,
                favorites,
                parent=page,
                references=references if object_type == "Reference" else None,
                save_reference=save_reference if object_type == "Reference" else None,
                delete_reference=delete_reference if object_type == "Reference" else None,
                time_formatter=self._time_formatter,
                time_tooltip_formatter=self._time_tooltip_formatter,
                az_forbidden_ranges=self._az_forbidden_ranges,
                el_forbidden_ranges=self._el_forbidden_ranges,
            )
            self._favorite_strips[object_type] = strip
            self._mount_strip(page, strip)
            self._refresh_favorite_strip(object_type, strip)
            self._fit_fixed_tab_height(page, strip)
        favorites.changed.connect(self._on_favorites_changed)
        self.ephem.pose_updated.connect(self._on_primary_pose)
        self.tab_widget.currentChanged.connect(self._on_page_changed)
        if submit_task is not None:
            self._browse_timer.start()

    def _refresh_favorite_strip(self, object_type: str, strip: FavoriteTrackStrip) -> None:
        strip.set_entries(self._favorites.entries(object_type))

    def update_references(self, references):
        strip = self._favorite_strips.get("Reference")
        if strip is not None:
            strip.update_references(references, self._favorites)

    def invalidate_geometry(self):
        if self._browse_job is not None:
            self._browse_job[0].cancel()
            self._browse_job = None
        self._primary_pose = None
        for strip in self._strips_by_page.values():
            for card in strip.cards.values():
                if isinstance(card, MultiTrackCard):
                    card.browse_payload = {}
                    card.browse_received_at = 0.0
        self._on_page_changed()

    def _on_strip_page_changed(self, strip: MultiTrackStrip) -> None:
        if strip is self._favorite_strips.get("Reference"):
            card_height = self._ephemeris_card_height()
            if card_height is not None:
                for card in strip.cards.values():
                    card.setFixedHeight(card_height)
        if strip is self._strips_by_page.get(self.tab_widget.currentWidget()):
            self._on_page_changed()

    def _on_favorites_changed(self, object_type: str, _query: str, _enabled: bool) -> None:
        strip = self._favorite_strips.get(object_type)
        if strip is not None:
            self._refresh_favorite_strip(object_type, strip)
            self._show_primary_pose()

    def _card_for_primary(self) -> MultiTrackCard | None:
        if not self._primary_pose:
            return None
        object_type = self._primary_pose.get("object_type")
        name = self._primary_pose.get("name")
        if not isinstance(name, str):
            return None
        key = _target_card_key(object_type, name)
        for strip in self._strips_by_page.values():
            card = strip.cards.get(key)
            if isinstance(card, MultiTrackCard):
                return card
        return None

    def _show_primary_pose(self) -> None:
        card = self._card_for_primary()
        if card is not None:
            card.show_available_pose(self._primary_pose)

    def _on_primary_pose(self, key: str, payload: dict) -> None:
        if key != "primary" or not isinstance(payload, dict):
            return
        previous = self._card_for_primary()
        self._primary_pose = payload
        if previous is not None and previous is not self._card_for_primary():
            previous.show_cached_pose()
        self._show_primary_pose()

    def _on_page_changed(self, _index: int = -1) -> None:
        self._browse_index = 0
        strip = self._strips_by_page.get(self.tab_widget.currentWidget())
        for card in self._visible_browse_cards(strip):
            card.show_cached_pose()
        self._show_primary_pose()

    def _browse_tick(self) -> None:
        strip = self._strips_by_page.get(self.tab_widget.currentWidget()) if self.tab_widget.isVisible() else None
        primary = self._card_for_primary()
        visible = self._visible_browse_cards(strip)
        self._warm_visible_spacecraft(visible)
        if self._browse_job is not None:
            future, owner, card = self._browse_job
            if not future.done():
                return
            self._browse_job = None
            if owner is strip and card in visible:
                try:
                    pose = future.result()
                except Exception:
                    pose = {"data_error": "Ephemeris unavailable in the local cache."}
                if pose.get("data_error") or pose.get("az") is None or pose.get("el") is None:
                    card.browse_payload = pose
                else:
                    card.browse_payload = {**card.browse_payload, "data_error": None, **pose}
                card.browse_received_at = time.monotonic()
                if card is not primary:
                    card.show_cached_pose()
        visible = [card for card in visible if card is not primary]
        if not visible:
            return
        card = visible[self._browse_index % len(visible)]
        self._browse_index += 1
        now = time.monotonic()
        include_pass = (
            card.browse_payload.get("az") is not None
            and now >= card.browse_pass_due and now >= self._next_browse_pass
        )
        if include_pass:
            card.browse_pass_due = now + 60.0
            self._next_browse_pass = now + 3.0
        service = getattr(self.ephem, "service", self.ephem)
        try:
            future = self._submit_browse(service.browse_pose, card.obj_type, card.target_query, include_pass=include_pass)
        except RuntimeError:
            self._browse_timer.stop()
            return
        self._browse_job = (future, strip, card)

    @staticmethod
    def _visible_browse_cards(strip: MultiTrackStrip | None) -> list[MultiTrackCard]:
        if strip is None:
            return []
        return [
            card for card in strip.cards.values()
            if isinstance(card, MultiTrackCard) and not card.owns_ephemeris and not card.isHidden()
        ]

    def _warm_visible_spacecraft(self, visible: list[MultiTrackCard]) -> None:
        spacecraft = [card for card in visible if card.obj_type == "Spacecraft"]
        names = tuple(card.target_query for card in spacecraft)
        now = time.monotonic()
        queue_refresh = getattr(self.ephem, "queue_spacecraft_refresh", None)
        if names and callable(queue_refresh) and (
            names != self._spacecraft_interest or now >= self._next_spacecraft_warmup
        ):
            queue_refresh(names, priority=_SPACECRAFT_FAVORITE_PRIORITY)
            self._next_spacecraft_warmup = now + _SPACECRAFT_WARMUP_INTERVAL_S
        self._spacecraft_interest = names

        refresh_status = getattr(self.ephem, "spacecraft_refresh_status", None)
        if callable(refresh_status):
            for card in spacecraft:
                status = refresh_status(card.target_query)
                card.set_spacecraft_refreshing(status in ("queued", "fetching"))

    def _fit_fixed_tab_height(self, page: QWidget, strip: FavoriteTrackStrip) -> None:
        tabs = self.tab_widget
        if tabs.minimumHeight() != tabs.maximumHeight():
            return
        card_height = self._ephemeris_card_height()
        if card_height is None:
            return
        layouts = (page.layout(), strip.layout(), strip.row, strip._controls.layout())
        margins = sum(layout.contentsMargins().top() + layout.contentsMargins().bottom() for layout in layouts)
        chrome = tabs.tabBar().sizeHint().height() + 2 * tabs.style().pixelMetric(QStyle.PM_DefaultFrameWidth)
        footer = strip.previous_button.sizeHint().height()
        if strip._favorite_picker is not None:
            footer = max(footer, strip._favorite_picker.sizeHint().height())
        height = card_height + margins + chrome + footer
        if height > tabs.minimumHeight():
            tabs.setFixedHeight(height)

    def clear_spacecraft_pose(self) -> None:
        card = self._card_for_primary()
        self._primary_pose = {}
        if card is not None:
            card.show_cached_pose()

    def add_reference(self, tab, name: str, description: str, azimuth: float, elevation: float, key: str = None):
        page = self._page_for(tab)
        if page is None:
            raise ValueError(f"Unknown tab {tab!r}")
        strip = self._ensure_strip(page)
        card = strip.add_reference(name, description, azimuth, elevation, key=key)
        ephemeris_height = self._ephemeris_card_height()
        if ephemeris_height is not None:
            card.setFixedHeight(ephemeris_height)
        return card

    def _ephemeris_card_height(self) -> int | None:
        """Return the platform-specific natural height of an existing ephemeris card."""
        for strip in self._strips_by_page.values():
            for card in strip.cards.values():
                if isinstance(card, MultiTrackCard):
                    height = int(card.sizeHint().height())
                    if height > 0:
                        return height
        return None

    def stop_all(self):
        self._browse_timer.stop()
        if self._browse_job is not None:
            self._browse_job[0].cancel()
            self._browse_job = None
        for strip in list(self._strips_by_page.values()):
            strip.stop_all()

    def set_forbidden_ranges(self, az_ranges, el_ranges) -> None:
        """Apply updated antenna limits to existing and future cards."""
        self._az_forbidden_ranges = list(az_ranges or [])
        self._el_forbidden_ranges = list(el_ranges or [])
        for strip in self._strips_by_page.values():
            strip.set_forbidden_ranges(self._az_forbidden_ranges, self._el_forbidden_ranges)
