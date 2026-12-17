from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QPoint, QSettings, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QCheckBox, QComboBox, QLineEdit, QTableWidget, QWidget

from antrack.core.application_config import APPLICATION_SECTION, load_application_settings
from antrack.core.time_config import TIME_SYNC_SECTION, load_time_settings
from antrack.gui.favorites import FavoriteTargets
from antrack.gui.flyby_precision_ui import FlybyPrecisionPage
from antrack.gui.settings_integration import SettingsUiMixin
from antrack.gui.settings_presentation import PAGES
from antrack.gui.settings_runtime import SettingsRuntimeMixin
from antrack.gui.settings_ui import SettingsDialog
from antrack.gui.time_sync_ui import TimeSyncPage
from antrack.tracking.horizons_precision import FlybyDiagnostics, FlybyTable, ObserverSite, PrecisionSample, PrecisionWindow
from antrack.utils.settings_loader import open_settings_snapshot, save_settings_batch
from antrack.utils.settings_schema import SETTINGS_SCHEMA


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


def test_flyby_settings_page_combines_preloaded_rows_and_configuration(application, config):
    path, qt = config
    start = datetime(2027, 1, 2, 3, 4, tzinfo=UTC)
    end = start + timedelta(seconds=30)
    window = PrecisionWindow("BepiColombo", start, end)
    diagnostics = FlybyDiagnostics(window, ObserverSite(6.1, 46.3, 250), "-121", "loading", None, True, 10, None)
    page = FlybyPrecisionPage(lambda: diagnostics)
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt, flyby_precision=page)

    try:
        dialog.open_page("flyby_precision")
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
        assert dialog._page_id == "flyby_precision"
        assert dialog.findChild(QLineEdit, "setting:SPACECRAFT_PRECISION/TARGET").hasFocus()
        assert page._timer.isActive()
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
        dialog.open_page("time_schedule")
        page.enabled.setChecked(True)
        assert dialog._check_current()
        dialog.apply_button.click()
        assert controller.options.enabled

        dialog.open_page("time_servers", (TIME_SYNC_SECTION, "SERVERS"))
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


def test_application_settings_page_preserves_legacy_values(application, config):
    path, qt = config
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n[TIME_SYNC]\nENABLED = false\nSTART_MINIMIZED = true\nTRAY_ICON = true\n")
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    saved = []
    dialog.file_saved.connect(lambda snapshot, fields: saved.append((snapshot.settings, fields)))
    try:
        dialog.open_page("startup")
        start = dialog.findChild(QCheckBox, "setting:APPLICATION/START_MINIMIZED")
        assert start.isChecked()
        assert dialog.findChild(QCheckBox, "setting:APPLICATION/TRAY_ICON").isChecked()
        assert not dialog.apply_button.isEnabled()

        start.setChecked(False)
        assert dialog._check_current()
        dialog.apply_button.click()
        settings, fields = saved[-1]
        assert fields == {(APPLICATION_SECTION, "START_MINIMIZED")}
        application_settings = load_application_settings(settings)
        assert not application_settings.start_minimized
        assert application_settings.tray_icon
        assert not load_time_settings(settings).options.enabled
        assert "START_MINIMIZED = true" in path.read_text(encoding="utf-8")
        assert dialog.status.text() == "Settings saved."
    finally:
        dialog.close()


def test_settings_stage_validate_write_and_discard(application, config):
    path, qt = config
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    saved = []
    dialog.file_saved.connect(lambda snapshot, keys: saved.append((snapshot, keys)))
    original = path.read_text(encoding="utf-8")

    dialog.open_page("observer")
    latitude = dialog.findChild(QLineEdit, "setting:OBSERVER/LATITUDE")
    latitude.setText("91")
    assert not dialog._check_current()
    assert "LATITUDE" in dialog.status.text()
    latitude.setText("45.125")

    dialog.search.setText("custom")
    dialog.search.returnPressed.emit()
    dialog.findChild(QLineEdit, "setting:VENDOR/CUSTOM").setText("after")
    assert path.read_text(encoding="utf-8") == original
    dialog.apply_button.click()

    assert saved[0][1] == {("OBSERVER", "LATITUDE"), ("VENDOR", "CUSTOM")}
    assert path.read_text(encoding="utf-8") == original.replace("46.3", "45.125").replace("before", "after")
    dialog.findChild(QLineEdit, "setting:VENDOR/CUSTOM").setText("discard this")
    dialog.reject()
    assert not dialog._draft
    assert "discard this" not in path.read_text(encoding="utf-8")


