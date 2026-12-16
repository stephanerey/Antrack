from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QSettings, Qt
from PyQt5.QtWidgets import QApplication, QCheckBox, QComboBox, QLineEdit, QTableWidget

from antrack.core.application_config import APPLICATION_SECTION, load_application_settings
from antrack.core.time_config import TIME_SYNC_SECTION, load_time_settings
from antrack.gui.favorites import FavoriteTargets
from antrack.gui.flyby_precision_ui import FlybyPrecisionPage
from antrack.gui.settings_integration import SettingsUiMixin
from antrack.gui.settings_ui import SettingsDialog
from antrack.gui.time_sync_ui import TimeSyncPage
from antrack.tracking.horizons_precision import FlybyDiagnostics, FlybyTable, ObserverSite, PrecisionSample, PrecisionWindow
from antrack.utils.settings_loader import open_settings_snapshot


@pytest.fixture
def application(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "settings.txt"
    path.write_text(
        "# station settings\n[OBSERVER]\nLATITUDE = 46.3\nLONGITUDE = 6.1\n"
        "[AXIS_DRIVER]\nCOMPORT = COM4\n[Vendor]\nCustom = before\n",
        encoding="utf-8",
    )
    return path, QSettings(str(tmp_path / "prefs.ini"), QSettings.IniFormat)


def _select(page, section):
    page.sections.setCurrentItem(page.sections.findItems(section, Qt.MatchExactly)[0])


def test_flyby_settings_tab_shows_preloaded_rows_and_links_to_configuration(application, config):
    path, qt = config
    start = datetime(2027, 1, 2, 3, 4, tzinfo=UTC)
    end = start + timedelta(seconds=30)
    window = PrecisionWindow("BepiColombo", start, end)
    diagnostics = FlybyDiagnostics(window, ObserverSite(6.1, 46.3, 250), "-121", "loading", None, True, 10, None)
    page = FlybyPrecisionPage(lambda: diagnostics)
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt, flyby_precision=page)

    try:
        dialog.tabs.setCurrentWidget(page)
        dialog.show()
        application.processEvents()
        assert "Loading" in page.status.text()
        assert page.model.rowCount() == 0
        assert not dialog.apply_button.isEnabled()
        assert page._timer.isActive()

        times = (start, start + timedelta(seconds=10), end)
        sample = PrecisionSample(1.5, -15.0, 182.25, 35.5, 0.0004, -2.5)
        table = FlybyTable("Local cache", times, (sample,) * 3, 1, 20.0)
        diagnostics = replace(diagnostics, table=table, state="partial", loading=False)
        page._refresh()
        assert "Partial coverage" in page.status.text()
        assert "3 · 10 s" in page.statistics.text()
        assert "1 gap" in page.statistics.text()
        assert page.source.text() == "Local cache"
        assert page.model.rowCount() == 3
        assert page.model.index(1, 0).data() == "2027-01-02 03:04:10"
        assert page.model.index(0, 1).data() == "182.2500"
        assert page.model.index(0, 6).data() == "-2.500000"

        page.configure_requested.emit()
        application.processEvents()
        assert dialog.tabs.currentWidget() is dialog.file_page
        assert dialog.file_page.show_unset.isChecked()
        assert dialog.file_page.sections.currentItem().text() == "SPACECRAFT_PRECISION"
        assert not page._timer.isActive()
    finally:
        dialog.close()


def test_time_sync_can_disable_the_last_server_and_save_without_restart(application, config):
    path, qt = config
    controller = SimpleNamespace(
        options=load_time_settings({}).options,
        busy=False, latest=None, latest_sample=None, latest_correction=None, next_run_monotonic=None,
    )
    page = TimeSyncPage(controller, None, listener_status=lambda: "Disabled")
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt, time_sync=page)
    previews, saves = [], []
    page.enabled_preview.connect(previews.append)

    def apply_time(snapshot, fields):
        saves.append(fields)
        controller.options = load_time_settings(snapshot.settings).options

    dialog.file_saved.connect(apply_time)
    try:
        dialog.tabs.setCurrentWidget(page)
        page.enabled.setChecked(True)
        assert dialog._check_current()
        dialog.apply_button.click()
        assert controller.options.enabled

        page.servers.item(0, 0).setCheckState(Qt.Unchecked)
        assert not page.enabled.isChecked()
        assert previews == [True, False]
        assert dialog._check_current()
        dialog.apply_button.click()
        assert not controller.options.enabled
        assert not controller.options.servers[0].enabled
        assert (TIME_SYNC_SECTION, "ENABLED") in saves[-1]
        assert "Restart required" not in dialog.status.text()
    finally:
        dialog.close()


