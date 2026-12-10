import pytest
from PyQt5.QtCore import QSettings
from PyQt5.QtWidgets import QApplication

from antrack.gui.settings_ui import SettingsDialog
from antrack.tracking.horizon import load_artificial_horizon
from antrack.utils.settings_loader import open_settings_snapshot


@pytest.fixture(scope="module")
def application():
    return QApplication.instance() or QApplication([])


def test_horizon_tab_import_review_save_and_reload(application, tmp_path):
    settings_path = tmp_path / "settings.txt"
    original = "# Station configuration\n[OBSERVER]\nNAME = Test station\n"
    settings_path.write_text(original, encoding="utf-8")
    signal_path = tmp_path / "receiver.sig"
    signal_path.write_text("#az el dBc\n350 08 22.50\n010 14 31.25\n", encoding="utf-8")
    qt_settings = QSettings(str(tmp_path / "preferences.ini"), QSettings.IniFormat)
    dialog = SettingsDialog(open_settings_snapshot(settings_path), qt_settings=qt_settings)
    try:
        page = dialog.horizon_page
        dialog.tabs.setCurrentWidget(page)
        assert not page.enabled.isChecked()
        assert not dialog.apply_button.isEnabled()

        assert page.import_file(signal_path)
        assert not page.enabled.isChecked()
        assert "340.0°" in page.summary.text()
        assert "Lady Heather estimate" in page.source_note.text()
        assert settings_path.read_text(encoding="utf-8") == original

        page.enabled.setChecked(True)
        dialog.apply_button.click()
        assert "Restart required" in dialog.status.text()
        assert settings_path.read_text(encoding="utf-8").startswith(original)
        snapshot = open_settings_snapshot(settings_path)
        assert snapshot.settings["ARTIFICIAL_HORIZON"]["source"] == "lady_heather"
        assert load_artificial_horizon(snapshot.settings).elevation_at(0) == 11
        assert not page.changes
    finally:
        dialog.reject()


def test_invalid_horizon_draft_never_changes_settings(application, tmp_path):
    settings_path = tmp_path / "settings.txt"
    original = "[OBSERVER]\nNAME = Test station\n"
    settings_path.write_text(original, encoding="utf-8")
    qt_settings = QSettings(str(tmp_path / "preferences.ini"), QSettings.IniFormat)
    dialog = SettingsDialog(open_settings_snapshot(settings_path), qt_settings=qt_settings)
    try:
        page = dialog.horizon_page
        dialog.tabs.setCurrentWidget(page)
        page.points.setPlainText("0, 95")
        page.enabled.setChecked(True)

        dialog.apply_button.click()

        assert not dialog.apply_button.isEnabled()
        assert "Elevation must be between" in dialog.status.text()
        assert settings_path.read_text(encoding="utf-8") == original
    finally:
        dialog.reject()