def test_unset_fields_are_found_and_only_edited_fields_are_written(application, config):
    path, qt = config
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    dialog.search.setText("MAX_WORKERS")
    dialog.search.returnPressed.emit()
    workers = dialog.findChild(QLineEdit, "setting:PERFORMANCE/MAX_WORKERS")
    assert not workers.text()
    assert not dialog.apply_button.isEnabled()
    workers.setText("4")
    dialog.search.clear()
    assert dialog._page_id == "diagnostics"
    dialog.apply_button.click()
    assert open_settings_snapshot(path).raw_settings["PERFORMANCE"] == {"MAX_WORKERS": "4"}


def test_scan_settle_timeout_margin_applies_to_the_running_application(application, config):
    path, qt = config

    class Window(QWidget, SettingsUiMixin, SettingsRuntimeMixin):
        def apply_motion_configuration(self, settings, fields, *, allow_tracking_cycle=False):
            return True

        def refresh_motion_configuration(self, fields):
            pass

    window = Window()
    window.settings = {}
    window.setup_settings_runtime()
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    dialog.file_saved.connect(window._on_configuration_saved)
    try:
        dialog.open_page("positioning", ("SCAN", "SETTLE_TIMEOUT_MARGIN_S"))
        margin = dialog.findChild(QLineEdit, "setting:SCAN/SETTLE_TIMEOUT_MARGIN_S")
        margin.setText("-1")
        assert not dialog._check_current()
        margin.setText("42.5")
        assert dialog.apply_button.isEnabled()
        dialog.apply_button.click()

        assert dialog.status.text() == "Settings saved."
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
    dialog.search.setText("powermeter")
    assert dialog.tree.topLevelItemCount() == 0
    dialog.search.clear()
    dialog.open_page("extensions", ("VENDOR", "CUSTOM"))
    dialog.findChild(QLineEdit, "setting:VENDOR/CUSTOM").setText("after")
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
    dialog.open_page("noise_monitor")
    audio = dialog.findChild(QComboBox, "setting:NOISE_MONITOR/AUDIO_DEVICE_ID")
    assert audio.currentData() == "unavailable"
    assert audio.findData("__none__") == -1
    audio.setCurrentIndex(audio.findData("speakers"))
    dialog.findChild(QCheckBox, "setting:NOISE_MONITOR/AUTO_SCALE_Y").setChecked(False)
    minimum = dialog.findChild(QLineEdit, "setting:NOISE_MONITOR/Y_MIN")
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

    dialog.open_page("favorites")
    table = dialog._form_scroll.widget().findChild(QTableWidget)
    assert table.columnCount() == 3
    table.item(0, 2).setText("Voyager II")
    dialog.apply_button.click()
    assert json.loads(qt.value(FavoriteTargets.settings_key)) == {"Spacecraft": [["Voyager 2", "Voyager II"]]}
    assert qt.value("unowned/key") == "preserved"
    assert path.read_bytes() == original


def test_qt_preferences_detect_concurrent_update_to_other_range_bound(application, config):
    path, qt = config
    dialog = SettingsDialog(open_settings_snapshot(path), qt_settings=qt)
    dialog.open_page("noise_monitor")
    dialog.findChild(QLineEdit, "setting:NOISE_MONITOR/Y_MIN").setText("-40")
    other = QSettings(qt.fileName(), QSettings.IniFormat)
    other.setValue("noise_monitor/y_max", -60)
    other.sync()
    dialog.apply_button.click()
    assert "changed outside" in dialog.status.text()
    assert not qt.contains("noise_monitor/y_min")
    assert qt.value("noise_monitor/y_max", type=int) == -60