def test_application_settings_tab_preserves_legacy_values_and_saves_separately(application, config):
    path, qt = config
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n[TIME_SYNC]\nENABLED = false\nSTART_MINIMIZED = true\nTRAY_ICON = true\n")
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    saved = []
    dialog.file_saved.connect(lambda snapshot, fields: saved.append((snapshot.settings, fields)))
    try:
        page = dialog.application_page
        dialog.tabs.setCurrentWidget(page)
        assert dialog.tabs.tabText(dialog.tabs.currentIndex()) == "Application"
        assert page._checks["START_MINIMIZED"].isChecked()
        assert page._checks["TRAY_ICON"].isChecked()
        assert not page.changes

        page._checks["START_MINIMIZED"].setChecked(False)
        assert dialog._check_current()
        dialog.apply_button.click()
        settings, fields = saved[-1]
        assert fields == {(APPLICATION_SECTION, "START_MINIMIZED")}
        application_settings = load_application_settings(settings)
        assert not application_settings.start_minimized
        assert application_settings.tray_icon
        assert not load_time_settings(settings).options.enabled
        assert "START_MINIMIZED = true" in path.read_text(encoding="utf-8")
        assert "Restart required" in dialog.status.text()
    finally:
        dialog.close()


def test_settings_stage_validate_write_and_discard(application, config):
    path, qt = config
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    saved = []
    dialog.file_saved.connect(lambda snapshot, keys: saved.append((snapshot, keys)))
    original = path.read_text(encoding="utf-8")

    _select(dialog.file_page, "OBSERVER")
    latitude = dialog.findChild(QLineEdit, "setting:OBSERVER/LATITUDE")
    latitude.setText("91")
    assert not dialog._check_current()
    assert not dialog.apply_button.isEnabled()
    assert "LATITUDE" in dialog.status.text()
    latitude.setText("45.125")

    dialog.file_page.search.setText("custom")
    dialog.findChild(QLineEdit, "setting:Vendor/Custom").setText("after")
    assert path.read_text(encoding="utf-8") == original
    dialog.apply_button.click()

    assert saved[0][1] == {("OBSERVER", "LATITUDE"), ("VENDOR", "CUSTOM")}
    assert path.read_text(encoding="utf-8") == original.replace("46.3", "45.125").replace("before", "after")
    dialog.findChild(QLineEdit, "setting:Vendor/Custom").setText("discard this")
    dialog.reject()
    assert not dialog.file_page.changes
    assert "discard this" not in path.read_text(encoding="utf-8")


def test_unset_fields_only_appear_on_request_and_only_edited_fields_are_written(application, config):
    path, qt = config
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    assert not dialog.file_page.sections.findItems("PERFORMANCE", Qt.MatchExactly)
    dialog.file_page.show_unset.setChecked(True)
    _select(dialog.file_page, "PERFORMANCE")
    workers = dialog.findChild(QLineEdit, "setting:PERFORMANCE/MAX_WORKERS")
    assert not workers.text()
    assert not dialog.apply_button.isEnabled()
    workers.setText("4")
    dialog.file_page.show_unset.setChecked(False)
    assert dialog.file_page.sections.currentItem().text() == "PERFORMANCE"
    dialog.apply_button.click()
    assert open_settings_snapshot(path).raw_settings["PERFORMANCE"] == {"MAX_WORKERS": "4"}


