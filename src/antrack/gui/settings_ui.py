"""Function-based navigation and a single draft for Antrack settings."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from configparser import Error as IniError
from dataclasses import dataclass, replace
import json
import math

from PyQt5.QtCore import QSettings, QSignalBlocker, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices, QKeySequence
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QShortcut,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from antrack.core.application_config import (
    APPLICATION_SECTION, APPLICATION_SETTING_KEYS, LEGACY_APPLICATION_SECTION, ApplicationSettings, ApplicationSettingsError,
    load_application_settings,
)
from antrack.core.antenna.config import load_antenna_connection_config
from antrack.core.time_config import TIME_SYNC_SECTION
from antrack.gui.favorites import FavoriteTargets
from antrack.gui.flyby_precision_ui import FlybyPrecisionPage
from antrack.gui.horizon_settings_ui import HorizonSettingsPage
from antrack.gui.instruments.sdr_settings import sdr_setting_default
from antrack.gui.settings_editors import _BOOL, _decode_favorites, _text_label, make_editor
from antrack.gui.settings_presentation import (
    CHOICE_LABELS, LABELS, PAGE_BY_ID, PAGES, SPEED_MATRIX, TOLERANCE_MATRIX,
    activation_label, group_for, page_for,
)
from antrack.gui.time_sync_ui import TimeSyncPage
from antrack.tracking.horizon import HORIZON_SECTION
from antrack.tracking.horizons_precision import PRECISION_SECTION
from antrack.tracking.motion_refresh import motion_setting_value, tracking_speed_ranges
from antrack.tracking.pass_trackability import PreviewLimits
from antrack.tracking.satellites import DEFAULT_TLE_DOWNLOAD_TIMEOUT_S, DEFAULT_TLE_REFRESH_HOURS, effective_tle_groups
from antrack.utils.qt_settings import open_qt_preferences
from antrack.utils.settings_activation import activation_group, replace_settings_fields
from antrack.utils.settings_loader import (
    SettingsConflictError, SettingsSnapshot, open_settings_snapshot, preview_settings_batch, rebase_settings_changes,
    save_settings_batch,
)
from antrack.utils.settings_schema import (
    SETTINGS_SCHEMA, ObserverSettingsError, SettingSpec, get_setting_spec, observer_site_config, pointing_server_settings,
    scan_settle_timeout_margin_s,
    validate_settings,
)


_FAVORITES = FavoriteTargets.settings_key
_AUDIO_ID = "noise_monitor/audio_device_id"
_AUDIO_LABEL = "noise_monitor/audio_device_label"
_AUTO_SCALE = "noise_monitor/auto_scale_y"
_Y_MIN = "noise_monitor/y_min"
_Y_MAX = "noise_monitor/y_max"
_JSON_PREFERENCES = {
    _FAVORITES: ("FAVORITES", "targets"),
    **{key: ("NOISE_MONITOR", key.split("/", 1)[1]) for key in (_AUDIO_ID, _AUDIO_LABEL, _AUTO_SCALE, _Y_MIN, _Y_MAX)},
}
_PREFERENCE_KEYS = {(section.upper(), key.upper()): name for name, (section, key) in _JSON_PREFERENCES.items()}
_FieldId = tuple[str, str]
_Draft = dict[_FieldId, str | None]


@dataclass(frozen=True, slots=True)
class _Field:
    section: str
    key: str
    value: str
    label: str
    kind: str = "text"
    help: str = ""
    unit: str = ""
    activation: str = ""
    choices: tuple[tuple[str, str], ...] = ()
    readonly: bool = False
    unset: bool = False

    @property
    def search_text(self) -> str:
        category, page = PAGE_BY_ID[page_for(*self.identity)]
        return " ".join((category, page.title, self.section, self.key, self.label, self.help, self.unit,
                         f"{self.section}.{self.key}", self.key.replace("_", " "))).casefold()

    @property
    def identity(self) -> tuple[str, str]:
        return self.section, self.key


def _file_field(
    section: str, key: str, value: str, spec: SettingSpec | None, *, unset: bool = False,
) -> _Field:
    if spec is None:
        return _Field(section, key, value, key, unset=unset)
    help_text = spec.description
    if spec.minimum is not None and spec.maximum is not None:
        help_text += f" Range {spec.minimum:g} to {spec.maximum:g}."
    elif spec.minimum is not None:
        help_text += f" Minimum {spec.minimum:g}."
    elif spec.maximum is not None:
        help_text += f" Maximum {spec.maximum:g}."
    return _Field(
        section, key, value, LABELS.get((section.upper(), key.upper()), spec.label), spec.kind, help_text,
        spec.unit, activation_label(section, key),
        tuple((option, CHOICE_LABELS.get(option, option.replace("_", " ").capitalize())) for option in spec.options),
        unset=unset,
    )


class SettingsDialog(QDialog):
    """Edit, validate and save the entire settings draft as one revision."""

    file_saved = pyqtSignal(object, object)
    preferences_saved = pyqtSignal(object)
    retry_requested = pyqtSignal(str)
    revert_requested = pyqtSignal(str)

    def __init__(
        self, snapshot: SettingsSnapshot, parent=None, *, qt_settings: QSettings | None = None,
        qt_defaults: Mapping[str, object] | None = None, audio_outputs: Iterable[tuple[str, str]] = (),
        axis_parameters: QWidget | None = None, flyby_precision: FlybyPrecisionPage | None = None,
        time_sync: TimeSyncPage | None = None, tracking_active: Callable[[], bool] | None = None,
        tracking_generation: Callable[[], object] | None = None,
        active_settings: Callable[[], Mapping] | None = None,
        check_approval: Callable[[SettingsSnapshot, set[_FieldId]], object] | None = None,
        pointing_status: Callable[[], str] | None = None,
        axis_parameters_factory: Callable[[], QWidget] | None = None,
        flyby_precision_factory: Callable[[], FlybyPrecisionPage] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(940, 660)
        self._snapshot = snapshot
        self._reviewed_values = self._effective_map(snapshot)
        self._active_settings = active_settings or (lambda: snapshot.settings)
        self._check_approval = check_approval
        self._tracking_generation = tracking_generation
        self.confirmed_tracking_generation = None
        self._is_json = snapshot.path.suffix.casefold() == ".json"
        self._qt = qt_settings if qt_settings is not None else (None if self._is_json else open_qt_preferences())
        self._qt_defaults = dict(qt_defaults or {})
        self._audio_outputs = {"__default__": "Default system output", **dict(audio_outputs)}
        self._qt_original = {}
        self._draft: _Draft = {}
        self._reload_fields: set[_FieldId] = set()
        self._external_conflict = False
        self._external_review_pending = False
        self._errors: dict[_FieldId, str] = {}
        self._fields: dict[_FieldId, _Field] = {}
        self._editors: dict[_FieldId, QWidget] = {}
        self._error_labels: dict[_FieldId, QLabel] = {}
        self._speed_ranges = None
        self._tree_items = {}
        self._sections = {}
        self._page_id = "startup"
        self._saving = False
        self._tracking_active = tracking_active or (lambda: False)
        self._pointing_status = pointing_status
        self._pointing_status_label = None
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(500)
        self._status_timer.timeout.connect(self._refresh_pointing_status)
        self.apply_on_next_cycle = False
        self._activation_rows = []
        self.horizon_page = HorizonSettingsPage()
        self.axis_parameters_page = axis_parameters
        self.flyby_precision_page = flyby_precision
        self._make_axis_parameters = axis_parameters_factory
        self._make_flyby_precision = flyby_precision_factory
        self.time_sync_page = time_sync
        if flyby_precision is not None:
            self._bind_flyby_configuration()

        outer = QVBoxLayout(self)
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        outer.addWidget(splitter, 1)
        navigation = QWidget()
        navigation.setMinimumWidth(190)
        left = QVBoxLayout(navigation)
        left.setContentsMargins(0, 0, 0, 0)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search settings…")
        self.search.setAccessibleName("Search settings")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._rebuild_navigation)
        self.search.returnPressed.connect(self._open_first_match)
        QShortcut(QKeySequence.Find, self, activated=self.search.setFocus)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setAccessibleName("Settings categories and search results")
        self.tree.currentItemChanged.connect(self._navigate)
        self.tree.itemClicked.connect(self._expand_category)
        left.addWidget(self.search)
        left.addWidget(self.tree, 1)
        splitter.addWidget(navigation)

        right = QWidget()
        layout = QVBoxLayout(right)
        layout.setContentsMargins(5, 0, 0, 0)
        self._breadcrumb = _text_label(role="muted")
        self._title = _text_label()
        font = self._title.font()
        font.setBold(True)
        font.setPointSizeF(max(13, font.pointSizeF() + 3))
        self._title.setFont(font)
        self._description = _text_label(role="muted")
        for label in (self._breadcrumb, self._title, self._description):
            layout.addWidget(label)
        self._pages = QStackedWidget()
        self._form_scroll = self._scroll()
        self._pages.addWidget(self._form_scroll)
        self._containers = {}
        for name, widget in (
            ("horizon", self.horizon_page), ("axis_readback", self.axis_parameters_page),
            ("time", self.time_sync_page),
        ):
            if widget is not None:
                self._add_specialized(name, widget)
        layout.addWidget(self._pages, 1)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([255, 660])
        self.status = _text_label()
        self.status.setAccessibleName("Settings status")
        outer.addWidget(self.status)
        self._pending_button = QPushButton("Application status…")
        self._pending_button.clicked.connect(self._show_activation_details)
        self._pending_button.hide()
        self._reset_page_button = QPushButton("Reset page")
        self._reset_page_button.clicked.connect(self._reset_page)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.Apply)
        self.apply_button = buttons.button(QDialogButtonBox.Apply)
        self.apply_button.clicked.connect(self._apply_current)
        buttons.accepted.connect(self._apply_and_close)
        buttons.rejected.connect(self.reject)
        footer = QHBoxLayout()
        footer.addWidget(self._reset_page_button)
        footer.addWidget(self._pending_button)
        footer.addStretch(1)
        footer.addWidget(buttons)
        outer.addLayout(footer)
        self.horizon_page.changed.connect(self._check_current)
        if self.time_sync_page is not None:
            self.time_sync_page.changed.connect(self._check_current)
        self._load_specialized()
        self._load_fields()
        self.open_page("startup")
        self._check_current()

    @staticmethod
    def _scroll() -> QScrollArea:
        area = QScrollArea()
        area.setWidgetResizable(True)
        return area

    def _add_specialized(self, name: str, widget: QWidget) -> None:
        area = self._scroll()
        area.setWidget(widget)
        self._pages.addWidget(area)
        self._containers[name] = area

    def _bind_flyby_configuration(self) -> None:
        self.flyby_precision_page.configure_requested.connect(
            lambda: self.open_page("flyby_precision", (PRECISION_SECTION, "TARGET"))
        )

    @staticmethod
    def _identity(section: str, key: str) -> _FieldId:
        return section.upper(), key.upper()

    @staticmethod
    def _text_value(value) -> str:
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        if isinstance(value, bool):
            return "true" if value else "false"
        return "" if value is None else str(value)

    def _load_specialized(self, *, preserve_draft: bool = False) -> None:
        if not preserve_draft or not self.horizon_page.changes:
            self.horizon_page.load_settings(self._snapshot.settings)
        if self.time_sync_page is not None and (not preserve_draft or not self.time_sync_page.changes):
            self.time_sync_page.load_settings(self._snapshot.settings)

    def _load_fields(self) -> None:
        runtime = {section.upper(): values for section, values in self._snapshot.settings.items()}
        explicit = {
            self._identity(section, key): self._text_value(value)
            for section, values in self._snapshot.raw_settings.items() for key, value in values.items()
            if section.casefold() != "powermeter"
        }
        try:
            app = load_application_settings(self._snapshot.settings)
        except ApplicationSettingsError:
            app = ApplicationSettings()
        fields = {}
        for section, specs in SETTINGS_SCHEMA.items():
            for key, spec in specs.items():
                identity = section, key
                value = runtime.get(section, {}).get(key.lower())
                if section == APPLICATION_SECTION:
                    value = getattr(app, key.lower())
                elif identity == ("SCAN", "SETTLE_TIMEOUT_MARGIN_S"):
                    value = scan_settle_timeout_margin_s(self._snapshot.settings)
                elif section == "POINTING_SERVER":
                    value = getattr(pointing_server_settings(self._snapshot.settings), key.lower())
                elif section == "ANTENNA":
                    value = motion_setting_value(runtime.get(section, {}), key.lower())
                if value is None:
                    value = self._inherited_value(self._snapshot, identity)
                fields[identity] = _file_field(section, key, explicit.get(identity, self._text_value(value)), spec,
                                               unset=identity not in explicit)
        for identity, value in explicit.items():
            if identity not in fields and identity not in _PREFERENCE_KEYS and not (
                identity[0] == LEGACY_APPLICATION_SECTION and identity[1] in APPLICATION_SETTING_KEYS
            ):
                field = _file_field(*identity, value, get_setting_spec(*identity))
                if self._is_json and not isinstance(runtime.get(identity[0], {}).get(identity[1].lower()), (str, type(None))):
                    field = replace(field, kind="native_json", help="Enter a JSON value for this extension.")
                fields[identity] = field
        for identity in self._draft:
            if identity not in fields and identity[0] == "TLE_GROUPS":
                fields[identity] = _file_field(*identity, "", get_setting_spec(*identity), unset=True)
        fields.update(self._preference_fields(explicit))
        self._fields = fields
        self._rebuild_navigation()

    @staticmethod
    def _inherited_value(snapshot: SettingsSnapshot, identity: _FieldId):
        section, key = identity
        if section in {"SDR", "PERFORMANCE"}:
            return sdr_setting_default(snapshot.settings, section, key)
        if section == "AXIS_DRIVER" and key in {"COMPORT", "BAUDRATE"}:
            return getattr(load_antenna_connection_config({}).axis_driver, key.lower())
        if section == "TLE":
            return {"REFRESH_HOURS": DEFAULT_TLE_REFRESH_HOURS,
                    "DOWNLOAD_TIMEOUT_S": DEFAULT_TLE_DOWNLOAD_TIMEOUT_S}.get(key)
        if section == "ANTENNA" and key in {"AZ_FORBIDDEN_RANGES", "EL_FORBIDDEN_RANGES"}:
            limits = PreviewLimits.from_settings(snapshot.settings)
            ranges = limits.az_forbidden if key.startswith("AZ") else limits.el_forbidden
            return ", ".join(f"{low:g}-{high:g}" for low, high in ranges)
        return None

    def _preference_fields(self, explicit) -> dict[_FieldId, _Field]:
        defaults = {
            _FAVORITES: {}, _AUDIO_ID: "__default__", _AUDIO_LABEL: "", _AUTO_SCALE: True,
            _Y_MIN: -120.0, _Y_MAX: -20.0, **self._qt_defaults,
        }
        values = {}
        present = {}
        for name, identity in _JSON_PREFERENCES.items():
            if self._is_json:
                identity = self._identity(*identity)
                present[name] = identity in explicit
                values[name] = explicit.get(identity, self._text_value(defaults[name]))
            else:
                present[name] = self._qt.contains(name)
                raw = self._qt.value(name) if present[name] else defaults[name]
                self._qt_original[name] = present[name], raw
                values[name] = self._text_value(raw)
        outputs = tuple(self._audio_outputs.items())
        if values[_AUDIO_ID] not in self._audio_outputs and values[_AUDIO_LABEL]:
            outputs += ((values[_AUDIO_ID], f"{values[_AUDIO_LABEL]} (stored)"),)
        definitions = {
            _FAVORITES: ("Favorite targets", "json", (), ""),
            _AUDIO_ID: ("Audio output", "enum", outputs, ""),
            _AUDIO_LABEL: ("Stored output label", "text", (), ""),
            _AUTO_SCALE: ("Automatic vertical scale", "bool", (), ""),
            _Y_MIN: ("Manual scale minimum", "float", (), "dB"),
            _Y_MAX: ("Manual scale maximum", "float", (), "dB"),
        }
        return {
            self._identity(section, key): _Field(
                section, key, values[name], label, kind, unit=unit, choices=choices,
                readonly=name == _AUDIO_LABEL, unset=not present[name], activation="On Apply",
            )
            for name, (section, key) in _JSON_PREFERENCES.items()
            for label, kind, choices, unit in (definitions[name],)
        }

    def _matching_fields(self) -> list[tuple[_FieldId, _Field]]:
        terms = self.search.text().strip().casefold().split()
        return [(identity, field) for identity, field in self._fields.items()
                if terms and all(word in field.search_text for word in terms)]

    def _rebuild_navigation(self) -> None:
        query = self.search.text().strip().casefold()
        matches = self._matching_fields()
        with QSignalBlocker(self.tree):
            self.tree.clear()
            self._tree_items.clear()
            for category, pages in PAGES:
                root = QTreeWidgetItem([category])
                for page in pages:
                    fields = [(identity, field) for identity, field in matches if self._route(identity) == page.name]
                    if page.name == "extensions" and not any(
                        self._route(identity) == "extensions" for identity in self._fields
                    ):
                        continue
                    if query and not fields and query not in f"{category} {page.title}".casefold():
                        continue
                    item = QTreeWidgetItem(root, [page.title])
                    item.setData(0, Qt.UserRole, page.name)
                    self._tree_items[page.name] = item
                    for identity, field in fields:
                        match = QTreeWidgetItem(item, [field.label])
                        match.setData(0, Qt.UserRole, page.name)
                        match.setData(0, Qt.UserRole + 1, identity)
                        match.setToolTip(0, f"{identity[0]}.{identity[1]}")
                if root.childCount():
                    self.tree.addTopLevelItem(root)
                    root.setExpanded(bool(query) or any(
                        root.child(index).data(0, Qt.UserRole) == self._page_id for index in range(root.childCount())
                    ))
            if query:
                self.tree.expandAll()
            if self._page_id in self._tree_items:
                self.tree.setCurrentItem(self._tree_items[self._page_id])

    @staticmethod
    def _route(identity: _FieldId) -> str:
        if get_setting_spec(*identity) is None and identity not in _PREFERENCE_KEYS:
            return "extensions"
        return page_for(*identity)

    def _open_first_match(self) -> None:
        matches = self._matching_fields()
        if matches:
            identity = matches[0][0]
            self.open_page(self._route(identity), identity)
        elif self._tree_items:
            self.open_page(next(iter(self._tree_items)))

    def _navigate(self, item, _previous) -> None:
        if item is not None:
            page_id = item.data(0, Qt.UserRole)
            if page_id:
                self._show_page(page_id)
                self._focus_field(item.data(0, Qt.UserRole + 1))

    def _expand_category(self, item, _column) -> None:
        if item.parent() is None:
            item.setExpanded(True)

    def open_page(self, page_id: str, field_id: _FieldId | str | None = None) -> None:
        """Open a stable route and optionally focus its editor."""
        if page_id not in PAGE_BY_ID:
            raise ValueError(f"Unknown settings page {page_id!r}.")
        if page_id not in self._tree_items:
            self.search.clear()
        item = self._tree_items.get(page_id)
        if item is not None:
            with QSignalBlocker(self.tree):
                item.parent().setExpanded(True)
                self.tree.setCurrentItem(item)
                self.tree.scrollToItem(item)
        self._show_page(page_id)
        if isinstance(field_id, str):
            separator = "/" if "/" in field_id else "."
            section, found, key = field_id.partition(separator)
            field_id = (section, key) if found else next(
                (identity for identity in self._fields if identity[1] == field_id.upper()
                 and self._route(identity) == page_id), None,
            )
        self._focus_field(field_id)

    def _focus_field(self, field_id) -> None:
        if field_id is None:
            return
        identity = self._identity(*field_id)
        editor = self._editors.get(identity)
        if editor is None:
            if self._page_id == "horizon":
                editor = (self.horizon_page.enabled if identity[1] == "ENABLED" else self.horizon_page.points)
            elif self._page_id.startswith("time_") and self.time_sync_page is not None:
                editor = self.time_sync_page.setting_editor(identity[1])
            if editor is not None:
                editor.setFocus(Qt.OtherFocusReason)
            return
        toggle = self._sections.get((self._page_id, group_for(*identity)))
        if toggle is not None:
            toggle.setChecked(True)
        editor.setFocus(Qt.OtherFocusReason)
        self._form_scroll.ensureWidgetVisible(editor, 12, 14)

    def _show_page(self, page_id: str) -> None:
        self._page_id = page_id
        self._status_timer.stop()
        self._pointing_status_label = None
        category, page = PAGE_BY_ID[page_id]
        self._breadcrumb.setText(category)
        self._title.setText(page.title)
        self._description.setText(page.description)
        self._editors.clear()
        self._error_labels.clear()
        self._speed_ranges = None
        self._sections.clear()
        if page_id == "axis_readback" and self.axis_parameters_page is None and self._make_axis_parameters is not None:
            self.axis_parameters_page = self._make_axis_parameters()
            self._add_specialized(page_id, self.axis_parameters_page)
        if page_id == "flyby_precision" and self.flyby_precision_page is None and self._make_flyby_precision is not None:
            self.flyby_precision_page = self._make_flyby_precision()
            self._bind_flyby_configuration()
        route = "time" if page_id.startswith("time_") else page_id
        self._reset_page_button.setEnabled(self._is_json and page_id not in {"stars", "axis_readback"})
        if route in self._containers:
            self._pages.setCurrentWidget(self._containers[route])
            if route == "time":
                self.time_sync_page.select_settings_section(servers=page_id == "time_servers")
            return
        self._build_form(page_id)
        self._pages.setCurrentWidget(self._form_scroll)

    def _build_form(self, page_id: str) -> None:
        old = self._form_scroll.takeWidget()
        if old is not None:
            if self.flyby_precision_page is not None and self.flyby_precision_page.parent() is old:
                self.flyby_precision_page.hide()
                self.flyby_precision_page.setParent(self)
            old.deleteLater()
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(9, 8, 9, 10)
        if page_id == "startup":
            path = _text_label(str(self._snapshot.path), role="muted")
            path.setTextInteractionFlags(Qt.TextSelectableByMouse)
            layout.addWidget(path)
            row = QHBoxLayout()
            folder = QPushButton("Open settings folder")
            folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._snapshot.path.parent))))
            reload_button = QPushButton("Reload from disk")
            reload_button.clicked.connect(self._reload_from_disk)
            row.addWidget(folder)
            row.addWidget(reload_button)
            if self._snapshot.migration_notices:
                migration = QPushButton("Migration details…")
                migration.clicked.connect(self._show_migration_notices)
                row.addWidget(migration)
            row.addStretch(1)
            layout.addLayout(row)
        fields = {identity: field for identity, field in self._fields.items() if self._route(identity) == page_id}
        if page_id == "speeds":
            self._add_axis_matrix(layout, fields, "Controller speeds", SPEED_MATRIX, "controller units")
            self._add_axis_matrix(layout, fields, "Thresholds and tolerances", TOLERANCE_MATRIX, "°")
            self._speed_ranges = _text_label()
            self._speed_ranges.setAccessibleName("Effective tracking speed ranges")
            layout.addWidget(self._speed_ranges)
        elif page_id == "observer":
            try:
                configured = observer_site_config(self._snapshot.settings) is not None
            except ObserverSettingsError:
                configured = False
            if not configured:
                layout.addWidget(_text_label("Site not configured. Enter latitude, longitude and altitude to enable astronomical pointing."))
        elif page_id == "references":
            self._add_reference_matrix(layout, fields)
        groups: dict[str, list[_Field]] = {}
        for identity, field in fields.items():
            groups.setdefault(group_for(*identity), []).append(field)
        for group, entries in groups.items():
            self._add_group(layout, page_id, group, entries)
        if page_id == "tle":
            layout.addWidget(_text_label("Checked groups are used in the Target catalog. Keep at least one group or restore the default selection."))
            row = QHBoxLayout()
            add = QPushButton("Add catalog group…")
            add.clicked.connect(self._add_tle_group)
            row.addWidget(add)
            restore = QPushButton("Restore default groups")
            restore.clicked.connect(lambda: self._replace_tle_group_draft({}))
            row.addWidget(restore)
            row.addStretch(1)
            layout.addLayout(row)
        if page_id == "flyby_precision" and self.flyby_precision_page is not None:
            layout.addWidget(self.flyby_precision_page, 1)
            self.flyby_precision_page.show()
        if page_id == "stars":
            layout.addWidget(_text_label("Catalog: Hipparcos\nSource: bundled data"))
        if page_id == "pointing_server" and self._pointing_status is not None:
            layout.addWidget(self._group_heading("Listener status"))
            self._pointing_status_label = _text_label()
            self._pointing_status_label.setAccessibleName("Pointing server listener status")
            layout.addWidget(self._pointing_status_label)
            self._refresh_pointing_status()
            self._status_timer.start()
        layout.addStretch(1)
        self._form_scroll.setWidget(content)
        self._refresh_speed_ranges()

    def _refresh_pointing_status(self) -> None:
        if self._pointing_status_label is not None:
            self._pointing_status_label.setText(self._pointing_status())

    def _show_migration_notices(self) -> None:
        message = QMessageBox(QMessageBox.Information, "Settings migration",
                              "Review preserved legacy values and conversion notes.", parent=self)
        message.setDetailedText("\n\n".join(self._snapshot.migration_notices))
        message.exec()

    def _add_group(self, layout, page_id: str, group: str, fields: list[_Field]) -> None:
        body = QWidget()
        form = QFormLayout(body)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        for field in fields:
            label = _text_label(field.label)
            box = self._field_box(field)
            identity = self._identity(*field.identity)
            if identity[0] == "TLE_GROUPS":
                key = identity[1]
                selected = key in self._tle_group_values()
                label = QCheckBox(field.label)
                label.setChecked(selected)
                label.setAccessibleName(f"Use the {key.lower()} catalog group")
                label.toggled.connect(lambda enabled, name=key: self._toggle_tle_group(name, enabled))
                box.setEnabled(selected)
                form.addRow(label, box)
                continue
            label.setBuddy(self._editors[self._identity(*field.identity)])
            form.addRow(label, box)
        if page_id == "axis_driver" and group != "Serial link and devices":
            toggle = QToolButton()
            toggle.setText(group)
            toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            toggle.setArrowType(Qt.RightArrow)
            toggle.setCheckable(True)
            toggle.toggled.connect(body.setVisible)
            toggle.toggled.connect(lambda shown: toggle.setArrowType(Qt.DownArrow if shown else Qt.RightArrow))
            layout.addWidget(toggle)
            body.hide()
            self._sections[(page_id, group)] = toggle
        else:
            layout.addWidget(self._group_heading(group))
        layout.addWidget(body)

    @staticmethod
    def _group_heading(title: str) -> QLabel:
        label = _text_label(title)
        label.setAutoFillBackground(True)
        label.setMargin(5)
        font = label.font()
        font.setBold(True)
        label.setFont(font)
        return label

    def _add_axis_matrix(self, layout, fields, title, rows, unit) -> None:
        layout.addWidget(self._group_heading(f"{title} ({unit})"))
        grid = QGridLayout()
        for column, heading in enumerate(("Setting", "Azimuth", "Elevation")):
            grid.addWidget(self._group_heading(heading), 0, column)
        grid.setColumnMinimumWidth(0, 150)
        for row, (text, azimuth, elevation) in enumerate(rows, 1):
            grid.addWidget(_text_label(text), row, 0)
            for column, key in enumerate((azimuth, elevation), 1):
                field = fields.pop(("ANTENNA", key))
                grid.addWidget(self._field_box(field, compact=True), row, column)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        layout.addLayout(grid)

    def _add_reference_matrix(self, layout, fields) -> None:
        layout.addWidget(self._group_heading("Fixed pointing references"))
        grid = QGridLayout()
        for column, heading in enumerate(("#", "Name", "Description", "Azimuth (°)", "Elevation (°)")):
            grid.addWidget(self._group_heading(heading), 0, column)
        for slot in range(1, 10):
            grid.addWidget(_text_label(str(slot)), slot, 0)
            for column, key in enumerate(("NAME", "DESCRIPTION", "AZIMUTH", "ELEVATION"), 1):
                field = fields.pop(("REFERENCES", f"REFERENCE_{slot}_{key}"))
                box = self._field_box(field, compact=True)
                self._editors[self._identity(*field.identity)].setMinimumWidth(35)
                grid.addWidget(box, slot, column)
        for column in (1, 2, 3, 4):
            grid.setColumnStretch(column, 1)
        layout.addLayout(grid)

    def _field_box(self, field: _Field, *, compact: bool = False) -> QWidget:
        identity = self._identity(*field.identity)
        body = QWidget()
        column = QVBoxLayout(body)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(3)
        row = QHBoxLayout()
        editor = self._make_editor(field)
        editor.setObjectName(f"setting:{identity[0]}/{identity[1]}")
        editor.setAccessibleName(field.label)
        self._editors[identity] = editor
        inherited = identity[1].lower() in self._snapshot.settings.get(identity[0], {})
        source = "Saved override"
        if field.unset:
            source = "Inherited from profile defaults" if inherited else "Built-in default" if field.value else "Unset"
        metadata = " · ".join(item for item in (
            f"{identity[0]}.{identity[1]}", field.unit, field.activation, source, field.help,
        ) if item)
        editor.setToolTip(metadata)
        row.addWidget(editor, 1)
        if field.unit and not compact:
            row.addWidget(_text_label(field.unit, role="muted"))
        if not field.readonly and self._is_json and identity[0] != "TLE_GROUPS":
            reset = QToolButton()
            reset.setText("↶")
            reset.setToolTip("Reset to default")
            reset.setAccessibleName(f"Reset {field.label} to default")
            reset.clicked.connect(lambda: self._reset_fields((identity,)))
            row.addWidget(reset)
        column.addLayout(row)
        if not compact and field.unset:
            column.addWidget(_text_label(source, role="muted"))
        error = _text_label(self._errors.get(identity, ""), role="danger")
        error.setVisible(bool(error.text()))
        self._error_labels[identity] = error
        column.addWidget(error)
        return body

    def _make_editor(self, field: _Field) -> QWidget:
        identity = self._identity(*field.identity)
        value = self._draft.get(identity, field.value)
        if value is None:
            try:
                cleared = preview_settings_batch(self._snapshot, {identity[0]: {identity[1]: None}})
                section, key = identity[0], identity[1].lower()
                value = cleared.settings.get(section, {}).get(key)
                if section == "ANTENNA":
                    value = motion_setting_value(cleared.settings.get(section, {}), key)
                elif section == "APPLICATION":
                    value = getattr(load_application_settings(cleared.settings), key)
                elif section == "POINTING_SERVER":
                    value = getattr(pointing_server_settings(cleared.settings), key)
                elif identity == ("SCAN", "SETTLE_TIMEOUT_MARGIN_S"):
                    value = scan_settle_timeout_margin_s(cleared.settings)
                elif _PREFERENCE_KEYS.get(identity) == _FAVORITES:
                    value = self._qt_defaults.get(_FAVORITES, {})
                if value is None:
                    value = self._inherited_value(cleared, identity)
                value = self._text_value(value)
            except (IniError, ValueError):
                value = ""
        return make_editor(field, value, lambda text: self._set_value(field, text))

    def _set_value(self, field: _Field, value: str) -> None:
        identity = self._identity(*field.identity)
        original = field.value
        same = value == original
        if field.kind == "bool":
            same = _BOOL.get(value.casefold(), value) == _BOOL.get(original.casefold(), original)
        elif field.kind in {"json", "native_json"}:
            try:
                same = json.loads(value) == json.loads(original)
            except ValueError:
                pass
        if identity[0] == "TLE_GROUPS":
            groups = self._tle_group_values()
            if groups[identity[1]] != value:
                self._replace_tle_group_draft({**groups, identity[1]: value}, rebuild=False)
            return
        if same:
            self._draft.pop(identity, None)
        else:
            self._draft[identity] = value
        self._check_current()

    def _add_tle_group(self) -> None:
        name, confirmed = QInputDialog.getText(self, "Add catalog group", "Group ID")
        key = name.strip().upper()
        if not confirmed:
            return
        if not key or not all(character.isalnum() or character in "_-" for character in key):
            self.status.setText("Use letters, digits, hyphens or underscores for a catalog group ID.")
        elif key in self._tle_group_values():
            self._focus_field(("TLE_GROUPS", key))
        else:
            self._replace_tle_group_draft({**self._tle_group_values(), key: ""}, focus=key)

    def _tle_group_values(self) -> dict[str, str]:
        stored = self._snapshot.raw_settings.get("TLE_GROUPS", {})
        groups = {key.upper(): value for key, value in stored.items()}
        edited = [(key, value) for (section, key), value in self._draft.items() if section == "TLE_GROUPS"]
        for key, value in edited:
            if value is None:
                groups.pop(key, None)
            else:
                groups[key] = value
        return {name.upper(): groups.get(name.upper(), "") for name in effective_tle_groups(groups)}

    def _replace_tle_group_draft(self, groups, *, focus=None, rebuild=True) -> None:
        stored = {key.upper(): value for key, value in self._snapshot.raw_settings.get("TLE_GROUPS", {}).items()}
        for identity in tuple(self._draft):
            if identity[0] == "TLE_GROUPS":
                self._draft.pop(identity)
        for key in stored:
            if key not in groups:
                self._draft["TLE_GROUPS", key] = None
        for key, value in groups.items():
            if key not in stored or stored[key] != value:
                self._draft["TLE_GROUPS", key] = value
        if rebuild:
            self._load_fields()
            self.open_page("tle", ("TLE_GROUPS", focus) if focus is not None else None)
        self._check_current()

    def _toggle_tle_group(self, key: str, enabled: bool) -> None:
        groups = self._tle_group_values()
        if enabled:
            groups.setdefault(key, "")
        else:
            groups.pop(key, None)
        if not groups:
            self._show_page("tle")
            self.status.setText("Keep at least one catalog group or restore the default groups.")
            return
        self._replace_tle_group_draft(groups, focus=key if enabled else None)
        if not enabled:
            self.status.setText(f"{key.lower()} will be removed from the Target catalog on Apply.")

    def _reset_page(self) -> None:
        self._reset_fields(identity for identity in self._fields if self._route(identity) == self._page_id)

    def _refresh_speed_ranges(self) -> None:
        if self._speed_ranges is None:
            return
        changes = {key: value for (section, key), value in self._draft.items() if section == "ANTENNA"}
        try:
            snapshot = preview_settings_batch(self._snapshot, {"ANTENNA": changes}) if changes else self._snapshot
            ranges = [tracking_speed_ranges(snapshot.settings.get("ANTENNA", {}), axis) for axis in ("az", "el")]
        except (IniError, TypeError, ValueError):
            self._speed_ranges.clear()
            return
        self._speed_ranges.setText("\n".join(band for band, _ in ranges) +
                                   "".join(f"\nWarning · {warning}" for _, warning in ranges if warning))

    def _reset_fields(self, identities: Iterable[_FieldId]) -> None:
        if not self._is_json:
            return
        identities = set(identities)
        if ("NOISE_MONITOR", "AUDIO_DEVICE_ID") in identities:
            identities.add(("NOISE_MONITOR", "AUDIO_DEVICE_LABEL"))
        for identity in identities:
            if self._fields[identity].unset:
                self._draft.pop(identity, None)
            else:
                self._draft[identity] = None
        if self._page_id in {"horizon", "time_schedule", "time_servers"}:
            reset_only = {}
            for (section, key), value in self._draft.items():
                if value is None and section in {HORIZON_SECTION, TIME_SYNC_SECTION}:
                    reset_only.setdefault(section, {})[key] = value
            if self.time_sync_page is not None and self._page_id.startswith("time_"):
                preserved = {key: value for key, value in self.time_sync_page.changes.items()
                             if self._identity(TIME_SYNC_SECTION, key) not in identities}
                reset_only.setdefault(TIME_SYNC_SECTION, {}).update(preserved)
            preview = preview_settings_batch(self._snapshot, reset_only)
            if self._page_id == "horizon":
                self.horizon_page.load_settings(preview.settings)
            elif self.time_sync_page is not None:
                self.time_sync_page.reset_setting_fields(preview.settings, {key for _, key in identities})
        self._show_page(self._page_id)
        self._check_current()

    def _file_changes(self) -> dict[str, dict[str, object]]:
        changes: dict[str, dict[str, object]] = {}
        for (section, key), value in self._draft.items():
            if (section, key) not in _PREFERENCE_KEYS:
                changes.setdefault(section, {})[key] = value
        for section, values in self.horizon_page.prepared_changes().items():
            changes.setdefault(section, {}).update(values)
        if self.time_sync_page is not None and self.time_sync_page.changes:
            changes.setdefault(TIME_SYNC_SECTION, {}).update(self.time_sync_page.changes)
        return changes

    def _preference_changes(self) -> tuple[dict[str, object], dict[_FieldId, str]]:
        changes: dict[str, object] = {}
        errors = {}
        for identity, value in self._draft.items():
            key = _PREFERENCE_KEYS.get(identity)
            if key is None:
                continue
            if value is None:
                changes[key] = value
            elif key == _FAVORITES:
                try:
                    changes[key] = _decode_favorites(value)
                except ValueError as exc:
                    errors[identity] = str(exc)
            elif key in (_Y_MIN, _Y_MAX):
                try:
                    numeric = float(value)
                except ValueError:
                    numeric = math.nan
                if not math.isfinite(numeric) or abs(numeric) > 1_000_000:
                    errors[identity] = "Enter a number between −1,000,000 and 1,000,000."
                changes[key] = numeric
            elif key == _AUTO_SCALE:
                changes[key] = _BOOL[value.casefold()]
            elif key == _AUDIO_ID:
                changes[key] = value
                if value in self._audio_outputs:
                    changes[_AUDIO_LABEL] = self._audio_outputs[value]
        if (_Y_MIN in changes or _Y_MAX in changes) and not errors:
            low, high = (self._identity(*_JSON_PREFERENCES[key]) for key in (_Y_MIN, _Y_MAX))
            saved_min = changes.get(_Y_MIN, self._fields[low].value)
            saved_max = changes.get(_Y_MAX, self._fields[high].value)
            try:
                minimum = -120.0 if saved_min is None else float(saved_min)
                maximum = -20.0 if saved_max is None else float(saved_max)
            except ValueError:
                minimum = maximum = math.nan
            if not minimum < maximum:
                for field in (low, high):
                    errors[field] = "The minimum must be less than the maximum."
        return changes, errors

    def _batch(self) -> tuple[dict[str, dict[str, object]], dict[str, object], dict[_FieldId, str]]:
        preferences, errors = self._preference_changes()
        if self.horizon_page.changes:
            errors.update(self.horizon_page.validation_errors())
        if self.time_sync_page is not None and self.time_sync_page.changes:
            errors.update(self.time_sync_page.validation_errors())
        if errors:
            return {}, preferences, errors
        changes = self._file_changes()
        for identity, field in self._fields.items():
            if field.kind == "native_json" and (value := self._draft.get(identity)) is not None:
                try:
                    parsed = json.loads(value)
                    if parsed is None:
                        raise ValueError("Use Reset to remove the extension value.")
                    json.dumps(parsed, allow_nan=False)
                    changes[identity[0]][identity[1]] = parsed
                except ValueError as exc:
                    errors[identity] = str(exc)
        if self._is_json:
            for name, value in preferences.items():
                section, key = _JSON_PREFERENCES[name]
                changes.setdefault(section, {})[key] = value
        if changes:
            candidate = {section.upper(): dict(values) for section, values in self._snapshot.settings.items()}
            defaults = (self._snapshot.document or {}).get("default", {})
            for section, values in changes.items():
                options = candidate.setdefault(section.upper(), {})
                inherited = {} if section.upper() in {"FAVORITES", "NOISE_MONITOR"} else defaults
                for key, value in values.items():
                    key = key.lower()
                    if value is None and key not in inherited:
                        options.pop(key, None)
                    else:
                        options[key] = inherited[key] if value is None else value
            keys = (self._identity(section, key) for section, values in changes.items() for key in values)
            errors.update(validate_settings(candidate, keys))
        return changes, preferences, errors

    def _check_current(self) -> bool:
        if self._saving:
            return True
        self._refresh_speed_ranges()
        try:
            changes, preferences, errors = self._batch()
        except (IniError, OSError, ValueError) as exc:
            self.status.setText(str(exc))
            self.apply_button.setEnabled(False)
            return False
        self._errors = {self._identity(*key): message for key, message in errors.items()}
        for key, label in self._error_labels.items():
            message = self._errors.get(key, "")
            label.setText(message)
            label.setVisible(bool(message))
        pending = bool(changes or preferences or self._reload_fields or self._draft or errors)
        self.apply_button.setEnabled(pending)
        if self._errors:
            (section, key), message = next(iter(self._errors.items()))
            self.status.setText(f"{section} / {key} · {message}")
        elif self._external_conflict:
            self.status.setText("Settings changed outside this draft. Reload to review the differences.")
        elif self._external_review_pending and not self._reload_fields:
            self.status.setText("External changes to review. Use Reload from disk.")
        elif pending:
            self.status.setText("Unsaved changes" if not self._reload_fields else "Review disk changes, then Apply to activate them.")
        else:
            self.status.clear()
        return not errors

    @staticmethod
    def _effective_map(snapshot: SettingsSnapshot) -> dict[_FieldId, object]:
        settings = dict(snapshot.settings)
        if snapshot.document is not None and "default" in snapshot.document:
            settings["DEFAULT"] = snapshot.document["default"]
        return {(section.upper(), key.upper()): value for section, values in settings.items() for key, value in values.items()}

    def _changed_keys(self, latest: SettingsSnapshot) -> set[_FieldId]:
        def explicit(snapshot):
            return {(section.upper(), key.upper()): value for section, values in snapshot.raw_settings.items()
                    for key, value in values.items()}

        return (self._different_keys(self._effective_map(self._snapshot), self._effective_map(latest))
                | self._different_keys(explicit(self._snapshot), explicit(latest)))

    @staticmethod
    def _different_keys(before: dict, after: dict) -> set[_FieldId]:
        missing = object()
        return {key for key in before.keys() | after.keys()
                if before.get(key, missing) != after.get(key, missing)
                or type(before.get(key, missing)) is not type(after.get(key, missing))}

    def check_external_changes(self) -> None:
        try:
            latest = open_settings_snapshot(self._snapshot.path)
        except (IniError, OSError, ValueError) as exc:
            self.status.setText(f"Could not read changes on disk · {exc}")
            return
        self._external_review_pending = bool(self._changed_keys(latest)
                                             or self._different_keys(self._reviewed_values, self._effective_map(latest)))
        self._check_current()

    def _adopt_snapshot(self, latest: SettingsSnapshot) -> None:
        focused = QApplication.focusWidget()
        identity = next((key for key, editor in self._editors.items() if editor is focused), None)
        cursor = focused.cursorPosition() if identity is not None and isinstance(focused, QLineEdit) else None
        self._snapshot = latest
        self._external_conflict = False
        self._load_specialized(preserve_draft=True)
        self._load_fields()
        self._show_page(self._page_id)
        self._check_current()
        self._focus_field(identity)
        if cursor is not None and isinstance(editor := self._editors.get(identity), QLineEdit):
            editor.setCursorPosition(min(cursor, len(editor.text())))

    def profile_updated(self, snapshot: SettingsSnapshot) -> None:
        """Refresh intact fields when a direct control saves a new revision."""
        if self._saving or snapshot.path != self._snapshot.path:
            return
        self._reviewed_values = self._effective_map(snapshot)
        try:
            changes, _, errors = self._batch()
            if errors and set(self._draft) & self._changed_keys(snapshot):
                raise SettingsConflictError()
            rebased = rebase_settings_changes(self._snapshot, snapshot, changes)
        except (SettingsConflictError, IniError, ValueError):
            self._external_conflict = True
            self.status.setText("A saved setting also has an edit in this draft. Reload to resolve the conflict.")
            return
        requested = {self._identity(section, key) for section, values in changes.items() for key in values}
        outstanding = {self._identity(section, key) for section, values in rebased.items() for key in values}
        for identity in requested - outstanding:
            self._draft.pop(identity, None)
        self._adopt_snapshot(snapshot)
        self.check_external_changes()

    def _reload_from_disk(self) -> None:
        try:
            latest = open_settings_snapshot(self._snapshot.path)
            after = self._effective_map(latest)
            unreviewed = self._different_keys(self._reviewed_values, after)
            changed = self._changed_keys(latest) | unreviewed
            if not changed:
                self._external_review_pending = False
                self._adopt_snapshot(latest)
                self.status.setText("The settings file has no changes.")
                return
            changes, _, errors = self._batch()
            if errors:
                self._check_current()
                return
            use_disk = False
            try:
                rebase_settings_changes(self._snapshot, latest, changes)
            except SettingsConflictError as exc:
                box = QMessageBox(QMessageBox.Warning, "Resolve settings conflict", str(exc), parent=self)
                keep = box.addButton("Keep my edits", QMessageBox.AcceptRole)
                discard = box.addButton("Use saved values", QMessageBox.DestructiveRole)
                box.addButton(QMessageBox.Cancel)
                box.exec()
                use_disk = box.clickedButton() is discard
                if not use_disk and box.clickedButton() is not keep:
                    return
            before = {**self._effective_map(self._snapshot), **self._reviewed_values}
            preview = "\n".join(f"{section}.{key}  {before.get((section, key), 'default')} → {after.get((section, key), 'default')}"
                                for section, key in sorted(changed))
            box = QMessageBox(
                QMessageBox.Information, "Review disk changes",
                f"{len(changed)} saved settings changed. Load them into Settings for review?",
                QMessageBox.Ok | QMessageBox.Cancel, self,
            )
            box.setDetailedText(preview)
            if box.exec() != QMessageBox.Ok:
                return
            if use_disk:
                self._draft = {identity: value for identity, value in self._draft.items() if identity not in changed}
                if any(section == HORIZON_SECTION for section, _ in changed):
                    self.horizon_page.load_settings(latest.settings)
                if self.time_sync_page is not None and any(section == TIME_SYNC_SECTION for section, _ in changed):
                    self.time_sync_page.load_settings(latest.settings)
            self._reload_fields.update(unreviewed)
            self._external_review_pending = False
            self._adopt_snapshot(latest)
        except (IniError, OSError, ValueError) as exc:
            self.status.setText(f"Could not reload settings · {exc}")

    def _tracking_change_summary(self, keys: set[_FieldId], candidate: SettingsSnapshot) -> str:
        tracking = {key for key in keys if activation_group(*key) == "tracking"}
        if not tracking:
            return ""
        active = self._active_settings()
        before = active.get("ANTENNA", {})
        after = replace_settings_fields(active, candidate.settings, tracking).get("ANTENNA", {})
        effects = tracking | {("ANTENNA", f"{axis}_{phase}_ERROR_THRESHOLD")
                              for axis in ("AZ", "EL") for phase in ("TRACKING", "APPROACH", "CLOSE")}
        lines = []
        for key in sorted(effects):
            old, new = (motion_setting_value(options, key[1].lower()) for options in (before, after))
            if old == new:
                continue
            spec = get_setting_spec(*key)
            unit = f" {spec.unit}" if spec.unit else ""
            lines.append(f"{spec.label}: {old}{unit} → {new}{unit}")
        return "\n".join(lines)

    def _confirm_tracking_cycle(self, keys: set[_FieldId], candidate: SettingsSnapshot) -> bool:
        self.apply_on_next_cycle = False
        self.confirmed_tracking_generation = None
        summary = self._tracking_change_summary(keys, candidate)
        if not summary or not self._tracking_active():
            return True
        generation = self._tracking_generation() if self._tracking_generation is not None else None
        box = QMessageBox(QMessageBox.Question, "Apply tracking settings", summary, parent=self)
        next_cycle = box.addButton("Apply on next cycle", QMessageBox.AcceptRole)
        wait = box.addButton("Wait until idle", QMessageBox.AcceptRole)
        cancel = box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(wait)
        box.setEscapeButton(cancel)
        box.exec()
        selected = box.clickedButton()
        if selected not in (next_cycle, wait):
            return False
        if summary != self._tracking_change_summary(keys, candidate) or (
            selected is next_cycle and (not self._tracking_active()
                or self._tracking_generation is not None and self._tracking_generation() is not generation)
        ):
            self.status.setText("Active tracking changed while reviewing. Apply again to see the current differences.")
            return False
        self.apply_on_next_cycle = selected is next_cycle
        self.confirmed_tracking_generation = generation if self.apply_on_next_cycle else None
        return True

    def _apply_current(self) -> bool:
        if not self._check_current():
            if self._errors:
                first = next(iter(self._errors))
                self.open_page(self._route(first), first)
            return False
        try:
            changes, preferences, _ = self._batch()
            keys = {self._identity(section, key) for section, values in changes.items() for key in values}
            keys.update(self._reload_fields)
            if not keys and not preferences:
                return True
            candidate = preview_settings_batch(self._snapshot, changes) if changes else self._snapshot
            actual_errors = validate_settings(candidate.settings, keys)
            if actual_errors:
                first, message = next(iter(actual_errors.items()))
                self.open_page(self._route(first), first)
                self.status.setText(f"{first[0]} / {first[1]} · {message}")
                return False
            if not self._confirm_tracking_cycle(keys, candidate):
                return False
            confirmed_summary = self._tracking_change_summary(keys, candidate)
            if self._check_approval is not None:
                self._check_approval(candidate, keys)
            self._saving = True
            if not self._is_json and preferences:
                self._check_legacy_preferences(preferences)
            if changes or self._reload_fields:
                try:
                    self._snapshot = save_settings_batch(self._snapshot, changes)
                except SettingsConflictError:
                    if self._reload_fields:
                        raise
                    latest = open_settings_snapshot(self._snapshot.path)
                    changes = rebase_settings_changes(self._snapshot, latest, changes)
                    candidate = preview_settings_batch(latest, changes)
                    errors = validate_settings(candidate.settings, keys)
                    if errors:
                        self._errors = errors
                        field, message = next(iter(errors.items()))
                        self.open_page(self._route(field), field)
                        self.status.setText(f"{field[0]} / {field[1]} · {message}")
                        return False
                    if self._tracking_change_summary(keys, candidate) != confirmed_summary:
                        if not self._confirm_tracking_cycle(keys, candidate):
                            return False
                    if self._check_approval is not None:
                        self._check_approval(candidate, keys)
                    self._snapshot = save_settings_batch(latest, changes)
            if not self._is_json and preferences:
                self._save_legacy_preferences(preferences)
            self._draft.clear()
            self._reload_fields.clear()
            self._external_conflict = False
            saved_values = self._effective_map(self._snapshot)
            for key in keys:
                if key in saved_values:
                    self._reviewed_values[key] = saved_values[key]
                else:
                    self._reviewed_values.pop(key, None)
            self._external_review_pending = bool(self._different_keys(self._reviewed_values, saved_values))
            self._load_specialized()
            self._load_fields()
            self._show_page(self._page_id)
            self.apply_button.setEnabled(False)
            self.status.setText("Settings saved. External changes to review." if self._external_review_pending else "Settings saved.")
            if keys:
                self.file_saved.emit(self._snapshot, frozenset(keys))
            if preferences:
                self.preferences_saved.emit(preferences)
            if self.time_sync_page is not None:
                self.time_sync_page.refresh_status()
            return True
        except SettingsConflictError as exc:
            self.status.setText(f"Settings changed outside this draft. Reload to review the conflict. {exc}")
        except (IniError, OSError, ValueError) as exc:
            self.status.setText(f"Could not save settings · {exc}")
        finally:
            self._saving = False
        return False

    def _apply_and_close(self) -> None:
        if self._apply_current():
            self.accept()

    def _check_legacy_preferences(self, changes: dict[str, object]) -> None:
        self._qt.sync()
        if self._qt.status() != QSettings.NoError:
            raise OSError("Legacy preferences are inaccessible.")
        checked = set(changes)
        if _Y_MIN in checked or _Y_MAX in checked:
            checked.update((_Y_MIN, _Y_MAX))
        for key in checked:
            present, value = self._qt.contains(key), self._qt.value(key)
            before_present, before_value = self._qt_original[key]
            if present != before_present or (present and value != before_value):
                raise SettingsConflictError()

    def _save_legacy_preferences(self, changes: dict[str, object]) -> None:
        for key, value in changes.items():
            self._qt.setValue(key, json.dumps(value, ensure_ascii=False) if key == _FAVORITES else value)
        self._qt.sync()
        if self._qt.status() != QSettings.NoError:
            raise OSError("Could not save legacy preferences.")

    def set_activation_status(self, rows: Iterable[tuple]) -> None:
        self._activation_rows = list(rows)
        self._pending_button.setVisible(bool(self._activation_rows))
        self._pending_button.setText(f"Application status ({len(self._activation_rows)})…")

    def _show_activation_details(self) -> None:
        rows = tuple(self._activation_rows)
        dialog = QDialog(self)
        dialog.setWindowTitle("Settings application status")
        dialog.resize(800, 340)
        layout = QVBoxLayout(dialog)
        table = QTableWidget(len(rows), 4, dialog)
        table.setHorizontalHeaderLabels(("Setting", "Active", "Saved", "Status"))
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.verticalHeader().hide()
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        for row, values in enumerate(rows):
            for column, value in enumerate(values[1:5]):
                cell = QTableWidgetItem(str(value))
                cell.setToolTip(str(value))
                table.setItem(row, column, cell)
        table.resizeRowsToContents()
        layout.addWidget(table, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        locate = buttons.addButton("Open setting", QDialogButtonBox.ActionRole)
        locate.setEnabled(False)
        retry = buttons.addButton("Retry group", QDialogButtonBox.ActionRole)
        revert = buttons.addButton("Restore group’s active values…", QDialogButtonBox.ActionRole)

        def selected_group():
            row = table.currentRow()
            return rows[row][0] if 0 <= row < len(rows) else None

        def retry_group() -> None:
            if group := selected_group():
                dialog.accept()
                self.retry_requested.emit(group)

        def restore() -> None:
            group = selected_group()
            if group is None:
                return
            summary = "\n".join(f"{label}: {saved} → {active}" for name, label, active, saved, *_ in rows if name == group)
            if QMessageBox.question(dialog, "Restore active values",
                                    f"Restore the active values for this group?\n\n{summary}") == QMessageBox.Yes:
                dialog.accept()
                self.revert_requested.emit(group)

        def open_selected() -> None:
            row = table.currentRow()
            values = rows[row] if 0 <= row < len(rows) else ()
            if len(values) > 5:
                field = self._identity(*values[5])
                dialog.accept()
                self.open_page(self._route(field), field)

        def refresh_actions() -> None:
            group = selected_group()
            locate.setEnabled(group is not None and len(rows[table.currentRow()]) > 5)
            retry.setEnabled(group is not None)
            revert.setEnabled(group is not None)

        table.itemSelectionChanged.connect(refresh_actions)
        refresh_actions()
        table.cellDoubleClicked.connect(lambda *_: open_selected())
        locate.clicked.connect(open_selected)
        retry.clicked.connect(retry_group)
        revert.clicked.connect(restore)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def done(self, result: int) -> None:
        self._status_timer.stop()
        if self.axis_parameters_page is not None:
            self.axis_parameters_page.cancel_pending()
        self._draft.clear()
        self._reload_fields.clear()
        self._load_specialized()
        super().done(result)
