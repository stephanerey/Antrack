"""GUI-thread actions for the profile's object catalog."""

from __future__ import annotations

from configparser import Error as IniError
from functools import partial
from html import escape
import json

from PyQt5.QtWidgets import QDialog, QMessageBox

from antrack.gui.custom_object_dialog import CustomObjectDialog
from antrack.gui.reference_actions import reference_capture_position
from antrack.gui.target_table import custom_entry
from antrack.tracking.custom_tracking import BUILTINS, CustomTargets
from antrack.utils.settings_loader import SettingsConflictError, resolve_settings_path


def install_custom_objects(view, service):
    snapshot = getattr(view, "_settings_saved", None)
    profile = snapshot.path if snapshot else resolve_settings_path()
    targets = service.custom_targets = CustomTargets(profile, service._sc_repo)
    if targets.load_error:
        view.logger.warning("Cannot open custom objects: %s", targets.load_error)
        view.status_bar.showMessage("Custom objects unavailable. Check the profile catalog.", 12000)
    if hasattr(view, "target_table"):
        view.target_table.custom_requested.connect(partial(manage_custom_object, view))


def _save(view, previous, obj, favorite):
    """Update the sidecar and profile favorites together, compensating if the profile rejects the edit."""
    targets = view.ephem.custom_targets
    store = targets.store
    query = obj.query if obj else previous.query
    records = view.favorites.settings_records()
    before = json.dumps(records, ensure_ascii=False)
    retained = False
    for kind, entries in records.items():
        if obj and favorite and kind == obj.category:
            for record in entries:
                if record[0] == query:
                    record[1] = obj.name
                    retained = True
        else:
            entries[:] = [record for record in entries if record[0] != query]
    if obj and favorite and not retained:
        records.setdefault(obj.category, []).append([query, obj.name])
    updated = json.dumps(records, ensure_ascii=False)
    if obj:
        store.save(obj)
    else:
        store.delete(query)
    if updated != before:
        try:
            view._save_direct_settings({"FAVORITES": {"TARGETS": updated}})
        except (IniError, SettingsConflictError, OSError, RuntimeError, ValueError):
            if previous:
                store.save(previous)
            else:
                store.delete(query)
            raise
        view.favorites.apply_profile_records(updated)
    targets.sync()


def manage_custom_object(view, operation, entry=None):
    if view._target_selection_blocked():
        return
    service = view.ephem.service
    targets = service.custom_targets
    if targets.store is None:
        QMessageBox.warning(view, "Custom objects", targets.load_error)
        return
    previous = targets.get(entry.query) if entry else None
    if operation != "add" and previous is None:
        return
    if operation in ("delete", "edit") and previous.query in BUILTINS:
        return

    if operation == "delete":
        answer = QMessageBox.question(
            view, "Delete object", f"Delete <b>{escape(previous.name)}</b> and remove it from favorites?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        obj, favorite = None, False
    else:
        favorite = operation != "edit" or view.favorites.contains(previous.category, previous.query)
        dialog = CustomObjectDialog(
            view, category=view.target_table.type_combo.currentData(), obj=previous,
            duplicate=operation == "duplicate", favorite=favorite,
            capture=partial(reference_capture_position, view), check=partial(targets.check, service),
            submit_task=view.thread_manager.submit_task,
        )
        try:
            if dialog.exec_() != QDialog.Accepted:
                return
            obj, favorite = dialog.result_object, dialog.add_to_favorites
        finally:
            dialog.deleteLater()
        if operation == "duplicate":
            previous = None

    if view._target_selection_blocked():
        return
    try:
        _save(view, previous, obj, favorite)
    except (IniError, SettingsConflictError, OSError, RuntimeError, ValueError) as exc:
        QMessageBox.warning(view, "Custom objects", f"Unable to save changes.\n\n{exc}")
        return
    active = getattr(view, "_active_catalog_target", None)
    if previous and active and active.query == previous.query:
        # Invalidate queued Qt results even when editing the same stable ID.
        view.ephem.stop_object("primary")
        view._active_catalog_target = None
        view._selected_target_name = ""
        view.target_table.set_active(None)
        view._prime_selected_target_display("", "")
        view.clear_calibration_preview()
        view._clear_spacecraft_target_pose()
    view.multi_cards.invalidate_geometry()
    new_entry = custom_entry(obj) if obj else None
    view.target_table.reload_custom(new_entry)
    if new_entry:
        view._activate_target(new_entry)
    else:
        view.status_bar.showMessage(f"Deleted {previous.name}", 4000)
