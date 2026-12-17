from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QPoint, QSettings, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QCheckBox, QComboBox, QInputDialog, QLabel, QLineEdit, QMessageBox, QTableWidget, QWidget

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
        "# station settings\n[OBSERVER]\nLATITUDE = 46.3\nLONGITUDE = 6.1\nALTITUDE = 250\n"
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
    path.write_text('{"schema_version": 1, "default": {"latitude": 40}, '
                    '"observer": {"latitude": 40, "longitude": 0, "altitude": 0}}', encoding="utf-8")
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


def test_external_settings_remain_for_review_after_independent_apply(application, tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1, "antenna": {"az_speed_far_tracking": 500, "el_tracking_error_threshold": 0.05}}', encoding="utf-8")
    baseline = open_settings_snapshot(path)
    dialog = SettingsDialog(baseline, tracking_active=lambda: True)
    dialog.open_page("speeds")
    dialog.findChild(QLineEdit, "setting:ANTENNA/AZ_SPEED_FAR_TRACKING").setText("450")
    save_settings_batch(baseline, {"ANTENNA": {"EL_TRACKING_ERROR_THRESHOLD": 0.03}})
    summaries = []
    decision = "Wait until idle"

    def execute(box):
        if box.windowTitle() == "Review disk changes":
            return QMessageBox.Ok
        summaries.append(box.text())
        return QMessageBox.Cancel

    def clicked(box):
        return box.button(QMessageBox.Cancel) if decision == "Cancel" else next(
            button for button in box.buttons() if button.text() == decision
        )

    monkeypatch.setattr(QMessageBox, "exec", execute)
    monkeypatch.setattr(QMessageBox, "clickedButton", clicked)
    approved = []
    dialog.file_saved.connect(lambda _snapshot, keys: approved.append(keys))
    assert dialog._apply_current()
    assert approved == [frozenset({("ANTENNA", "AZ_SPEED_FAR_TRACKING")})]
    assert open_settings_snapshot(path).settings["ANTENNA"]["el_tracking_error_threshold"] == 0.03
    assert "External changes to review" in dialog.status.text()
    dialog._reload_from_disk()
    decision = "Cancel"
    assert not dialog._apply_current()
    assert "0.05 ° → 0.03 °" in summaries[-1]
    assert len(approved) == 1
    decision = "Apply on next cycle"
    assert dialog._apply_current()
    assert dialog.apply_on_next_cycle
    assert approved[-1] == frozenset({("ANTENNA", "EL_TRACKING_ERROR_THRESHOLD")})


def test_tle_checklist_keeps_defaults_and_custom_values(application, tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1}', encoding="utf-8")
    dialog = SettingsDialog(open_settings_snapshot(path))
    dialog.open_page("tle")
    assert set(dialog._tle_group_values()) == {"STATIONS", "ACTIVE", "AMATEUR", "WEATHER"}
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("cubesat", True))
    dialog._add_tle_group()
    dialog.findChild(QLineEdit, "setting:TLE_GROUPS/CUBESAT").setText("historical value")
    assert dialog._apply_current()
    assert list(open_settings_snapshot(path).document["tle_groups"]) == ["stations", "active", "amateur", "weather", "cubesat"]
    for key in ("STATIONS", "ACTIVE", "AMATEUR", "WEATHER", "CUBESAT"):
        dialog._toggle_tle_group(key, False)
    assert "Keep at least one" in dialog.status.text()
    assert dialog._apply_current()
    assert open_settings_snapshot(path).document["tle_groups"] == {"cubesat": "historical value"}
    dialog._replace_tle_group_draft({})
    assert dialog._apply_current()
    assert set(dialog._tle_group_values()) == {"STATIONS", "ACTIVE", "AMATEUR", "WEATHER"}


