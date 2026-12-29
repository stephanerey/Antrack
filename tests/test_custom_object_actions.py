"""Exercise object edits across the native dialog, catalog, profile and selection."""

from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QMessageBox, QStatusBar, QWidget

from antrack.gui.custom_object_actions import install_custom_objects, manage_custom_object
from antrack.gui.custom_object_dialog import CustomObjectDialog
from antrack.gui.ephemeris_qt import EphemerisQtAdapter
from antrack.gui.favorites import FavoriteTargets
from antrack.gui.settings_runtime import SettingsRuntimeMixin
from antrack.gui.target_table import TargetTable, custom_entry
from antrack.gui.tracking_ui import TrackingUiMixin
from antrack.tracking.custom_objects import CustomObjectStore
from antrack.tracking.custom_tracking import TIANWEN
from antrack.tracking.ephemeris_service import SimpleSignal
from antrack.utils.settings_loader import open_settings_snapshot


def _submit(fn, *args):
    task = Future()
    task.set_result(fn(*args))
    return task


class _View(QWidget, SettingsRuntimeMixin, TrackingUiMixin):
    def __init__(self, path):
        super().__init__()
        snapshot = open_settings_snapshot(path)
        self.settings = snapshot.settings
        self.setup_settings_runtime(snapshot)
        self.status_bar = QStatusBar(self)
        self.favorites = FavoriteTargets(self._profile_preferences, parent=self)
        self.multi_cards = Mock()
        self._motion_controller_running = Mock(return_value=False)
        self._prime_selected_target_display = Mock()
        self.clear_calibration_preview = Mock()
        self.thread_manager = SimpleNamespace(submit_task=_submit)
        service = SimpleNamespace(
            _sc_repo=Mock(), pose_updated=SimpleSignal(), data_status=lambda *_: {},
            star_catalog_entries=lambda: [("HIP 11767", "Polaris")],
            sc_groups=lambda: ["Active", "Archived"], sc_list_spacecrafts=lambda _: [],
            start_object=Mock(), stop_object=Mock(),
        )
        self.ephem = EphemerisQtAdapter(service, parent=self)
        self.target_table = TargetTable(submit_task=_submit, format_time=str, parent=self)
        install_custom_objects(self, service)
        self.target_table.bind_favorites(self.favorites)
        self.target_table.bind_ephemeris(self.ephem)
        self.target_table._finish_catalog()


@pytest.fixture
def view(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "station.json"
    path.write_text('{"schema_version": 1}', encoding="utf-8")
    window = _View(path)
    window.warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _, title, text: window.warnings.append(text))
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    yield window
    window.target_table.close_browser()
    window.close_settings_runtime()
    window.close()
    window.deleteLater()
    app.processEvents()


def _add(view, monkeypatch):
    def submit(dialog):
        dialog.name_edit.setText("My source")
        dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("radec"))
        dialog.ra_edit.setText("13:17:25.0")
        dialog.dec_edit.setText("+27:53:57.7")
        dialog.save_button.click()
        return dialog.result()

    monkeypatch.setattr(CustomObjectDialog, "exec_", submit)
    view.target_table.add_object.click()
    view.target_table._finish_catalog()
    assert not view.warnings
    return view._active_catalog_target


