"""Native input widgets for the settings editor."""

from collections.abc import Callable
import json

from PyQt5.QtCore import QRegularExpression, QSignalBlocker, Qt, pyqtSignal
from PyQt5.QtGui import QRegularExpressionValidator
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QHeaderView, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from antrack.gui.favorites import FavoriteTargets

_BOOL = {"true": True, "false": False, "yes": True, "no": False, "on": True, "off": False, "1": True, "0": False}
_NUMBER = {
    "int": r"[+-]?\d+",
    "float": r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?",
}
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


def make_editor(field, value: str, on_change: Callable[[str], None]) -> QWidget:
    if field.kind == "bool":
        editor = QCheckBox("Enabled")
        state = _BOOL.get(value.strip().casefold())
        editor.setTristate(state is None)
        editor.setCheckState(Qt.PartiallyChecked if state is None else Qt.Checked if state else Qt.Unchecked)
        editor.stateChanged.connect(lambda state: on_change(
            "true" if state == Qt.Checked else "false" if state == Qt.Unchecked else value,
        ))
    elif field.kind == "enum":
        editor = QComboBox()
        for option, label in field.choices:
            editor.addItem(label, option)
        index = editor.findData(value)
        if index < 0:
            editor.addItem(f"Stored value ({value})" if value else "Use default", value)
            index = editor.count() - 1
        editor.setCurrentIndex(index)
        editor.currentIndexChanged.connect(lambda _index: on_change(str(editor.currentData())))
    elif field.kind == "json":
        try:
            groups = _decode_favorites(value, complete=False)
        except ValueError:
            editor = QPlainTextEdit(value)
            editor.setMaximumHeight(140)
            editor.textChanged.connect(lambda: on_change(editor.toPlainText()))
        else:
            editor = _FavoritesEditor(groups)
            editor.changed.connect(lambda text: on_change(text))
    elif field.kind == "native_json" or "\n" in value:
        editor = QPlainTextEdit(value)
        editor.setMaximumHeight(100)
        editor.setReadOnly(field.readonly)
        editor.textChanged.connect(lambda: on_change(editor.toPlainText()))
    else:
        editor = QLineEdit(value)
        editor.setReadOnly(field.readonly)
        if field.unset:
            editor.setPlaceholderText("Use default")
        if field.kind in _NUMBER:
            editor.setValidator(QRegularExpressionValidator(QRegularExpression(_NUMBER[field.kind]), editor))
        editor.textChanged.connect(lambda text: on_change(text))
    return editor
