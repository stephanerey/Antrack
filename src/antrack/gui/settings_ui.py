"""Staged editing of Antrack's configuration file and Qt preferences."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from configparser import Error as IniError
from dataclasses import dataclass
import json
import math

from PyQt5.QtCore import QRegularExpression, QSettings, QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QRegularExpressionValidator
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from antrack.core.application_config import (
    APPLICATION_SECTION, APPLICATION_SETTING_KEYS, LEGACY_APPLICATION_SECTION, ApplicationSettings, ApplicationSettingsError,
    load_application_settings,
)
from antrack.core.time_config import TIME_SYNC_SECTION
from antrack.gui.favorites import FavoriteTargets
from antrack.gui.flyby_precision_ui import FlybyPrecisionPage
from antrack.gui.horizon_settings_ui import HorizonSettingsPage
from antrack.gui.time_sync_ui import TimeSyncPage
from antrack.tracking.horizon import HORIZON_SECTION
from antrack.tracking.horizons_precision import PRECISION_SECTION
from antrack.utils.qt_settings import open_qt_preferences
from antrack.utils.settings_loader import SettingsConflictError, SettingsSnapshot, preview_settings_batch, save_settings_batch
from antrack.utils.settings_schema import SETTINGS_SCHEMA, SettingSpec, get_setting_spec, validate_settings


_FAVORITES = FavoriteTargets.settings_key
_AUDIO_ID = "noise_monitor/audio_device_id"
_AUDIO_LABEL = "noise_monitor/audio_device_label"
_AUTO_SCALE = "noise_monitor/auto_scale_y"
_Y_MIN = "noise_monitor/y_min"
_Y_MAX = "noise_monitor/y_max"
_ACTIVATION = {
    "immediate": "Applies on save",
    "reconnect": "Reconnect required",
    "restart": "Restart required",
}
_BOOL = {"true": True, "false": False, "yes": True, "no": False, "on": True, "off": False, "1": True, "0": False}
_NUMBER = {
    "int": r"[+-]?\d+",
    "float": r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?",
}
_LEGACY_FIELDS = {
    "ANTENNA": frozenset(("AZ_ERROR_THRESHOLD", "EL_ERROR_THRESHOLD", "APPROACH_TRACKING_DEGREES", "CLOSE_TRACKING_DEGREES")),
    "SDR": frozenset(("DISPLAY_DECIMATION",)),
}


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
    inherited: str = ""

    @property
    def identity(self) -> tuple[str, str]:
        return self.section, self.key


def _file_field(
    section: str, key: str, value: str, spec: SettingSpec | None, *, unset: bool = False, inherited: str = "",
) -> _Field:
    if spec is None:
        return _Field(section, key, value, key)
    help_text = spec.description
    if spec.minimum is not None and spec.maximum is not None:
        help_text += f" Range {spec.minimum:g} to {spec.maximum:g}."
    elif spec.minimum is not None:
        help_text += f" Minimum {spec.minimum:g}."
    elif spec.maximum is not None:
        help_text += f" Maximum {spec.maximum:g}."
    return _Field(
        section, key, value, spec.label, spec.kind, help_text, spec.unit, spec.activation,
        tuple((option, option) for option in spec.options), unset=unset, inherited=inherited,
    )


def _text_label(text: str = "", *, role: str = "") -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    if role:
        label.setProperty("role", role)
    return label


def _decode_favorites(value: str, *, complete: bool = True) -> dict[str, list[list[str]]]:
    groups = json.loads(value)
    if not isinstance(groups, dict) or any(
        not isinstance(entries, list) or any(
            not isinstance(entry, list) or len(entry) != 2 or any(not isinstance(part, str) for part in entry)
            for entry in entries
        )
        for entries in groups.values()
    ):
        raise ValueError("Expected favorite groups containing target IDs and labels.")
    if complete and any(
        not group.strip() or any(not value.strip() for entry in entries for value in entry)
        for group, entries in groups.items()
    ):
        raise ValueError("Enter the group, target ID and label for every favorite.")
    if complete and any(not FavoriteTargets.supports(group) for group in groups):
        raise ValueError("Use one of the supported favorite groups listed below the table.")
    return groups


class _FavoritesEditor(QWidget):
    changed = pyqtSignal(str)

    def __init__(self, groups: dict[str, list[list[str]]]) -> None:
        super().__init__()
        self._groups = tuple(group for group in groups if group.strip())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, 3)
        self.table.setAccessibleName("Favorite targets")
        self.table.setHorizontalHeaderLabels(("Group", "Target ID", "Label"))
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setMinimumHeight(230)
        layout.addWidget(self.table)
        for group, entries in groups.items():
            for query, label in entries:
                self._append_row((group, query, label))
        controls = QHBoxLayout()
        add = QPushButton("Add favorite")
        add.clicked.connect(self._add)
        controls.addWidget(add)
        self._remove_button = QPushButton("Remove selected")
        self._remove_button.clicked.connect(self._remove)
        self._remove_button.setEnabled(False)
        controls.addWidget(self._remove_button)
        controls.addStretch(1)
        layout.addLayout(controls)
        self.table.itemChanged.connect(self._emit_changes)
        self.table.itemSelectionChanged.connect(
            lambda: self._remove_button.setEnabled(bool(self.table.selectedItems()))
        )

    def _append_row(self, values: tuple[str, str, str]) -> int:
        row = self.table.rowCount()
        self.table.insertRow(row)
        for column, value in enumerate(values):
            self.table.setItem(row, column, QTableWidgetItem(value))
        return row

    def _add(self) -> None:
        with QSignalBlocker(self.table):
            row = self._append_row(("", "", ""))
        first = self.table.item(row, 0)
        self.table.setCurrentItem(first)
        self.table.editItem(first)
        self._emit_changes()

    def _remove(self) -> None:
        for row in sorted({item.row() for item in self.table.selectedItems()}, reverse=True):
            self.table.removeRow(row)
        self._emit_changes()

    def _emit_changes(self) -> None:
        groups = {group: [] for group in self._groups}
        for row in range(self.table.rowCount()):
            group, query, label = (self.table.item(row, column).text() for column in range(3))
            groups.setdefault(group, []).append([query, label])
        self.changed.emit(json.dumps(groups, ensure_ascii=False))


class _SettingsPage(QWidget):
    changed = pyqtSignal()

    def __init__(self, parent=None, *, include_unset: bool = False):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search sections or settings…")
        self.search.setAccessibleName("Search settings")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        self.show_unset = QCheckBox("Show unset settings") if include_unset else None
        if self.show_unset is not None:
            self.show_unset.toggled.connect(self._filter)
            layout.addWidget(self.show_unset)
        splitter = QSplitter(Qt.Horizontal)
        self.sections = QListWidget()
        self.sections.setAccessibleName("Settings sections")
        self.sections.setMinimumWidth(160)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        splitter.addWidget(self.sections)
        splitter.addWidget(self.scroll)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([185, 620])
        layout.addWidget(splitter, 1)

        self._fields: list[_Field] = []
        self._visible: list[_Field] = []
        self._draft: dict[tuple[str, str], str] = {}
        self._errors: dict[tuple[str, str], str] = {}
        self._error_labels: dict[tuple[str, str], QLabel] = {}
        self.search.textChanged.connect(self._filter)
        self.sections.currentTextChanged.connect(self._show_section)

    @property
    def changes(self) -> dict[tuple[str, str], str]:
        return dict(self._draft)

    def load_fields(self, fields: Iterable[_Field]) -> None:
        self._fields = list(fields)
        self._draft.clear()
        self._errors.clear()
        self._filter()

    def set_errors(self, errors: Mapping[tuple[str, str], str]) -> None:
        self._errors = dict(errors)
        for key, label in self._error_labels.items():
            error = self._errors.get(key, "")
            label.setText(error)
            label.setVisible(bool(error))

    def _filter(self) -> None:
        item = self.sections.currentItem()
        selected = item.text() if item is not None else ""
        query = self.search.text().strip().casefold()
        show_unset = self.show_unset is not None and self.show_unset.isChecked()
        self._visible = [
            field for field in self._fields
            if (not field.unset or show_unset or field.identity in self._draft)
            and query in " ".join((field.section, field.key, field.label, field.help)).casefold()
        ]
        sections = list(dict.fromkeys(field.section for field in self._visible))
        with QSignalBlocker(self.sections):
            self.sections.clear()
            self.sections.addItems(sections)
            if sections:
                self.sections.setCurrentRow(sections.index(selected) if selected in sections else 0)
        self._show_section(self.sections.currentItem().text() if sections else "")

    def _show_section(self, section: str) -> None:
        content = QWidget()
        layout = QFormLayout(content)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(10)
        layout.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        layout.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self._error_labels.clear()

        for field in self._visible:
            if field.section != section:
                continue
            body = QWidget()
            row = QVBoxLayout(body)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(3)
            editor = self._make_editor(field)
            editor.setObjectName(f"setting:{field.section}/{field.key}")
            editor.setAccessibleName(field.label)
            row.addWidget(editor)
            unset = f"Inherited value: {field.inherited}" if field.inherited else "Unset in the file" if field.unset else ""
            metadata = " · ".join(
                item for item in (field.unit, _ACTIVATION.get(field.activation, ""), unset, field.help) if item
            )
            if metadata:
                row.addWidget(_text_label(metadata, role="muted"))
            error = self._errors.get(field.identity, "")
            error_label = _text_label(error, role="danger")
            error_label.setVisible(bool(error))
            row.addWidget(error_label)
            self._error_labels[field.identity] = error_label
            label = _text_label(field.label)
            label.setToolTip(f"{field.section} / {field.key}")
            label.setBuddy(editor)
            layout.addRow(label, body)
        if not section:
            layout.addRow(_text_label("No matching settings.", role="muted"))
        self.scroll.setWidget(content)

    def _make_editor(self, field: _Field) -> QWidget:
        value = self._draft.get(field.identity, field.value)
        if field.kind == "bool":
            editor = QCheckBox("Enabled" if not field.unset else "Enabled (partial uses default)")
            state = _BOOL.get(value.strip().casefold())
            editor.setTristate(field.unset or state is None)
            editor.setCheckState(Qt.PartiallyChecked if state is None else Qt.Checked if state else Qt.Unchecked)
            editor.stateChanged.connect(lambda state: self._set_bool(field, state))
        elif field.kind == "enum":
            editor = QComboBox()
            if field.unset:
                editor.addItem("Unset (use default)", "")
            for option, label in field.choices:
                editor.addItem(label, option)
            index = editor.findData(value)
            if index < 0:
                editor.addItem(f"Stored value ({value})" if value else "Stored value (empty)", value)
                index = editor.count() - 1
            editor.setCurrentIndex(index)
            editor.currentIndexChanged.connect(lambda _index: self._set_value(field, str(editor.currentData())))
        elif field.kind == "json":
            try:
                groups = _decode_favorites(value, complete=False)
            except ValueError:
                editor = QPlainTextEdit(value)
                editor.setMaximumHeight(140)
                editor.textChanged.connect(lambda: self._set_value(field, editor.toPlainText()))
            else:
                editor = _FavoritesEditor(groups)
                editor.changed.connect(lambda text: self._set_value(field, text))
        elif "\n" in value:
            editor = QPlainTextEdit(value)
            editor.setMaximumHeight(95)
            editor.setReadOnly(field.readonly)
            editor.textChanged.connect(lambda: self._set_value(field, editor.toPlainText()))
        else:
            editor = QLineEdit(value)
            editor.setReadOnly(field.readonly)
            if field.unset:
                editor.setPlaceholderText("Unset (use default)")
            if field.kind in _NUMBER:
                editor.setValidator(QRegularExpressionValidator(QRegularExpression(_NUMBER[field.kind]), editor))
            editor.textChanged.connect(lambda text: self._set_value(field, text))
        return editor

    def _set_bool(self, field: _Field, state: int) -> None:
        if state == Qt.PartiallyChecked:
            if field.unset:
                self._set_value(field, "")
            return
        original = _BOOL.get(field.value.strip().casefold())
        checked = state == Qt.Checked
        value = field.value if original is checked else "true" if checked else "false"
        self._set_value(field, value)

    def _set_value(self, field: _Field, value: str) -> None:
        same_value = value == field.value
        if not same_value and field.kind == "json":
            try:
                same_value = json.loads(value) == json.loads(field.value)
            except ValueError:
                pass
        if same_value:
            self._draft.pop(field.identity, None)
        else:
            self._draft[field.identity] = value
        self.changed.emit()


class _ApplicationPage(QWidget):
    changed = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        self._checks = {}
        for key, spec in SETTINGS_SCHEMA[APPLICATION_SECTION].items():
            check = QCheckBox(spec.label)
            check.setToolTip(spec.description)
            check.toggled.connect(self.changed)
            layout.addWidget(check)
            self._checks[key] = check
        layout.addStretch(1)
        self._original = {}

    def _values(self) -> dict[str, str]:
        return {key: "true" if check.isChecked() else "false" for key, check in self._checks.items()}

    @property
    def changes(self) -> dict[str, str]:
        return {key: value for key, value in self._values().items() if value != self._original.get(key)}

    def load_settings(self, settings) -> None:
        valid = True
        try:
            values = load_application_settings(settings)
        except ApplicationSettingsError:
            values = ApplicationSettings()
            valid = False
        for key, check in self._checks.items():
            with QSignalBlocker(check):
                check.setChecked(getattr(values, key.lower()))
        self._original = self._values() if valid else {}


class SettingsDialog(QDialog):
    """Edit the file and Qt preferences in independent save operations."""

    file_saved = pyqtSignal(object, object)
    preferences_saved = pyqtSignal(object)

    def __init__(
        self,
        snapshot: SettingsSnapshot,
        parent=None,
        *,
        qt_settings: QSettings | None = None,
        qt_defaults: Mapping[str, object] | None = None,
        audio_outputs: Iterable[tuple[str, str]] = (),
        axis_parameters: QWidget | None = None,
        flyby_precision: FlybyPrecisionPage | None = None,
        time_sync: TimeSyncPage | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(900, 645)
        self._snapshot = snapshot
        self._qt = qt_settings if qt_settings is not None else open_qt_preferences()
        self._qt_defaults = dict(qt_defaults or {})
        self._audio_outputs = {"__default__": "Default system output"}
        self._audio_outputs.update(audio_outputs)
        self._qt_original: dict[str, tuple[bool, object]] = {}
        self._qt_values: dict[str, str] = {}

        layout = QVBoxLayout(self)
        path_label = _text_label(str(snapshot.path), role="muted")
        path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(path_label)
        self.tabs = QTabWidget()
        self.file_page = _SettingsPage(include_unset=True)
        self.preferences_page = _SettingsPage()
        self.application_page = _ApplicationPage()
        self.horizon_page = HorizonSettingsPage()
        self.tabs.addTab(self.file_page, "Configuration file")
        self.tabs.addTab(self.preferences_page, "Qt preferences")
        self.tabs.addTab(self.application_page, "Application")
        self.tabs.addTab(self.horizon_page, "Artificial Horizon")
        self.axis_parameters_page = axis_parameters
        if self.axis_parameters_page is not None:
            self.tabs.addTab(self.axis_parameters_page, "Axis Parameters")
        self.flyby_precision_page = flyby_precision
        if self.flyby_precision_page is not None:
            self.tabs.addTab(self.flyby_precision_page, "Flyby Precision")
            self.flyby_precision_page.configure_requested.connect(self._open_flyby_configuration)
        self.time_sync_page = time_sync
        if self.time_sync_page is not None:
            self.tabs.addTab(self.time_sync_page, "Time Sync")
        layout.addWidget(self.tabs, 1)
        self.status = _text_label()
        self.status.setAccessibleName("Settings status")
        layout.addWidget(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.Apply | QDialogButtonBox.Cancel)
        self.apply_button = buttons.button(QDialogButtonBox.Apply)
        self.apply_button.clicked.connect(self._apply_current)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._validation = QTimer(self)
        self._validation.setSingleShot(True)
        self._validation.setInterval(160)
        self._validation.timeout.connect(self._check_current)
        self.file_page.changed.connect(self._draft_changed)
        self.preferences_page.changed.connect(self._draft_changed)
        self.application_page.changed.connect(self._draft_changed)
        self.horizon_page.changed.connect(self._draft_changed)
        if self.time_sync_page is not None:
            self.time_sync_page.changed.connect(self._draft_changed)
            self.time_sync_page.load_settings(self._snapshot.settings)
        self.tabs.currentChanged.connect(self._check_current)
        self._load_file_page()
        self._load_preferences_page()
        self.application_page.load_settings(self._snapshot.settings)
        self.horizon_page.load_settings(self._snapshot.settings)
        self._check_current()

    def _load_file_page(self) -> None:
        raw = self._snapshot.raw_settings
        fields = [
            _file_field(section, key, value, get_setting_spec(section, key))
            for section, values in raw.items()
            if section.casefold() != "powermeter"
            for key, value in values.items()
            if section.upper() != HORIZON_SECTION or key.upper() not in SETTINGS_SCHEMA[HORIZON_SECTION]
            if section.upper() not in {APPLICATION_SECTION, LEGACY_APPLICATION_SECTION}
            or key.upper() not in APPLICATION_SETTING_KEYS
        ]
        sections = {section.upper(): section for section in raw}
        for canonical_section, specs in SETTINGS_SCHEMA.items():
            if canonical_section in {HORIZON_SECTION, APPLICATION_SECTION}:
                continue
            section = sections.get(canonical_section, canonical_section)
            written = {key.upper() for key in raw.get(section, {})}
            inherited = self._snapshot.settings.get(section, {})
            legacy = _LEGACY_FIELDS.get(canonical_section, ())
            fields.extend(
                _file_field(section, key, "", spec, unset=True, inherited=str(inherited.get(key.lower(), "")))
                for key, spec in specs.items() if key not in written and key not in legacy
            )
        self.file_page.load_fields(fields)

    def _load_preferences_page(self) -> None:
        defaults = {
            _FAVORITES: {}, _AUDIO_ID: "__default__", _AUDIO_LABEL: "", _AUTO_SCALE: True,
            _Y_MIN: -120.0, _Y_MAX: -20.0, **self._qt_defaults,
        }
        for key in (_FAVORITES, _AUDIO_ID, _AUDIO_LABEL, _AUTO_SCALE, _Y_MIN, _Y_MAX):
            present = self._qt.contains(key)
            raw = self._qt.value(key) if present else defaults[key]
            self._qt_original[key] = (present, raw)
            self._qt_values[key] = json.dumps(raw, ensure_ascii=False, indent=2) if isinstance(raw, dict) else str(raw)
        values = self._qt_values
        audio_id = values[_AUDIO_ID]
        audio_outputs = tuple(self._audio_outputs.items())
        if audio_id not in self._audio_outputs:
            saved_label = values[_AUDIO_LABEL] or ("No audio output" if audio_id == "__none__" else "")
            if saved_label:
                audio_outputs += ((audio_id, f"{saved_label} (stored)"),)
        self.preferences_page.load_fields((
            _Field("Favorites", _FAVORITES, values[_FAVORITES], "Favorite targets", "json",
                   "Groups include Artificial Satellite, Star, Radio Source, Spacecraft and Reference."),
            _Field("Noise Monitor", _AUDIO_ID, audio_id, "Audio output", "enum",
                   choices=audio_outputs),
            _Field("Noise Monitor", _AUDIO_LABEL, values[_AUDIO_LABEL], "Stored output label", readonly=True),
            _Field("Noise Monitor", _AUTO_SCALE, values[_AUTO_SCALE], "Automatic vertical scale", "bool"),
            _Field("Noise Monitor", _Y_MIN, values[_Y_MIN], "Manual scale minimum", "float", unit="dB"),
            _Field("Noise Monitor", _Y_MAX, values[_Y_MAX], "Manual scale maximum", "float", unit="dB"),
        ))

    def _draft_changed(self) -> None:
        self.apply_button.setEnabled(bool(getattr(self.tabs.currentWidget(), "changes", None)))
        self._validation.start()

    def _file_changes(self) -> dict[str, dict[str, str]]:
        changes: dict[str, dict[str, str]] = {}
        for (section, key), value in self.file_page.changes.items():
            changes.setdefault(section, {})[key] = value
        return changes

    def _file_errors(self, changes: dict[str, dict[str, str]]) -> dict[tuple[str, str], str]:
        if not changes:
            return {}
        candidate = preview_settings_batch(self._snapshot, changes)
        fields = ((section, key) for section, values in changes.items() for key in values)
        return validate_settings(candidate.settings, fields)

    def _qt_changes(self) -> tuple[dict[str, object], dict[tuple[str, str], str]]:
        draft = self.preferences_page.changes
        changes: dict[str, object] = {}
        errors = {}
        for identity, value in draft.items():
            _section, key = identity
            if key == _FAVORITES:
                try:
                    _decode_favorites(value)
                except ValueError as exc:
                    errors[identity] = str(exc)
                changes[key] = value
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
            try:
                minimum = float(changes.get(_Y_MIN, self._qt_values[_Y_MIN]))
                maximum = float(changes.get(_Y_MAX, self._qt_values[_Y_MAX]))
            except ValueError:
                minimum = maximum = math.nan
            if not minimum < maximum:
                for field in (_Y_MIN, _Y_MAX):
                    errors[("Noise Monitor", field)] = "The minimum must be less than the maximum."
        return changes, errors

    def _open_flyby_configuration(self) -> None:
        self.tabs.setCurrentWidget(self.file_page)
        self.file_page.show_unset.setChecked(True)
        self.file_page.search.setText(PRECISION_SECTION)

    def _check_current(self) -> bool:
        page = self.tabs.currentWidget()
        self._validation.stop()
        if page is self.axis_parameters_page or page is self.flyby_precision_page:
            self.status.clear()
            self.apply_button.setEnabled(False)
            return False
        try:
            if page is self.file_page:
                errors = self._file_errors(self._file_changes())
                original_spelling = {
                    (section.upper(), key.upper()): (section, key)
                    for section, values in self._snapshot.raw_settings.items() for key in values
                }
                original_spelling.update({(section.upper(), key.upper()): (section, key) for section, key in page.changes})
                errors = {original_spelling.get(key, key): error for key, error in errors.items()}
            elif page is self.horizon_page:
                errors = page.validation_errors()
            elif page is self.application_page:
                errors = self._file_errors({APPLICATION_SECTION: page.changes}) if page.changes else {}
            elif page is self.time_sync_page:
                errors = page.validation_errors()
                if not errors and page.changes:
                    errors = self._file_errors({TIME_SYNC_SECTION: page.changes})
            else:
                _, errors = self._qt_changes()
        except (IniError, OSError, ValueError) as exc:
            self.status.setText(str(exc))
            self.apply_button.setEnabled(False)
            return False
        if page not in (self.horizon_page, self.time_sync_page, self.application_page):
            page.set_errors(errors)
        self.apply_button.setEnabled(bool(page.changes) and not errors)
        if errors:
            (section, key), error = next(iter(errors.items()))
            self.status.setText(f"{section} / {key} · {error}")
        else:
            self.status.setText("Unsaved changes in this tab." if page.changes else "")
        return not errors

    def _apply_current(self) -> None:
        if not self._check_current():
            return
        try:
            if self.tabs.currentWidget() is self.file_page:
                changes = self._file_changes()
                if changes:
                    self._save_file(changes)
            elif self.tabs.currentWidget() is self.horizon_page:
                changes = self.horizon_page.prepared_changes()
                if changes:
                    self._save_file(changes, horizon=True)
            elif self.tabs.currentWidget() is self.time_sync_page:
                if self.time_sync_page.changes:
                    self._save_file({TIME_SYNC_SECTION: self.time_sync_page.changes})
            elif self.tabs.currentWidget() is self.application_page:
                if self.application_page.changes:
                    self._save_file({APPLICATION_SECTION: self.application_page.changes})
            else:
                changes, _ = self._qt_changes()
                if changes:
                    self._save_preferences(changes)
        except SettingsConflictError:
            self.status.setText("Settings changed outside this dialog. Close and reopen Settings to refresh.")
        except (IniError, OSError, ValueError) as exc:
            self.status.setText(f"Could not save settings · {exc}")

    def _save_file(self, changes: dict[str, dict[str, str]], *, horizon: bool = False) -> None:
        keys = frozenset((section.upper(), key.upper()) for section, values in changes.items() for key in values)
        refresh_time_page = self.time_sync_page is not None and any(section == TIME_SYNC_SECTION for section, _ in keys)
        activations = {
            spec.activation for section, key in keys if (spec := get_setting_spec(section, key)) is not None
        }
        if any(get_setting_spec(section, key) is None for section, key in keys):
            activations.add("restart")
        self._snapshot = save_settings_batch(self._snapshot, changes)
        if horizon:
            self.horizon_page.load_settings(self._snapshot.settings)
        else:
            self._load_file_page()
        if refresh_time_page:
            self.time_sync_page.load_settings(self._snapshot.settings)
        if any(section == APPLICATION_SECTION for section, _ in keys):
            self.application_page.load_settings(self._snapshot.settings)
        self.apply_button.setEnabled(False)
        notes = [_ACTIVATION[mode] for mode in ("reconnect", "restart") if mode in activations]
        self.status.setText("Configuration saved." + (f" {' · '.join(notes)}." if notes else ""))
        self.file_saved.emit(self._snapshot, keys)
        if refresh_time_page:
            self.time_sync_page.refresh_status()

    def _save_preferences(self, changes: dict[str, object]) -> None:
        self._qt.sync()
        if self._qt.status() != QSettings.NoError:
            raise OSError("Qt preferences are inaccessible.")
        checked = set(changes)
        if _Y_MIN in checked or _Y_MAX in checked:
            checked.update((_Y_MIN, _Y_MAX))
        for key in checked:
            present, value = self._qt.contains(key), self._qt.value(key)
            before_present, before_value = self._qt_original[key]
            if present != before_present or (present and value != before_value):
                raise SettingsConflictError()
        for key, value in changes.items():
            self._qt.setValue(key, value)
        self._qt.sync()
        if self._qt.status() != QSettings.NoError:
            raise OSError("Qt could not confirm that the preferences were written.")
        self._load_preferences_page()
        self.application_page.load_settings(self._snapshot.settings)
        self.apply_button.setEnabled(False)
        self.status.setText("Qt preferences saved.")
        self.preferences_saved.emit(changes)

    def done(self, result: int) -> None:
        self._validation.stop()
        if self.axis_parameters_page is not None:
            self.axis_parameters_page.cancel_pending()
        self._load_file_page()
        self._load_preferences_page()
        self.horizon_page.load_settings(self._snapshot.settings)
        super().done(result)
