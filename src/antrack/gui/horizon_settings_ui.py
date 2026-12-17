"""Edit the observer's artificial horizon in the Settings dialog."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from PyQt5.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from antrack.tracking.horizon import (
    HORIZON_SECTION,
    ArtificialHorizon,
    HorizonFormatError,
    horizon_enabled,
    horizon_settings,
    import_horizon_file,
    parse_horizon_points,
)
from antrack.utils.settings_schema import FieldKey, validate_settings


class HorizonSettingsPage(QWidget):
    changed = pyqtSignal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._saved: dict[str, object] = {}
        self._saved_enabled = False
        self._enabled_touched = False
        self._source = "profile"
        self._profile: ArtificialHorizon | None = None

        self.enabled = QCheckBox("Use the artificial horizon for this observer")
        self.enabled.toggled.connect(self._toggle_enabled)
        self.points = QPlainTextEdit()
        self.points.setAccessibleName("Horizon points")
        self.points.setPlaceholderText("0, 9\n90, 14\n180, 6\n270, 8")
        self.points.textChanged.connect(self._points_changed)
        self.summary = self._label()
        self.source_note = self._label()
        self.import_error = self._label()

        import_button = QPushButton("Import file…")
        import_button.clicked.connect(self._choose_file)
        paste_button = QPushButton("Paste points")
        paste_button.clicked.connect(self.points.paste)
        use_profile_button = QPushButton("Mark as explicit profile")
        use_profile_button.setToolTip("Use after replacing an imported GNSS estimate with surveyed angles.")
        use_profile_button.clicked.connect(self._mark_explicit)
        self.mark_explicit = use_profile_button

        buttons = QHBoxLayout()
        buttons.addWidget(import_button)
        buttons.addWidget(paste_button)
        buttons.addWidget(use_profile_button)
        buttons.addStretch()

        layout = QVBoxLayout(self)
        layout.addWidget(self.enabled)
        layout.addWidget(self._label(
            "Enter azimuth and elevation in degrees, one pair per line. Azimuth is measured clockwise "
            "from true north. Antrack applies the profile when the antenna and scanning are idle. Predictions use 0° where the "
            "profile is below the geometric horizon."
        ))
        layout.addLayout(buttons)
        layout.addWidget(self.points, 1)
        layout.addWidget(self.summary)
        layout.addWidget(self.source_note)
        layout.addWidget(self.import_error)
        self._update_preview()

    @staticmethod
    def _label(text: str = "") -> QLabel:
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        return label

    def load_settings(self, settings: Mapping[str, Mapping[str, object]]) -> None:
        self._saved = horizon_settings(settings)
        try:
            self._saved_enabled = horizon_enabled(self._saved.get("ENABLED"))
        except HorizonFormatError:
            self._saved_enabled = False
        self._enabled_touched = False
        self._source = str(self._saved.get("SOURCE", "profile")).casefold()
        with QSignalBlocker(self.enabled), QSignalBlocker(self.points):
            self.enabled.setChecked(self._saved_enabled)
            self.points.setPlainText(str(self._saved.get("POINTS", "")))
        self.import_error.clear()
        self.validation_errors()

    @property
    def changes(self) -> dict[FieldKey, str]:
        draft = {}
        if self.enabled.isChecked() != self._saved_enabled or self._repairs_enabled_value():
            draft[(HORIZON_SECTION, "ENABLED")] = "true" if self.enabled.isChecked() else "false"
        points = self.points.toPlainText().strip()
        if points != str(self._saved.get("POINTS", "")).strip():
            draft[(HORIZON_SECTION, "POINTS")] = points
        if self._source != str(self._saved.get("SOURCE", "profile")).casefold():
            draft[(HORIZON_SECTION, "SOURCE")] = self._source
        return draft

    def _repairs_enabled_value(self) -> bool:
        if not self._enabled_touched:
            return False
        try:
            horizon_enabled(self._saved.get("ENABLED"))
        except HorizonFormatError:
            return True
        return False

    def _toggle_enabled(self, _enabled: bool) -> None:
        self._enabled_touched = True
        self.changed.emit()

    def _points_changed(self) -> None:
        self.import_error.clear()
        self.changed.emit()

    def _mark_explicit(self) -> None:
        self._source = "profile"
        self._update_preview()
        self.changed.emit()

    def validation_errors(self) -> dict[FieldKey, str]:
        draft = self.changes
        candidate = {**self._saved, **{key: value for (_section, key), value in draft.items()}}
        errors = validate_settings({HORIZON_SECTION: candidate}, draft)
        self._profile = None
        text = self.points.toPlainText().strip()
        points_key = (HORIZON_SECTION, "POINTS")
        if (text or self.enabled.isChecked()) and points_key not in errors:
            try:
                self._profile = parse_horizon_points(text)
            except HorizonFormatError as exc:
                if self.enabled.isChecked():
                    errors[points_key] = str(exc)
        self._update_preview()
        return errors

    def prepared_changes(self) -> dict[str, dict[str, str]]:
        changes = {key: value for (_section, key), value in self.changes.items()}
        if self._profile is not None and "POINTS" in changes:
            changes["POINTS"] = self._profile.to_text()
        return {HORIZON_SECTION: changes} if changes else {}

    def _choose_file(self) -> None:
        filename, _filter = QFileDialog.getOpenFileName(
            self,
            "Import horizon profile",
            "",
            "Supported files (*.csv *.tsv *.txt *.hzn *.hor *.sig);;Lady Heather signal maps (*.sig);;All files (*)",
        )
        if filename:
            self.import_file(Path(filename))

    def import_file(self, path: Path) -> bool:
        try:
            profile, source = import_horizon_file(path)
        except (OSError, HorizonFormatError) as exc:
            self.import_error.setText(f"Could not import {path.name}. {exc}")
            return False
        self.import_error.clear()
        self._source = source
        self._profile = profile
        with QSignalBlocker(self.points):
            self.points.setPlainText(profile.to_text())
        self._update_preview()
        self.changed.emit()
        return True

    def _update_preview(self) -> None:
        profile = self._profile
        if profile is None:
            self.summary.setText("")
        elif len(profile.points) == 1:
            self.summary.setText(f"Flat profile at {profile.points[0][1]:g}° in every direction.")
        else:
            start, end = profile.largest_gap_bounds
            self.summary.setText(
                f"{len(profile.points):,} points. Widest gap: {profile.largest_gap_deg:.1f}° "
                f"from {start:g}° to {end:g}° clockwise. Gaps are interpolated across."
            )
        from_signals = self._source == "lady_heather"
        self.mark_explicit.setVisible(from_signals)
        self.source_note.setText(
            "Lady Heather estimate from the lowest observed elevation at each azimuth. "
            "The receiver elevation mask and missing observations can bias the estimate. "
            "Review and edit the points before enabling."
            if from_signals else ""
        )