def test_scan_settle_timeout_margin_applies_to_the_running_application(application, config):
    path, qt = config
    window = SettingsUiMixin()
    window.settings = {}
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    dialog.file_saved.connect(window._on_configuration_saved)
    try:
        dialog.file_page.show_unset.setChecked(True)
        _select(dialog.file_page, "SCAN")
        margin = dialog.findChild(QLineEdit, "setting:SCAN/SETTLE_TIMEOUT_MARGIN_S")
        margin.setText("-1")
        assert not dialog._check_current()
        assert not dialog.apply_button.isEnabled()
        margin.setText("42.5")
        assert dialog.apply_button.isEnabled()
        dialog.apply_button.click()

        assert dialog.status.text() == "Configuration saved."
        assert open_settings_snapshot(path).settings["SCAN"]["settle_timeout_margin_s"] == 42.5
        assert window.settings == {"SCAN": {"settle_timeout_margin_s": 42.5}}
    finally:
        dialog.close()


def test_legacy_powermeter_section_is_hidden_and_preserved_on_unrelated_save(application, config):
    path, qt = config
    legacy = b"\n[Powermeter]\n# Original serial device\nCOMPORT = COM11\nVENDOR_ENCODING = as configured\n"
    original = path.read_bytes() + legacy
    path.write_bytes(original)
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    dialog.file_page.show_unset.setChecked(True)
    dialog.file_page.search.setText("powermeter")
    assert dialog.file_page.sections.count() == 0
    dialog.file_page.search.clear()
    _select(dialog.file_page, "Vendor")
    dialog.findChild(QLineEdit, "setting:Vendor/Custom").setText("after")
    dialog.apply_button.click()

    assert path.read_bytes() == original.replace(b"Custom = before", b"Custom = after")


def test_qt_preferences_use_existing_keys_and_validate_coupled_ranges(application, config):
    path, qt = config
    original = path.read_bytes()
    qt.setValue("unowned/key", "preserved")
    qt.setValue("noise_monitor/audio_device_id", "unavailable")
    qt.setValue("noise_monitor/audio_device_label", "Old output")
    qt.sync()
    dialog = SettingsDialog(
        open_settings_snapshot(path), qt_settings=qt, audio_outputs=(("speakers", "Speakers"),),
        qt_defaults={FavoriteTargets.settings_key: {"Spacecraft": [["Voyager 2", "Voyager 2"]]}},
    )
    saved = []
    dialog.preferences_saved.connect(saved.append)
    dialog.tabs.setCurrentIndex(1)
    _select(dialog.preferences_page, "Noise Monitor")
    audio = dialog.findChild(QComboBox, "setting:Noise Monitor/noise_monitor/audio_device_id")
    assert audio.currentData() == "unavailable"
    assert audio.findData("__none__") == -1
    audio.setCurrentIndex(audio.findData("speakers"))
    dialog.findChild(QCheckBox, "setting:Noise Monitor/noise_monitor/auto_scale_y").setChecked(False)
    minimum = dialog.findChild(QLineEdit, "setting:Noise Monitor/noise_monitor/y_min")
    minimum.setText("-10")
    assert not dialog._check_current()
    assert "minimum must be less" in dialog.status.text()
    minimum.setText("-140.5")
    dialog.apply_button.click()
    assert saved[-1] == {
        "noise_monitor/audio_device_id": "speakers",
        "noise_monitor/audio_device_label": "Speakers",
        "noise_monitor/auto_scale_y": False,
        "noise_monitor/y_min": -140.5,
    }

    _select(dialog.preferences_page, "Favorites")
    table = dialog.findChild(QTableWidget)
    assert table.columnCount() == 3
    table.item(0, 2).setText("Voyager II")
    dialog.apply_button.click()
    assert json.loads(qt.value(FavoriteTargets.settings_key)) == {"Spacecraft": [["Voyager 2", "Voyager II"]]}
    assert qt.value("unowned/key") == "preserved"
    assert path.read_bytes() == original


def test_qt_preferences_detect_concurrent_update_to_other_range_bound(application, config):
    path, qt = config
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    dialog.tabs.setCurrentIndex(1)
    _select(dialog.preferences_page, "Noise Monitor")
    dialog.findChild(QLineEdit, "setting:Noise Monitor/noise_monitor/y_min").setText("-40")
    other = QSettings(qt.fileName(), QSettings.IniFormat)
    other.setValue("noise_monitor/y_max", -60)
    other.sync()
    dialog.apply_button.click()
    assert "changed outside" in dialog.status.text()
    assert not qt.contains("noise_monitor/y_min")
    assert qt.value("noise_monitor/y_max", type=int) == -60
