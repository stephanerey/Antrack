"""Save and delete fixed antenna references in the station profile."""

from configparser import Error as IniError
from html import escape
from math import isfinite
from time import monotonic

from PyQt5.QtWidgets import QInputDialog, QMessageBox

from antrack.utils.settings_loader import SettingsConflictError


_REFERENCE_SLOTS = range(1, 10)
_TITLE = "Save current position"
_DELETE_TITLE = "Delete reference"


def _finite(value: object) -> bool:
    return type(value) in (float, int) and isfinite(value)


def reference_capture_position(view) -> tuple[float, float] | None:
    """Return a fresh corrected antenna measurement from the current connection."""
    controller = getattr(view, "axis_client", None)
    journal = getattr(view, "telemetry", None)
    if (getattr(view, "_replay_display_active", False) or getattr(view, "_user_requested_disconnect", False)
            or controller is None or journal is None or not view.has_connection()
            or getattr(view, "_journal_position_controller", None) is not controller):
        return None

    events = journal.latest_many("antenna", "antenna_connection")
    sample, connection = events.get("antenna"), events.get("antenna_connection")
    if (sample is None or not sample.valid or connection is None or connection.payload.get("state") != "CONNECTED"
            or sample.sequence <= connection.sequence or sample.source != connection.source
            or sample.source != controller.backend_name):
        return None

    timestamp = sample.payload.get("position_sample_monotonic")
    poll_interval = sample.payload.get("position_poll_interval_s")
    max_age = max(2.0, 3.0 * poll_interval) if _finite(poll_interval) else 2.0
    azimuth, elevation = sample.payload.get("az"), sample.payload.get("el")
    if (not _finite(timestamp) or timestamp != sample.measured_monotonic
            or not 0.0 <= monotonic() - timestamp <= max_age
            or not _finite(azimuth) or not _finite(elevation)):
        return None
    return azimuth % 360.0, float(elevation)


def save_current_reference(view) -> None:
    if getattr(view, "_replay_display_active", False):
        QMessageBox.information(view, _TITLE, "Close replay to save a live antenna position.")
        return
    if not view.has_connection():
        QMessageBox.information(view, _TITLE, "Connect the antenna to save its current position.")
        return
    position = reference_capture_position(view)
    if position is None:
        QMessageBox.information(view, _TITLE, "Wait for a fresh antenna position, then try again.")
        return

    azimuth, elevation = position
    name, accepted = QInputDialog.getText(
        view, _TITLE, f"Reference name\nAZ {azimuth:.2f}° · EL {elevation:.2f}°",
    )
    if not accepted:
        return
    name = name.strip()
    if not name:
        QMessageBox.warning(view, _TITLE, "Enter a name for the reference.")
        return

    try:
        # A Settings draft and an external edit can coexist with live references.
        # Reserve a free slot using both the active and on-disk names.
        profiles = (view.settings, view._profile_snapshot().settings)
        names_by_slot = {
            slot: {
                str(profile.get("REFERENCES", {}).get(f"reference_{slot}_name") or "").strip().casefold()
                for profile in profiles
            }
            for slot in _REFERENCE_SLOTS
        }
        if any(name.casefold() in names for names in names_by_slot.values()):
            QMessageBox.warning(view, _TITLE, "A reference with that name already exists.")
            return
        slot = next((index for index, names in names_by_slot.items() if names == {""}), None)
        if slot is None:
            QMessageBox.warning(
                view, _TITLE, "All nine reference slots are in use. Use Delete Reference… to free a slot.",
            )
            return

        selections = view.favorites.settings_records()
        favorites = selections.get("Reference", [])
        if all(query.casefold() != name.casefold() for query, _label in favorites):
            favorites.append([name, name])
        saved = view.settings.get("FAVORITES", {}).get("targets", selections)
        records = {**saved, "Reference": favorites}
        prefix = f"REFERENCE_{slot}"
        view._save_direct_settings({
            "REFERENCES": {
                f"{prefix}_NAME": name,
                f"{prefix}_DESCRIPTION": "",
                f"{prefix}_AZIMUTH": azimuth,
                f"{prefix}_ELEVATION": elevation,
            },
            "FAVORITES": {"TARGETS": records},
        })
    except (IniError, OSError, SettingsConflictError, ValueError) as exc:
        QMessageBox.warning(view, _TITLE, f"Unable to save the reference.\n\n{exc}")
        return

    view._update_fixed_references(view.settings)
    view.status_bar.showMessage(f"Reference saved: {name}", 5000)


def delete_user_reference(view) -> None:
    """Remove a saved reference and its favorite entry in the same profile update."""
    references = dict(view.settings.get("REFERENCES", {}))
    choices = {}
    for slot in _REFERENCE_SLOTS:
        name = str(references.get(f"reference_{slot}_name") or "").strip()
        if name:
            choices[f"{slot} · {name}"] = (slot, name)
    if not choices:
        QMessageBox.information(view, _DELETE_TITLE, "There are no saved references.")
        return

    choice, accepted = QInputDialog.getItem(view, _DELETE_TITLE, "Saved reference", list(choices), 0, False)
    if not accepted:
        return
    slot, name = choices[choice]
    if QMessageBox.question(
        view, _DELETE_TITLE, f"<p>Delete the saved reference <b>{escape(name)}</b>?</p>",
        QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
    ) != QMessageBox.Yes:
        return

    keys = tuple(f"reference_{slot}_{field}" for field in ("name", "description", "azimuth", "elevation"))
    try:
        current = view.settings.get("REFERENCES", {})
        if any(current.get(key) != references.get(key) for key in keys):
            raise SettingsConflictError("This reference changed while the dialog was open. Choose it again.")
        profile = view._profile_snapshot()
        defaults = profile.document.get("default", {}) if profile.document is not None else {}
        # Blank overrides keep inherited reference fields from reappearing after deletion.
        changes = {"REFERENCES": {key: "" if key in defaults or profile.document is None else None for key in keys}}
        favorites = view.settings.get("FAVORITES", {}).get("targets", {})
        entries = favorites.get("Reference", [])
        same_name_saved = any(
            index != slot and str(current.get(f"reference_{index}_name") or "").strip().casefold() == name.casefold()
            for index in _REFERENCE_SLOTS
        )
        if not same_name_saved:
            retained = [entry for entry in entries if entry["query"].casefold() != name.casefold()]
            if len(retained) != len(entries):
                changes["FAVORITES"] = {"TARGETS": {**favorites, "Reference": retained}}
        view._save_direct_settings(changes)
    except (IniError, OSError, SettingsConflictError, ValueError) as exc:
        QMessageBox.warning(view, _DELETE_TITLE, f"Unable to delete the reference.\n\n{exc}")
        return

    view._update_fixed_references(view.settings)
    view.status_bar.showMessage(f"Reference deleted: {name}", 5000)