@pytest.mark.parametrize("interruption", ["active value", "tracking generation"])
def test_tracking_confirmation_expires_when_its_context_changes(application, tmp_path, monkeypatch, interruption):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1, "antenna": {"el_tracking_error_threshold": 0.05}}', encoding="utf-8")
    snapshot = open_settings_snapshot(path)
    active = {"ANTENNA": {"el_tracking_error_threshold": 0.05}}
    generation = object()
    dialog = SettingsDialog(snapshot, tracking_active=lambda: True, active_settings=lambda: active,
                            tracking_generation=lambda: generation)
    dialog.open_page("speeds")
    dialog.findChild(QLineEdit, "setting:ANTENNA/EL_TRACKING_ERROR_THRESHOLD").setText("0.02")

    def execute(box):
        nonlocal generation
        assert "0.05 ° → 0.02 °" in box.text()
        if interruption == "active value":
            active["ANTENNA"]["el_tracking_error_threshold"] = 0.03
        else:
            generation = object()

    monkeypatch.setattr(QMessageBox, "exec", execute)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda box: next(
        button for button in box.buttons() if button.text() == "Apply on next cycle"
    ))
    assert not dialog._apply_current()
    assert "Active tracking changed" in dialog.status.text()
    assert open_settings_snapshot(path).settings == snapshot.settings


def test_approval_requires_consistent_coupled_bounds(application, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1, "axis_repositioning": {"az_travel_min_deg": 0, "az_travel_max_deg": 350}}',
                    encoding="utf-8")
    approved = open_settings_snapshot(path)
    runtime = SettingsRuntimeMixin()
    runtime._settings_saved = approved
    merged = save_settings_batch(approved, {"AXIS_REPOSITIONING": {"AZ_TRAVEL_MIN_DEG": 20}})
    dialog = SettingsDialog(merged, check_approval=runtime._project_settings_approval)
    dialog.open_page("travel", ("AXIS_REPOSITIONING", "AZ_TRAVEL_MAX_DEG"))
    dialog.findChild(QLineEdit, "setting:AXIS_REPOSITIONING/AZ_TRAVEL_MAX_DEG").setText("370")
    assert not dialog._apply_current()
    assert "Review related settings together" in dialog.status.text()
    assert open_settings_snapshot(path).settings == merged.settings


def test_approved_inherited_value_persists_across_a_favorite_save(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1, "default": {"approach_tracking_degrees": 10}, "antenna": {}}', encoding="utf-8")
    initial = open_settings_snapshot(path)
    runtime = SettingsRuntimeMixin()
    runtime._settings_saved = initial
    external = save_settings_batch(initial, {"DEFAULT": {"APPROACH_TRACKING_DEGREES": 12}})
    runtime._approve_profile_fields(external, {("DEFAULT", "APPROACH_TRACKING_DEGREES"),
                                               ("ANTENNA", "APPROACH_TRACKING_DEGREES")})
    saved = save_settings_batch(external, {"FAVORITES": {"TARGETS": {}}})
    runtime._approve_profile_fields(saved, {("FAVORITES", "TARGETS")})
    assert runtime._settings_saved.settings["ANTENNA"]["approach_tracking_degrees"] == 12
    assert runtime._settings_saved.document["default"]["approach_tracking_degrees"] == 12


def test_speed_ranges_warn_without_changing_the_selected_thresholds(application, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1}', encoding="utf-8")
    dialog = SettingsDialog(open_settings_snapshot(path))
    dialog.open_page("speeds")
    dialog.findChild(QLineEdit, "setting:ANTENNA/AZ_APPROACH_ERROR_THRESHOLD").setText("1")
    dialog.findChild(QLineEdit, "setting:ANTENNA/AZ_CLOSE_ERROR_THRESHOLD").setText("3")
    review = next(label for label in dialog.findChildren(QLabel)
                  if label.accessibleName() == "Effective tracking speed ranges")
    assert "Warning · AZ approach speed is unreachable" in review.text()
    assert "Fine 0.05° < error ≤ 1°" in review.text()
    assert dialog._apply_current()
    saved = open_settings_snapshot(path).settings["ANTENNA"]
    assert (saved["az_approach_error_threshold"], saved["az_close_error_threshold"]) == (1.0, 3.0)
    dialog.findChild(QLineEdit, "setting:ANTENNA/AZ_SPEED_APPROACH_TRACKING").setText(
        dialog.findChild(QLineEdit, "setting:ANTENNA/AZ_SPEED_CLOSE_TRACKING").text()
    )
    assert "Approach unreachable" in dialog._speed_ranges.text()
    assert "Warning" not in dialog._speed_ranges.text()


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
    path.write_text('{"schema_version": 1, "observer": {"latitude": 40, "longitude": 0, "altitude": 0}}',
                    encoding="utf-8")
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
