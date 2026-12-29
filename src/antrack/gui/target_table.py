"""Browse target catalogs with a separate, bounded local ephemeris calculation."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import ceil, isfinite
from time import monotonic

from PyQt5.QtCore import QAbstractTableModel, QModelIndex, QSignalBlocker, QTimer, Qt, pyqtSignal
from PyQt5.QtGui import QBrush, QColor, QPalette
from PyQt5.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu,
    QPushButton, QTableView,
    QStyle, QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget,
)

from antrack.gui.event_countdown import format_next_event_countdown, next_event_tooltip
from antrack.gui.spacecraft_visibility import occultation_tooltip
from antrack.gui.target_categories import SOLAR_SYSTEM_BODIES, TARGET_CATEGORIES
from antrack.tracking.custom_tracking import BUILTINS, lookup, source_label
from antrack.tracking.hipparcos_catalog import hipparcos_star_id


PREVIEW_LIMIT = 8
BROWSE_CACHE_LIMIT = 256
POSE_REFRESH_S = 2.0
PASS_REFRESH_S = 90.0
PASS_INTERVAL_S = 0.75


@dataclass(frozen=True, slots=True)
class TargetEntry:
    object_type: str
    query: str
    name: str
    availability: str = "Catalog"
    source: str = ""
    identity: tuple[str, str] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        hip = hipparcos_star_id(self.query) if self.object_type == "Star" else None
        key = str(hip) if hip is not None else self.query.casefold()
        object.__setattr__(self, "identity", (self.object_type, key))


def custom_entry(obj):
    kind = "Catalog" if obj.query in BUILTINS else "User defined"
    return TargetEntry(obj.category, obj.query, obj.name, kind, source_label(obj))


def _catalog_rows(service, object_type: str, group: str):
    if object_type == "Artificial Satellite":
        groups = service.tle_groups(cached_only=True)
        group = group if group in groups else next(iter(groups), "")
        entries = [
            TargetEntry(object_type, str(norad) if isinstance(norad, int) and norad >= 0 else name, name)
            for name, norad in service.tle_list_satellites(group, cached_only=True) if name
        ] if group else []
    elif object_type == "Radio Source":
        groups = service.rs_groups()
        group = group if group in groups else next(iter(groups), "")
        entries = [TargetEntry(object_type, name, name) for name in service.rs_list_sources(group)] if group else []
    elif object_type == "Spacecraft":
        groups = service.sc_groups()
        group = group if group in groups else next(iter(groups), "")
        availability = "Archived" if group == "Archived" else "Catalog"
        entries = [
            TargetEntry(object_type, name, name, availability) for name in service.sc_list_spacecrafts(group)
        ] if group else []
    else:
        groups = []
        group = ""
        if object_type == "Star":
            entries = [TargetEntry(object_type, query, name) for query, name in service.star_catalog_entries()]
        else:
            entries = [TargetEntry(object_type, name, name) for name in SOLAR_SYSTEM_BODIES]
    targets = getattr(service, "custom_targets", None)
    if targets is not None and not (object_type == "Spacecraft" and group == "Archived"):
        entries.extend(custom_entry(obj) for obj in targets.all() if obj.category == object_type)
    if object_type != "Star":
        entries = list({entry.identity: entry for entry in entries}.values())
    entries.sort(key=lambda entry: entry.name.casefold())
    status = service.data_status(object_type, None if object_type == "Spacecraft" else group or None)
    return groups, group, entries, status


def _angle(value):
    return f"{value:.2f}°" if isinstance(value, (int, float)) and isfinite(value) else "—"


def _upcoming_aos(pose, now):
    value = pose.get("next_aos_utc") or pose.get("aos_utc")
    return value if isinstance(value, str) and value > now else None


def _browse_rows(service, entries, include_pass):
    poses = []
    for entry in entries:
        try:
            pose = service.browse_pose(entry.object_type, entry.query, include_pass=include_pass)
        except Exception:
            pose = {"az": None, "el": None, "visible_now": None, "data_error": "Cached ephemeris unavailable"}
        if (entry.object_type == "Spacecraft" and pose.get("data_error")
                and pose.get("custom_source") in (None, "horizons")
                and pose.get("ephemeris_source") != "Expired ephemeris"):
            refresh_status = getattr(service, "spacecraft_refresh_status", None)
            if callable(refresh_status):
                state = refresh_status(entry.query)
                if state in ("queued", "fetching", "cooldown", "unavailable"):
                    pose = {**pose, "ephemeris_refresh": state}
        poses.append((entry.identity, pose))
    return poses


class _TargetModel(QAbstractTableModel):
    columns = ("★", "Object", "AZ", "EL", "Visibility", "Next", "Next AOS", "LOS", "Duration")

    def __init__(self, format_time, parent):
        super().__init__(parent)
        self.rows: list[TargetEntry] = []
        self.positions: dict[tuple[str, str], int] = {}
        self.poses: dict[tuple[str, str], dict] = {}
        self.active: tuple[str, str] | None = None
        self.format_time = format_time
        self.favorites = None

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.columns[section]
        if orientation == Qt.Horizontal and role == Qt.ToolTipRole:
            return {
                0: "Favorite",
                4: "Sort by visibility for rows with available positions",
                5: "Next AOS or LOS",
                6: "Sort by upcoming AOS for rows with available predictions",
            }.get(section)
        return None

    def _is_favorite_supported(self, entry):
        return (
            self.favorites is not None and entry.availability != "Search"
            and self.favorites.supports(entry.object_type)
        )

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid() and index.column() == 0 and self._is_favorite_supported(self.rows[index.row()]):
            return flags | Qt.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.EditRole):
        if not index.isValid() or index.column() != 0 or role != Qt.CheckStateRole:
            return False
        entry = self.rows[index.row()]
        if not self._is_favorite_supported(entry):
            return False
        self.favorites.set_favorite(entry.object_type, entry.query, value == Qt.Checked, label=entry.name)
        return True

    def refresh_favorites(self, *_args):
        if self.rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, 0), [Qt.CheckStateRole])

    def replace(self, rows):
        if self.rows == rows:
            return
        self.beginResetModel()
        self.rows = rows
        self.positions = {entry.identity: index for index, entry in enumerate(rows)}
        self.endResetModel()

    def update_pose(self, identity, payload):
        if payload is None:
            self.poses.pop(identity, None)
        else:
            self.poses[identity] = payload
        index = self.positions.get(identity)
        if index is not None:
            self.dataChanged.emit(self.index(index, 0), self.index(index, len(self.columns) - 1))

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        entry = self.rows[index.row()]
        pose = self.poses.get(entry.identity, {})
        column = index.column()
        if role == Qt.CheckStateRole and column == 0 and self._is_favorite_supported(entry):
            return (
                Qt.Checked if self.favorites.contains(entry.object_type, entry.query, label=entry.name)
                else Qt.Unchecked
            )
        if role == Qt.ToolTipRole:
            if column == 1:
                if entry.source:
                    return f"{entry.name} · {entry.source}" + (
                        "\nRight-click to edit, duplicate or delete." if entry.availability == "User defined" else ""
                    )
                if entry.object_type == "Artificial Satellite" and entry.query.isdecimal():
                    return f"{entry.name} · NORAD {entry.query}"
                return entry.name
            if column == 4 and pose.get("data_error"):
                refresh = pose.get("ephemeris_refresh")
                if refresh in ("queued", "fetching"):
                    return "Waiting for a trajectory from JPL Horizons."
                if refresh == "cooldown":
                    return "Horizons is temporarily unavailable. A retry is scheduled after the cooldown."
                if refresh == "unavailable":
                    return "Horizons does not provide a trajectory covering the current time."
                return pose["data_error"]
            if column == 5:
                return next_event_tooltip(pose)
            if column == 4:
                threshold = pose.get("horizon_el_deg")
                horizon = f"Horizon at this azimuth: {threshold:.2f}°" if threshold is not None else ""
                return "\n".join(filter(None, (horizon, occultation_tooltip(pose))))
        if role != Qt.DisplayRole:
            return None
        if column == 1:
            title = ("✎ " if entry.availability == "User defined" else "") + entry.name
            return f"{title} · Active" if entry.identity == self.active else title
        if column in (2, 3):
            return _angle(pose.get("az" if column == 2 else "el"))
        if column == 4:
            visible = pose.get("visible_now")
            if pose.get("data_error"):
                if pose.get("ephemeris_refresh") in ("queued", "fetching"):
                    return "Fetching…"
                if pose.get("ephemeris_refresh") == "cooldown":
                    return "Retry later"
                return "No data"
            if visible is None:
                return "—"
            if visible:
                if pose.get("occultation_state") == "occulted":
                    return "Occulted"
                if pose.get("occulting_body") and pose.get("occultation_state") in {"unknown", "transition"}:
                    return "Unverified"
                return "Visible"
            return "Below site horizon" if (pose.get("horizon_el_deg") or 0.0) > 0 else "Below horizon"
        if column == 5:
            return format_next_event_countdown(pose)
        if column in (6, 7):
            event_time = (
                _upcoming_aos(pose, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
                if column == 6 else pose.get("los_utc")
            )
            return self.format_time(event_time) if event_time else "—"
        if column == 8:
            return pose.get("dur_str") or "—"
        return None


class _VisibilityDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        text = index.data(Qt.DisplayRole)
        if text not in ("Visible", "Below horizon", "Below site horizon", "Occulted", "Unverified"):
            super().paint(painter, option, index)
            return
        styled = QStyleOptionViewItem(option)
        self.initStyleOption(styled, index)
        background = QColor("#173b62")
        foreground = QColor({"Visible": "#78ee9c", "Unverified": "#ffcc78"}.get(text, "#ffb0aa"))
        styled.backgroundBrush = QBrush(background)
        styled.palette.setColor(QPalette.Highlight, background)
        styled.palette.setColor(QPalette.Text, foreground)
        styled.palette.setColor(QPalette.HighlightedText, foreground)
        styled.widget.style().drawControl(QStyle.CE_ItemViewItem, styled, painter, styled.widget)


class _TargetView(QTableView):
    resized = pyqtSignal()
    row_requested = pyqtSignal(QModelIndex)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            current = self.currentIndex()
            if current.isValid():
                if event.key() == Qt.Key_Space and current.column() == 0 and current.flags() & Qt.ItemIsUserCheckable:
                    current.model().setData(
                        current, Qt.Unchecked if current.data(Qt.CheckStateRole) == Qt.Checked else Qt.Checked,
                        Qt.CheckStateRole,
                    )
                else:
                    self.row_requested.emit(current.sibling(current.row(), 1))
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.resized.emit()


class TargetTable(QWidget):
    """A target browser whose preview subscriptions never issue motor commands."""

    target_requested = pyqtSignal(object)
    custom_requested = pyqtSignal(str, object)

    def __init__(self, *, submit_task, format_time, parent=None):
        super().__init__(parent)
        self._submit_task = submit_task
        self._ephem = None
        self._catalog_job = None
        self._catalog_request = None
        self._catalog_version = None
        self._star_catalog = None
        self._all_rows: list[TargetEntry] = []
        self._active: TargetEntry | None = None
        self._motion_active = False
        self._sort_column = 1
        self._sort_order = Qt.AscendingOrder
        self._browse_work = None
        self._browse_generation = 0
        self._browse_context = None
        self._pose_times = OrderedDict()
        self._pass_times = {}
        self._next_pass_at = 0.0

        self.type_combo = QComboBox(self)
        self.type_combo.setAccessibleName("Target type")
        for object_type, label in TARGET_CATEGORIES:
            self.type_combo.addItem(label, object_type)
        self.group_combo = QComboBox(self)
        self.group_combo.setAccessibleName("Catalog group")
        self.group_combo.hide()
        self.search = QLineEdit(self)
        self.search.setPlaceholderText("Find a name or identifier")
        self.add_object = QPushButton("+ Add object…", self)
        self.add_object.clicked.connect(lambda: self.custom_requested.emit("add", None))
        self.user_only = QCheckBox("User defined", self)
        self.user_only.toggled.connect(self._apply_filter)
        self.active_label = QLabel("No active target", self)
        self.active_label.setTextFormat(Qt.PlainText)
        self.catalog_label = QLabel(self)
        self.catalog_label.setWordWrap(True)
        self.view = _TargetView(self)
        self.view.setObjectName("targetTable")
        self.view.setAccessibleName("Target catalog")
        self.view.setToolTip("Click a row or press Enter to select the target. Use Track to start motion.")
        self.model = _TargetModel(format_time, self.view)
        self.view.setModel(self.model)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.setSelectionMode(QAbstractItemView.SingleSelection)
        self.view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.view.setAlternatingRowColors(True)
        self.view.verticalHeader().hide()
        self.view.verticalHeader().setDefaultSectionSize(26)
        self.view.setItemDelegateForColumn(4, _VisibilityDelegate(self.view))
        header = self.view.horizontalHeader()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setSortIndicator(self._sort_column, self._sort_order)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        for column, width in ((0, 32), (2, 52), (3, 52), (4, 98), (5, 93), (6, 65), (7, 65), (8, 63)):
            self.view.setColumnWidth(column, width)

        filters = QHBoxLayout()
        filters.addWidget(self.type_combo)
        filters.addWidget(self.group_combo)
        filters.addWidget(self.search, 1)
        filters.addWidget(self.add_object)
        active = QHBoxLayout()
        active.addWidget(self.active_label, 1)
        active.addWidget(self.user_only)
        layout = QVBoxLayout(self)
        layout.addLayout(filters)
        layout.addLayout(active)
        layout.addWidget(self.view, 1)
        layout.addWidget(self.catalog_label)

        self._catalog_poll = QTimer(self)
        self._catalog_poll.setInterval(60)
        self._catalog_poll.timeout.connect(self._finish_catalog)
        self._browse_timer = QTimer(self)
        self._browse_timer.setSingleShot(True)
        self._browse_timer.timeout.connect(self._poll_browse)
        self.type_combo.currentIndexChanged.connect(self._type_changed)
        self.group_combo.currentIndexChanged.connect(self._catalog_changed)
        self.search.textChanged.connect(self._apply_filter)
        self.search.returnPressed.connect(self._activate_current)
        self.view.clicked.connect(self._activate_row)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._custom_menu)
        self.view.row_requested.connect(self._activate_row)
        header.sectionClicked.connect(self._sort_by)
        self.view.resized.connect(self._schedule_browse)
        self.view.verticalScrollBar().valueChanged.connect(lambda _value: self._schedule_browse())

    def _custom_menu(self, point):
        index = self.view.indexAt(point)
        if not index.isValid():
            return
        entry = self.model.rows[index.row()]
        if not entry.source:
            return
        menu = QMenu(self)
        actions = {}
        if entry.availability == "User defined":
            actions[menu.addAction("Edit object…")] = "edit"
        actions[menu.addAction("Duplicate object…")] = "duplicate"
        if entry.availability == "User defined":
            menu.addSeparator()
            actions[menu.addAction("Delete object…")] = "delete"
        chosen = menu.exec_(self.view.viewport().mapToGlobal(point))
        if chosen in actions:
            self.custom_requested.emit(actions[chosen], entry)
        menu.deleteLater()

    def reload_custom(self, entry=None):
        self._catalog_poll.stop()
        if self._catalog_job is not None:
            self._catalog_job.cancel()
            self._catalog_job = None
        self._star_catalog = None
        if entry:
            with QSignalBlocker(self.type_combo), QSignalBlocker(self.group_combo):
                self.type_combo.setCurrentIndex(self.type_combo.findData(entry.object_type))
                self.group_combo.clear()
        self._discard_browse(clear_cache=True, preserve_primary=False)
        self._catalog_changed()

    def bind_favorites(self, favorites):
        previous = self.model.favorites
        if previous is favorites:
            return
        if previous is not None:
            previous.changed.disconnect(self.model.refresh_favorites)
        self.model.favorites = favorites
        if favorites is not None:
            favorites.changed.connect(self.model.refresh_favorites)
        self.model.refresh_favorites()

    def bind_ephemeris(self, adapter):
        if self._ephem is adapter:
            return
        if self._ephem is not None:
            self.close_browser()
        self._ephem = adapter
        adapter.pose_updated.connect(self._on_pose)
        self.refresh_catalog()

    def refresh_catalog(self):
        if self._ephem is None or self._catalog_job is not None:
            return
        object_type = self.type_combo.currentData()
        if object_type == "Star" and self._star_catalog is not None:
            if self._all_rows is not self._star_catalog[2]:
                self._show_catalog(*self._star_catalog)
            return
        self._catalog_request = object_type, self.group_combo.currentText()
        try:
            service = getattr(self._ephem, "service", self._ephem)
            self._catalog_job = self._submit_task(_catalog_rows, service, *self._catalog_request)
        except RuntimeError:
            return
        self._catalog_poll.start()

    def _finish_catalog(self):
        if self._catalog_job is None or not self._catalog_job.done():
            return
        job, self._catalog_job = self._catalog_job, None
        self._catalog_poll.stop()
        if self._catalog_request != (self.type_combo.currentData(), self.group_combo.currentText()):
            self.refresh_catalog()
            return
        try:
            catalog = job.result()
        except Exception:
            self.catalog_label.setText("Catalog unavailable.")
            return
        if self._catalog_request[0] == "Star" and catalog[2]:
            self._star_catalog = catalog
        self._show_catalog(*catalog)

    def _show_catalog(self, groups, current, rows, status):
        with QSignalBlocker(self.group_combo):
            self.group_combo.clear()
            self.group_combo.addItems(groups)
            self.group_combo.setCurrentText(current)
        self.group_combo.setVisible(bool(groups))
        updated_at = status.get("updated_at")
        if self._catalog_version is not None and updated_at != self._catalog_version:
            self._discard_browse(clear_cache=True)
        self._catalog_version = updated_at
        self._all_rows = rows
        self._apply_filter()
        date = datetime.fromtimestamp(updated_at).strftime("%Y-%m-%d %H:%M") if isinstance(updated_at, (int, float)) else ""
        count = "1 target" if len(rows) == 1 else f"{len(rows)} targets"
        self.catalog_label.setText(count + (f" · Catalog updated {date}" if date else ""))
        self.catalog_label.setToolTip(status.get("source_url") or "")

    def _type_changed(self):
        with QSignalBlocker(self.group_combo):
            self.group_combo.clear()
        self.group_combo.hide()
        self._catalog_changed()

    def _catalog_changed(self):
        self._discard_browse(clear_cache=True)
        self._catalog_version = None
        self._all_rows = []
        self.search.clear()
        self._apply_filter()
        self.catalog_label.setText("Loading catalog…")
        self.refresh_catalog()

    def _sort_by(self, column):
        if column not in (1, 4, 6):
            return
        self._sort_order = (
            Qt.DescendingOrder if column == self._sort_column and self._sort_order == Qt.AscendingOrder
            else Qt.AscendingOrder
        )
        self._sort_column = column
        self.view.horizontalHeader().setSortIndicator(column, self._sort_order)
        self._apply_filter(restore_scroll=False)

    def _sorted_rows(self, rows):
        descending = self._sort_order == Qt.DescendingOrder
        if self._sort_column == 1:
            return list(reversed(rows)) if descending else rows
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        known, unknown = [], []
        for entry in rows:
            pose = self.model.poses.get(entry.identity, {})
            if pose.get("data_error"):
                unknown.append(entry)
                continue
            value = pose.get("visible_now") if self._sort_column == 4 else _upcoming_aos(pose, now)
            if self._sort_column == 4 and value is True:
                state = pose.get("occultation_state")
                if state == "occulted":
                    value = False
                elif pose.get("occulting_body") and state in {"unknown", "transition"}:
                    value = None
            if self._sort_column == 4 and isinstance(value, bool):
                known.append((not value, entry))
            elif isinstance(value, str):
                known.append((value, entry))
            else:
                unknown.append(entry)
        known.sort(key=lambda item: item[0], reverse=descending)
        return [entry for _, entry in known] + unknown

    def _apply_filter(self, *, restore_scroll=True):
        selected = self.current_entry()
        row_at_top = self.view.rowAt(0)
        top_entry = self.model.rows[row_at_top] if 0 <= row_at_top < len(self.model.rows) else None
        search = self.search.text().strip()
        query = search.casefold()
        object_type = self.type_combo.currentData()
        if object_type == "Star" and query.startswith("hip"):
            query = "hip " + query[3:].strip()
        rows = self._all_rows if not query else [
            row for row in self._all_rows if query in row.name.casefold() or (
                query in (row.source or row.query).casefold()
            )
        ]
        can_resolve_unlisted = object_type in ("Artificial Satellite", "Radio Source") or (
            object_type == "Star" and not self._all_rows
        )
        if self.user_only.isChecked():
            rows = [row for row in rows if row.availability == "User defined"]
        elif not rows and query and can_resolve_unlisted:
            rows = [TargetEntry(object_type, search, search, "Search")]
        rows = self._sorted_rows(rows)
        changed = self.model.rows != rows
        self.model.replace(rows)
        self._sync_active_row()
        if changed:
            target = selected or self._active
            selected_index = self.model.positions.get(target.identity) if target else None
            if selected_index is not None:
                self.view.setCurrentIndex(self.model.index(selected_index, 1))
            anchor = self.model.positions.get(top_entry.identity) if top_entry else None
            if restore_scroll and anchor is not None:
                self.view.scrollTo(self.model.index(anchor, 1), QAbstractItemView.PositionAtTop)
            elif not restore_scroll:
                self.view.scrollToTop()
        self._schedule_browse()

    def _activate_row(self, index):
        if index.isValid() and index.column() != 0:
            self.target_requested.emit(self.model.rows[index.row()])

    def _activate_current(self):
        current = self.view.currentIndex()
        if not current.isValid() and len(self.model.rows) == 1:
            current = self.model.index(0, 1)
        self._activate_row(current.sibling(current.row(), 1))

    def current_entry(self):
        index = self.view.currentIndex()
        return self.model.rows[index.row()] if index.isValid() else None

    def entry_for(self, object_type, query):
        if obj := lookup(self._ephem, query):
            return custom_entry(obj)
        candidate = TargetEntry(object_type, query, query)
        index = self.model.positions.get(candidate.identity)
        if index is not None:
            return self.model.rows[index]
        normalized = query.casefold()
        for row in self._all_rows:
            if row.object_type == object_type and normalized in (row.query.casefold(), row.name.casefold()):
                return row
        return candidate

    def set_active(self, entry):
        if self._active == entry:
            return
        self._active = entry
        self._sync_active_row()
        self._schedule_browse()

    def _sync_active_row(self):
        previous = self.model.active
        active = self._active
        highlighted = self.entry_for(active.object_type, active.query) if active else None
        self.model.active = highlighted.identity if highlighted else None
        self.active_label.setText(f"Active target · {highlighted.name}" if highlighted else "No active target")
        if previous is not None and previous != self.model.active:
            self.model.update_pose(previous, self.model.poses.get(previous))
        if self.model.active is not None and previous != self.model.active:
            self.model.update_pose(self.model.active, self.model.poses.get(self.model.active))

    def _visible_entries(self):
        first = self.view.rowAt(0)
        if first < 0:
            return []
        height = self.view.viewport().height()
        last = self.view.rowAt(height - 1)
        if last < 0:
            last = first + ceil(height / self.view.verticalHeader().defaultSectionSize())
        return self.model.rows[first:last + 1]

    def set_motion_active(self, active: bool):
        self.add_object.setEnabled(not active)
        if self._motion_active == active:
            return
        self._motion_active = active
        if active:
            self._discard_browse()
        else:
            self._schedule_browse()

    def _schedule_browse(self, delay_ms=100):
        if self._ephem is not None and self.isVisible() and not self._motion_active:
            self._browse_timer.start(delay_ms)

    def _discard_browse(self, *, clear_cache=False, preserve_primary=True):
        self._browse_generation += 1
        self._browse_timer.stop()
        if self._browse_work is not None:
            self._browse_work[0].cancel()
        if clear_cache:
            self._pose_times.clear()
            self._pass_times.clear()
            for identity in list(self.model.poses):
                if not preserve_primary or identity != self.model.active:
                    self.model.update_pose(identity, None)

    def invalidate_geometry(self):
        self._discard_browse(clear_cache=True, preserve_primary=False)
        self._schedule_browse()

    def _poll_browse(self):
        if self._ephem is None or not self.isVisible() or self._motion_active:
            return
        service = getattr(self._ephem, "service", self._ephem)
        context_id = service.browse_context_id()
        if context_id != self._browse_context:
            self._discard_browse(clear_cache=True, preserve_primary=self._browse_context is None)
            self._browse_context = context_id
        if self._browse_work is not None:
            future, generation, include_pass = self._browse_work
            if not future.done():
                self._schedule_browse()
                return
            self._browse_work = None
            if generation == self._browse_generation and not future.cancelled():
                self._accept_browse_results(future, include_pass)
        self._start_browse(service)

    def _start_browse(self, service):
        visible = [
            entry for entry in self._visible_entries()
            if entry.identity != self.model.active and entry.availability != "Search"
        ]
        if not visible:
            return
        selected = self.current_entry()
        if selected in visible:
            visible.remove(selected)
            visible.insert(0, selected)

        queue_refresh = getattr(service, "queue_spacecraft_refresh", None)
        if callable(queue_refresh) and self.type_combo.currentData() == "Spacecraft":
            names = [entry.query for entry in visible if entry.availability != "Archived"]
            if names:
                queue_refresh(names)

        now = monotonic()
        missing = [entry for entry in visible if entry.identity not in self._pose_times]
        pass_candidates = [
            entry for entry in visible
            if self.model.poses.get(entry.identity, {}).get("az") is not None
            and now - self._pass_times.get(entry.identity, -PASS_REFRESH_S) >= PASS_REFRESH_S
        ]
        include_pass = not missing and bool(pass_candidates) and now >= self._next_pass_at
        if include_pass:
            entries = pass_candidates[:1]
            self._next_pass_at = now + PASS_INTERVAL_S
        else:
            dues = [
                entry for entry in visible
                if entry.identity in self._pose_times
                and now - self._pose_times[entry.identity] >= POSE_REFRESH_S
            ]
            entries = (missing + dues)[:PREVIEW_LIMIT]
        if entries:
            try:
                ready = self._submit_task(_browse_rows, service, entries, include_pass)
            except RuntimeError:
                return
            self._browse_work = (ready, self._browse_generation, include_pass)
            self._schedule_browse()
        else:
            self._schedule_browse(delay_ms=250)

    def _accept_browse_results(self, future, include_pass):
        try:
            results = future.result()
        except Exception:
            return
        now = monotonic()
        for identity, pose in results:
            if identity == self.model.active:
                continue
            current = self.model.poses.get(identity, {})
            merged = pose if pose.get("data_error") else {**current, **pose}
            self.model.update_pose(identity, merged)
            self._pose_times[identity] = now
            self._pose_times.move_to_end(identity)
            if include_pass:
                self._pass_times[identity] = now
        while len(self._pose_times) > BROWSE_CACHE_LIMIT:
            oldest, _stamp = self._pose_times.popitem(last=False)
            self._pass_times.pop(oldest, None)
            if oldest != self.model.active:
                self.model.update_pose(oldest, None)

    def _on_pose(self, key, payload):
        if key != "primary" or self._active is None:
            return
        active = self._active
        if payload.get("object_type") == active.object_type and payload.get("name") == active.query:
            self.model.update_pose(self.model.active, payload)

    def close_browser(self):
        self._catalog_poll.stop()
        self._star_catalog = None
        self._discard_browse()
        self._browse_work = None
        if self._catalog_job is not None:
            self._catalog_job.cancel()
            self._catalog_job = None
        if self._ephem is not None:
            self._ephem.pose_updated.disconnect(self._on_pose)
            self._ephem = None

    def showEvent(self, event):
        super().showEvent(event)
        self._schedule_browse()

    def hideEvent(self, event):
        self._discard_browse()
        super().hideEvent(event)

    def closeEvent(self, event):
        self.close_browser()
        super().closeEvent(event)