def test_json_settings_apply_all_pages_in_one_save_and_keep_invalid_draft(application, tmp_path, monkeypatch):
    import antrack.gui.settings_ui as ui

    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1, "observer": {"latitude": 40}}', encoding="utf-8")
    dialog = SettingsDialog(open_settings_snapshot(path))
    original = path.read_bytes()
    saved = []
    actual_save = ui.save_settings_batch

    def wrapped(snapshot, changes):
        saved.append(changes)
        return actual_save(snapshot, changes)

    monkeypatch.setattr(ui, "save_settings_batch", wrapped)
    dialog.open_page("observer")
    dialog.findChild(QLineEdit, "setting:OBSERVER/LATITUDE").setText("91")
    dialog.open_page("noise_monitor")
    dialog.findChild(QCheckBox, "setting:NOISE_MONITOR/AUTO_SCALE_Y").setChecked(False)
    dialog.apply_button.click()
    assert dialog._page_id == "observer"
    assert not saved
    assert path.read_bytes() == original

    dialog.findChild(QLineEdit, "setting:OBSERVER/LATITUDE").setText("47.25")
    dialog.apply_button.click()
    assert len(saved) == 1
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["observer"]["latitude"] == 47.25
    assert document["noise_monitor"]["auto_scale_y"] is False

    dialog._reset_fields((("OBSERVER", "LATITUDE"),))
    dialog.apply_button.click()
    document = json.loads(path.read_text(encoding="utf-8"))
    assert "latitude" not in document.get("observer", {})
    assert document["noise_monitor"]["auto_scale_y"] is False
    dialog.close()


def test_navigation_has_all_schema_keys_and_visiting_pages_has_no_effect(application, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1}', encoding="utf-8")
    dialog = SettingsDialog(open_settings_snapshot(path))
    assert dialog.tree.topLevelItemCount() == 9
    assert {(section, key) for section, specs in SETTINGS_SCHEMA.items() for key in specs} <= set(dialog._fields)
    applied = []
    dialog.file_saved.connect(lambda *arguments: applied.append(arguments))
    for _category, pages in PAGES:
        for page in pages:
            dialog.open_page(page.name)
            assert not dialog.apply_button.isEnabled(), page.name
    assert not applied
    dialog.close()


def test_clicking_a_category_expands_it_and_keeps_the_current_settings_page(application, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1}', encoding="utf-8")
    dialog = SettingsDialog(open_settings_snapshot(path))
    dialog.show()
    application.processEvents()
    tree = dialog.tree
    controller = next(tree.topLevelItem(index) for index in range(tree.topLevelItemCount())
                      if tree.topLevelItem(index).text(0) == "Antenna Controller")
    assert not controller.isExpanded()
    startup_form = dialog._form_scroll.widget()

    row = tree.visualItemRect(controller)
    label = QPoint(row.left() + 25, row.center().y())
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=label)
    assert controller.isExpanded()
    assert dialog._page_id == "startup"
    assert dialog._form_scroll.widget() is startup_form

    QTest.keyClick(tree, Qt.Key_Left)
    assert not controller.isExpanded()
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=label)
    assert controller.isExpanded()
    assert dialog._page_id == "startup"

    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=tree.visualItemRect(controller.child(0)).center())
    assert dialog._page_id == controller.child(0).data(0, Qt.UserRole)
    dialog.close()


def test_profile_update_refreshes_favorites_and_keeps_an_independent_draft(application, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1, "observer": {"latitude": 40}}', encoding="utf-8")
    base = open_settings_snapshot(path)
    dialog = SettingsDialog(base)
    dialog.open_page("observer")
    dialog.findChild(QLineEdit, "setting:OBSERVER/LATITUDE").setText("47.25")
    saved = save_settings_batch(base, {"FAVORITES": {"TARGETS": {"Spacecraft": [["-61", "Juno"]]}}})
    dialog.profile_updated(saved)
    dialog.open_page("favorites")
    table = dialog._form_scroll.widget().findChild(QTableWidget)
    assert table.item(0, 1).text() == "-61"
    assert table.item(0, 2).text() == "Juno"
    dialog.apply_button.click()

    settings = open_settings_snapshot(path).settings
    assert settings["OBSERVER"]["latitude"] == 47.25
    assert settings["FAVORITES"]["targets"]["Spacecraft"][0]["label"] == "Juno"
    dialog.close()
