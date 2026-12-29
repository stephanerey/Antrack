"""Add or edit a profile target without moving the antenna."""

from __future__ import annotations

from pathlib import Path

from PyQt5.QtCore import QDateTime, Qt, QTimer
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QStackedWidget,
    QVBoxLayout, QWidget,
)

from antrack.gui.target_categories import TARGET_CATEGORIES
from antrack.tracking.custom_objects import CustomObject, format_angle, format_ra, parse_angle, parse_ra


def _input(placeholder: str) -> QLineEdit:
    field = QLineEdit()
    field.setPlaceholderText(placeholder)
    return field


def _hint(text: str) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setProperty("role", "muted")
    return label


class CustomObjectDialog(QDialog):
    """Keep edits private until accepted. Only immutable snapshots leave the GUI thread."""

    def __init__(
        self, parent, *, category: str, obj: CustomObject | None = None, duplicate: bool = False,
        favorite: bool = True, capture=None, check=None, submit_task=None,
    ):
        super().__init__(parent)
        operation = "Duplicate" if duplicate else "Edit" if obj else "Add"
        self.setWindowTitle(f"{operation} custom object")
        self.setMinimumWidth(490)
        self.result_object = None
        self._capture = capture
        self._check = check
        self._submit = submit_task
        self._pending = None
        self._poll = QTimer(self)
        self._poll.setInterval(60)
        self._poll.timeout.connect(self._finish_check)
        self._original_angles = {}
        self._original_expiry = obj.expires_utc if obj else ""
        self._checked_csv = None
        self._identity = {}
        if obj and not duplicate:
            self._identity = dict(uid=obj.uid, created_utc=obj.created_utc)
            if obj.source == "csv":
                self._checked_csv = (obj.csv_path, obj.url)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        details = QFormLayout()
        self.name_edit = _input("Object name")
        self.name_edit.setMaxLength(128)
        self.category_combo = QComboBox()
        for kind, label in TARGET_CATEGORIES:
            self.category_combo.addItem(label, kind)
        self.category_combo.setCurrentIndex(self.category_combo.findData(obj.category if obj else category))
        self.description_edit = _input("Optional notes")
        details.addRow("&Name", self.name_edit)
        details.addRow("&Category", self.category_combo)
        details.addRow("&Description", self.description_edit)
        layout.addLayout(details)

        group = QGroupBox("Position")
        position = QVBoxLayout(group)
        position.setContentsMargins(12, 18, 12, 12)
        self.source_combo = QComboBox()
        self.source_combo.setAccessibleName("Position source")
        self._pages = QStackedWidget()
        position.addWidget(self.source_combo)
        position.addWidget(self._pages)
        self._build_sources()
        self.auto_update = QCheckBox("Request automatic ephemeris updates")
        self.auto_update.setChecked(obj.automatic_update if obj else True)
        self.auto_update.setToolTip(
            "When disabled, use the local cache. Find target or Check table requests an update. "
            "Other targets using the same source may still refresh the shared cache."
        )
        position.addWidget(self.auto_update)
        feedback = QHBoxLayout()
        self.check_button = QPushButton()
        self.check_button.setAutoDefault(False)
        self.check_button.clicked.connect(self._start_check)
        self.check_button.setVisible(check is not None and submit_task is not None)
        feedback.addWidget(self.check_button)
        self.status = _hint("")
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.status.setMinimumHeight(2 * self.status.fontMetrics().lineSpacing())
        feedback.addWidget(self.status, 1)
        position.addLayout(feedback)
        layout.addWidget(group)

        options = QHBoxLayout()
        self.expiry_box = QCheckBox("Valid until (UTC)")
        self.expiry_edit = QDateTimeEdit()
        self.expiry_edit.setAccessibleName("Expiration in UTC")
        self.expiry_edit.setTimeSpec(Qt.UTC)
        self.expiry_edit.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.expiry_edit.setCalendarPopup(True)
        self.expiry_edit.setDateTime(
            QDateTime.fromString(self._original_expiry, Qt.ISODate).toUTC()
            if self._original_expiry else QDateTime.currentDateTimeUtc().addDays(1)
        )
        self.expiry_box.toggled.connect(self.expiry_edit.setEnabled)
        self.expiry_box.setChecked(bool(self._original_expiry))
        self.expiry_edit.setEnabled(self.expiry_box.isChecked())
        self.favorite_box = QCheckBox("Add to favorites")
        self.favorite_box.setChecked(favorite)
        options.addWidget(self.expiry_box)
        options.addWidget(self.expiry_edit)
        options.addStretch()
        options.addWidget(self.favorite_box)
        layout.addLayout(options)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.save_button = buttons.addButton("Save and select", QDialogButtonBox.AcceptRole)
        self.save_button.setProperty("accent", True)
        self.save_button.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.source_combo.currentIndexChanged.connect(self._change_source)
        default = {"Artificial Satellite": "norad", "Spacecraft": "horizons", "Solar System": "horizons"}
        self.source_combo.setCurrentIndex(self.source_combo.findData(obj.source if obj else default.get(category, "radec")))
        if obj:
            self.name_edit.setText(obj.name[:121] + " (copy)" if duplicate else obj.name)
            self.description_edit.setText(obj.description)
            if obj.source == "azel":
                self._set_horizontal(obj.az_deg, obj.el_deg)
            elif obj.source == "radec":
                self._set_angle(self.ra_edit, obj.ra_hours, format_ra(obj.ra_hours))
                self._set_angle(self.dec_edit, obj.dec_deg, format_angle(obj.dec_deg))
            elif obj.source == "horizons":
                self.horizons_edit.setText(obj.target_id)
                self.approximate_box.setChecked(obj.approximate)
            elif obj.source == "norad":
                self.norad_edit.setText(obj.target_id)
            elif obj.source == "csv":
                self.csv_path.setText(obj.csv_path)
                self.csv_url.setText(obj.url)
        self._change_source()
        for field in group.findChildren(QLineEdit):
            field.textChanged.connect(self.status.clear)
        self.approximate_box.toggled.connect(self.status.clear)
        self.expiry_box.toggled.connect(self.status.clear)
        self.expiry_edit.dateTimeChanged.connect(self.status.clear)
        self.name_edit.selectAll()
        self.name_edit.setFocus()

    @property
    def add_to_favorites(self) -> bool:
        return self.favorite_box.isChecked()

    def _page(self, key: str, label: str) -> QFormLayout:
        self.source_combo.addItem(label, key)
        page = QWidget()
        self._pages.addWidget(page)
        form = QFormLayout(page)
        form.setContentsMargins(0, 4, 0, 0)
        return form

    def _build_sources(self):
        fixed = self._page("azel", "Fixed azimuth / elevation")
        self.az_edit = _input("ddd:mm:ss.s")
        self.el_edit = _input("±dd:mm:ss.s")
        fixed.addRow("Azimuth", self.az_edit)
        fixed.addRow("Elevation", self.el_edit)
        fixed.addRow(_hint("Enter degrees, minutes and seconds or decimal degrees. The antenna stays at these angles."))
        self.capture_button = QPushButton("Use current antenna position")
        self.capture_button.setAutoDefault(False)
        self.capture_button.setEnabled(self._capture is not None)
        self.capture_button.clicked.connect(self._capture_position)
        fixed.addRow(self.capture_button)

        sky = self._page("radec", "Fixed right ascension / declination (ICRS)")
        self.ra_edit = _input("hh:mm:ss.s")
        self.dec_edit = _input("±dd:mm:ss.s")
        sky.addRow("Right ascension", self.ra_edit)
        sky.addRow("Declination", self.dec_edit)
        sky.addRow(_hint(
            "Enter RA in hours and Dec in degrees. Tracking follows the sky as Earth rotates. "
            "A moving object needs updated coordinates."
        ))

        horizons = self._page("horizons", "JPL Horizons")
        self.horizons_edit = _input("−31 for Voyager 1 or 469219; for Kamoʻoalewa")
        self.approximate_box = QCheckBox("Approximate another object's position with this target")
        horizons.addRow("Horizons ID", self.horizons_edit)
        horizons.addRow(_hint("For an asteroid, append a semicolon to the number. Use Find target to verify coverage."))
        horizons.addRow(self.approximate_box)

        satellite = self._page("norad", "Satellite (TLE / NORAD)")
        self.norad_edit = _input("e.g. 25544")
        satellite.addRow("NORAD ID", self.norad_edit)
        satellite.addRow(_hint(
            "The satellite must be in a configured TLE group. Antrack uses the latest available elements from that group."
        ))

        csv = self._page("csv", "CSV ephemeris")
        self.csv_path = _input("Local CSV file")
        self.csv_url = _input("https://…")
        browse = QPushButton("Browse…")
        browse.setAutoDefault(False)
        browse.clicked.connect(self._choose_file)
        file_row = QHBoxLayout()
        file_row.addWidget(self.csv_path)
        file_row.addWidget(browse)
        csv.addRow("File", file_row)
        csv.addRow("or URL", self.csv_url)
        csv.addRow(_hint(
            "Include UTC, RA_hms and DEC_dms for this station’s apparent directions on ICRF axes. "
            "Use a local file or a direct HTTPS link."
        ))

    def _change_source(self):
        self._pages.setCurrentIndex(self.source_combo.currentIndex())
        key = self.source_combo.currentData()
        self.auto_update.setVisible(key in {"horizons", "csv"})
        self.check_button.setText({"horizons": "Find target", "norad": "Find satellite", "csv": "Check table"}.get(key, "Preview"))
        self._message("")

    def _message(self, text: str, role="muted"):
        self.status.setText(text)
        self.status.setProperty("role", role)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select ephemeris", self.csv_path.text(), "CSV files (*.csv);;All files (*)")
        if path:
            self.csv_path.setText(str(Path(path)))
            self.csv_url.clear()

    def _capture_position(self):
        position = self._capture()
        if position is None:
            self._message("Connect the antenna and wait for a fresh position.", "warning")
        else:
            self._set_horizontal(*position)
            self._message("Current antenna position copied.", "success")

    def _set_horizontal(self, az, el):
        self._set_angle(self.az_edit, az, format_angle(az, azimuth=True))
        self._set_angle(self.el_edit, el, format_angle(el))

    def _set_angle(self, field, value, text):
        field.setText(text)
        self._original_angles[field] = (text, value)

    def _angle(self, field, parser, **kwargs):
        # A name edit must never quantize unmodified coordinates to the display precision.
        original = self._original_angles.get(field)
        if original and field.text() == original[0]:
            return original[1]
        return parser(field.text(), **kwargs)

    def _object(self, *, preview=False) -> CustomObject:
        source = self.source_combo.currentData()
        values = dict(self._identity)
        if source in {"horizons", "csv"}:
            values["automatic_update"] = self.auto_update.isChecked()
        if source == "azel":
            values.update(az_deg=self._angle(self.az_edit, parse_angle, azimuth=True),
                          el_deg=self._angle(self.el_edit, parse_angle))
        elif source == "radec":
            values.update(ra_hours=self._angle(self.ra_edit, parse_ra), dec_deg=self._angle(self.dec_edit, parse_angle))
        elif source == "horizons":
            values.update(target_id=self.horizons_edit.text().strip().replace("−", "-"),
                          approximate=self.approximate_box.isChecked())
        elif source == "norad":
            values.update(target_id=self.norad_edit.text().strip())
        elif source == "csv":
            values.update(csv_path=self.csv_path.text().strip(), url=self.csv_url.text().strip())
        if self.expiry_box.isChecked():
            expiry = self.expiry_edit.dateTime().toUTC()
            values["expires_utc"] = (self._original_expiry if expiry == QDateTime.fromString(self._original_expiry, Qt.ISODate)
                                     else expiry.toString(Qt.ISODate))
        name = self.name_edit.text().strip()
        obj = CustomObject(name=name or ("Preview" if preview else ""), category=self.category_combo.currentData(),
                           source=source, description=self.description_edit.text().strip(), **values)
        obj.validate()
        if not self._identity:
            self._identity = dict(uid=obj.uid, created_utc=obj.created_utc)
        return obj

    def _start_check(self, *, save=False):
        if self._pending:
            return
        try:
            obj = self._object(preview=not save)
            future = self._submit(self._check, obj)
        except (ValueError, RuntimeError, OSError) as exc:
            self._message(str(exc), "danger")
            return
        self._pending = (future, obj, save)
        self.check_button.setEnabled(False)
        self.save_button.setEnabled(False)
        self._message("Checking position source…")
        self._poll.start()

    def _finish_check(self):
        future, obj, save = self._pending
        if not future.done():
            return
        self._poll.stop()
        self._pending = None
        self.check_button.setEnabled(True)
        self.save_button.setEnabled(True)
        try:
            if obj != self._object(preview=not save):
                self._message("The object changed. Check the new values.", "warning")
                return
            message = future.result()
        except Exception as exc:
            self._message(str(exc) or "No position data available.", "danger")
            return
        self._message(message, "success")
        if obj.source == "csv":
            self._checked_csv = (obj.csv_path, obj.url)
        if save:
            self.accept()

    def accept(self):
        if self._pending:
            return
        try:
            obj = self._object()
        except ValueError as exc:
            self._message(str(exc), "danger")
            return
        if (obj.source == "csv" and self._checked_csv != (obj.csv_path, obj.url)
                and self._check is not None and self._submit is not None):
            self._start_check(save=True)
            return
        self.result_object = obj
        super().accept()

    def done(self, result):
        self._poll.stop()
        if self._pending:
            self._pending[0].cancel()
            self._pending = None
        super().done(result)