def test_add_rename_move_and_delete_active_target(view, monkeypatch):
    table = view.target_table
    table.user_only.setChecked(True)
    assert table.model.rows == []
    entry = _add(view, monkeypatch)
    assert table.model.rows == [entry] and entry.availability == "User defined"
    assert table.model.index(0, 0).data(Qt.CheckStateRole) == Qt.Checked
    assert view.favorites.contains("Solar System", entry.query)
    view.ephem.start_object.assert_called_once_with("primary", "Solar System", entry.query, interval=0.1)

    def move(dialog):
        dialog.name_edit.setText("Étoile test")
        dialog.category_combo.setCurrentIndex(dialog.category_combo.findData("Star"))
        dialog.save_button.click()
        return dialog.result()

    monkeypatch.setattr(CustomObjectDialog, "exec_", move)
    table.custom_requested.emit("edit", entry)
    table._finish_catalog()
    assert not view.warnings
    moved = view._active_catalog_target
    assert (moved.query, moved.name, moved.object_type) == (entry.query, "Étoile test", "Star")
    assert table.model.rows == [moved] and table.type_combo.currentData() == "Star"
    assert table.entry_for("Star", entry.query) == moved
    assert not view.favorites.contains("Solar System", entry.query)
    assert view.favorites.contains("Star", entry.query)
    view.ephem.stop_object.assert_called_once_with("primary")
    view.ephem.start_object.assert_called_with("primary", "Star", entry.query, interval=0.1)
    profile = open_settings_snapshot(view._settings_saved.path)
    assert {"query": entry.query, "label": moved.name} in profile.settings["FAVORITES"]["targets"]["Star"]
    store = view.ephem.custom_targets.store
    assert CustomObjectStore(store.path).get(entry.query).name == moved.name

    table.custom_requested.emit("delete", moved)
    table._finish_catalog()
    assert not view.warnings and table.model.rows == []
    assert view._active_catalog_target is None and not view._selected_target_name
    assert view.ephem.stop_object.call_count == 2
    assert not view.favorites.contains("Star", entry.query)
    assert CustomObjectStore(store.path).all() == ()
    profile = open_settings_snapshot(profile.path)
    assert not any(row["query"] == entry.query for row in profile.settings["FAVORITES"]["targets"]["Star"])


def test_duplicate_builtin_preserves_original_and_allows_unfavorited_copy(view, monkeypatch):
    def duplicate(dialog):
        dialog.favorite_box.setChecked(False)
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(CustomObjectDialog, "exec_", duplicate)
    original = custom_entry(TIANWEN)
    table = view.target_table
    table.custom_requested.emit("duplicate", original)
    table._finish_catalog()
    assert not view.warnings
    copy = view._active_catalog_target
    assert copy.query != original.query and copy.availability == "User defined"
    assert original in table.model.rows and copy in table.model.rows
    assert not view.favorites.contains(copy.object_type, copy.query)
    targets = view.ephem.custom_targets
    saved = targets.get(copy.query)
    assert saved.approximate and saved.expires_utc == TIANWEN.expires_utc
    aliases = view.ephem._sc_repo.horizons.set_user_targets.call_args.args[0]
    assert aliases[original.query] == aliases[copy.query] == "469219;"
    manage_custom_object(view, "delete", original)
    assert targets.get(original.query) == TIANWEN
    assert targets.store.all() == (saved,)


def test_rejected_profile_save_rolls_back_deletion_before_changing_selection(view, monkeypatch):
    entry = _add(view, monkeypatch)
    store = view.ephem.custom_targets.store
    before = store.get(entry.query)
    monkeypatch.setattr(view, "_save_direct_settings", Mock(side_effect=OSError("read only")))
    manage_custom_object(view, "delete", entry)
    assert len(view.warnings) == 1 and "read only" in view.warnings[0]
    assert store.get(entry.query) == CustomObjectStore(store.path).get(entry.query) == before
    assert view.favorites.contains(entry.object_type, entry.query)
    assert view._active_catalog_target == entry
    view.ephem.stop_object.assert_not_called()


def test_movement_starting_during_editor_prevents_apply(view, monkeypatch):
    def start_motion(dialog):
        dialog.name_edit.setText("Late edit")
        dialog.accept()
        view._motion_controller_running.return_value = True
        return dialog.result()

    entry = _add(view, monkeypatch)
    monkeypatch.setattr(CustomObjectDialog, "exec_", start_motion)
    manage_custom_object(view, "edit", entry)
    assert view.ephem.custom_targets.get(entry.query).name == entry.name
    assert view._active_catalog_target == entry
    view.ephem.stop_object.assert_not_called()
