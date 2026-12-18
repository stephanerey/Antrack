import json
from types import SimpleNamespace

import pytest
from PyQt5.QtWidgets import QApplication, QInputDialog, QMainWindow, QMessageBox

from antrack.core.telemetry import TelemetryJournal
from antrack.gui import reference_actions
from antrack.gui.favorites import FavoriteTargets
from antrack.gui.settings_runtime import SettingsRuntimeMixin
from antrack.utils.settings_loader import open_settings_snapshot, save_settings_batch


class _Station(QMainWindow, SettingsRuntimeMixin):
    def has_connection(self):
        return self.axis_client is not None


@pytest.fixture
def station(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "schema_version": 1,
        "references": {
            "reference_1_name": "Cold sky", "reference_1_azimuth": 10.0, "reference_1_elevation": 5.0,
        },
        "favorites": {"targets": {"Reference": [], "Spacecraft": [["-61", "Juno"]], "Vendor": [["001", "Custom"]]}},
    }), encoding="utf-8")
    profile = open_settings_snapshot(path)
    window = _Station()
    window.settings = profile.settings
    window.setup_settings_runtime(profile)
    window.favorites = FavoriteTargets(settings=window._profile_preferences, parent=window)
    window.status_bar = window.statusBar()
    window.axis_client = SimpleNamespace(backend_name="axis_driver")
    window._journal_position_controller = window.axis_client
    window.telemetry = TelemetryJournal(tmp_path / "journal")
    window.telemetry.publish("antenna_connection", "axis_driver", {"state": "CONNECTED"})
    window.telemetry.publish("antenna", "axis_driver", {
        "az": -25.75, "el": 30.5, "az_uncorrected": -20.0, "el_uncorrected": 29.5,
        "position_sample_monotonic": 100.0, "position_poll_interval_s": 0.2,
    }, measured_monotonic=100.0)
    window.updated_references = []
    window.multi_cards = SimpleNamespace(update_references=window.updated_references.append)
    monkeypatch.setattr(reference_actions, "monotonic", lambda: 100.2)
    try:
        yield window, path
    finally:
        window.close_settings_runtime()
        window.telemetry.close()
        window.close()
        app.processEvents()


def test_save_position_adds_a_visible_reference_to_existing_favorite_profile(station, monkeypatch):
    window, path = station

    def enter_name(_parent, _title, label):
        assert "AZ 334.25° · EL 30.50°" in label
        window.telemetry.publish("antenna", "axis_driver", {
            "az": 60.0, "el": 10.0, "position_sample_monotonic": 100.1, "position_poll_interval_s": 0.2,
        }, measured_monotonic=100.1)
        return "  Hot sky  ", True

    monkeypatch.setattr(QInputDialog, "getText", enter_name)
    reference_actions.save_current_reference(window)

    settings = open_settings_snapshot(path).settings
    assert settings["REFERENCES"]["reference_1_name"] == "Cold sky"
    assert settings["REFERENCES"]["reference_2_name"] == "Hot sky"
    assert settings["REFERENCES"]["reference_2_azimuth"] == pytest.approx(334.25)
    assert settings["REFERENCES"]["reference_2_elevation"] == pytest.approx(30.5)
    assert settings["FAVORITES"]["targets"] == {
        "Reference": [{"query": "Hot sky", "label": "Hot sky"}],
        "Spacecraft": [{"query": "-61", "label": "Juno"}],
        "Vendor": [{"query": "001", "label": "Custom"}],
    }
    assert window.favorites.contains("Reference", "Hot sky")
    assert window.updated_references[-1]["hot sky"]["azimuth"] == pytest.approx(334.25)


@pytest.mark.parametrize("name,accepted,message", [
    ("Cold Sky", True, "already exists"), (" ", True, "Enter a name"), ("", False, ""),
])
def test_save_position_preserves_profile_when_name_is_rejected(station, monkeypatch, name, accepted, message):
    window, path = station
    original = path.read_bytes()
    warnings = []
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: (name, accepted))
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, body: warnings.append(body))
    reference_actions.save_current_reference(window)
    assert path.read_bytes() == original
    assert bool(warnings) == bool(message)
    if message:
        assert message in warnings[0]


def test_save_does_not_overwrite_any_of_the_nine_used_slots(station, monkeypatch):
    window, path = station
    # Existing favorites may hide valid references, including ones added externally.
    references = {}
    for slot in range(2, 10):
        references.update({
            f"REFERENCE_{slot}_NAME": f"Existing {slot}",
            f"REFERENCE_{slot}_AZIMUTH": 10.0,
            f"REFERENCE_{slot}_ELEVATION": 5.0,
        })
    save_settings_batch(open_settings_snapshot(path), {"REFERENCES": references})
    original = path.read_bytes()
    warnings = []
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("New reference", True))
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, body: warnings.append(body))
    reference_actions.save_current_reference(window)
    assert path.read_bytes() == original
    assert "All nine reference slots are in use" in warnings[0]


@pytest.mark.parametrize("unavailable", ["stale", "replay", "new controller", "disconnected"])
def test_unavailable_feedback_cannot_be_saved_as_a_reference(station, monkeypatch, unavailable):
    window, path = station
    original = path.read_bytes()
    if unavailable == "stale":
        monkeypatch.setattr(reference_actions, "monotonic", lambda: 102.5)
    elif unavailable == "replay":
        window._replay_display_active = True
    elif unavailable == "new controller":
        window.axis_client = SimpleNamespace(backend_name="axis_driver")
    else:
        window.axis_client = None
    notices = []
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, body: notices.append(body))
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: pytest.fail("Unavailable position opened the name dialog"))
    reference_actions.save_current_reference(window)
    assert len(notices) == 1
    assert path.read_bytes() == original


@pytest.mark.parametrize("is_favorite", [False, True])
def test_delete_removes_saved_reference_and_preserves_other_settings(station, monkeypatch, is_favorite):
    window, path = station
    window.axis_client = None
    records = window.settings["FAVORITES"]["targets"]
    cold = {"query": "Cold Sky", "label": "Cold sky"}
    warm = {"query": "Warm sky", "label": "Warm sky"}
    window._save_direct_settings({
        "REFERENCES": {"reference_1_description": "Calibration", "reference_2_name": "Warm sky",
                       "reference_2_azimuth": 45.0, "reference_2_elevation": 25.0},
        "FAVORITES": {"targets": {**records, "Reference": [cold, warm] if is_favorite else [warm]}},
    })

    def choose(_parent, _title, _label, items, *_options):
        assert items == ["1 · Cold sky", "2 · Warm sky"]
        return items[0], True

    def confirm(*_):
        save_settings_batch(open_settings_snapshot(path), {"EXTENSION": {"another_edit": "Keep"}})
        return QMessageBox.Yes

    monkeypatch.setattr(QInputDialog, "getItem", choose)
    monkeypatch.setattr(QMessageBox, "question", confirm)
    reference_actions.delete_user_reference(window)

    settings = open_settings_snapshot(path).settings
    assert settings["REFERENCES"] == {
        "reference_2_name": "Warm sky", "reference_2_azimuth": 45.0, "reference_2_elevation": 25.0,
    }
    assert settings["FAVORITES"]["targets"] == {**records, "Reference": [warm]}
    assert settings["EXTENSION"] == {"another_edit": "Keep"}
    assert not window.favorites.contains("Reference", "Cold sky")
    assert window.favorites.contains("Reference", "Warm sky")
    assert set(window.updated_references[-1]) == {"warm sky"}


@pytest.mark.parametrize("select", [False, True])
def test_delete_cancellation_keeps_the_profile_unchanged(station, monkeypatch, select):
    window, path = station
    original = path.read_bytes()
    monkeypatch.setattr(QInputDialog, "getItem", lambda *_: ("1 · Cold sky", select))
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)

    reference_actions.delete_user_reference(window)

    assert path.read_bytes() == original
    assert not window.updated_references


def test_delete_preserves_selected_slot_if_it_changes_on_disk_during_confirmation(station, monkeypatch):
    window, path = station
    warnings = []

    def confirm(*_):
        save_settings_batch(open_settings_snapshot(path), {"REFERENCES": {"reference_1_name": "Replacement"}})
        return QMessageBox.Yes

    monkeypatch.setattr(QInputDialog, "getItem", lambda *_: ("1 · Cold sky", True))
    monkeypatch.setattr(QMessageBox, "question", confirm)
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, body: warnings.append(body))

    reference_actions.delete_user_reference(window)

    assert "changed" in warnings[0].casefold()
    assert open_settings_snapshot(path).settings["REFERENCES"]["reference_1_name"] == "Replacement"
    assert not window.updated_references


def test_delete_does_not_reveal_a_reference_inherited_from_defaults(station, monkeypatch):
    window, path = station
    window._save_direct_settings({"DEFAULT": {"reference_1_name": "Inherited sky", "reference_1_azimuth": 30.0}})
    monkeypatch.setattr(QInputDialog, "getItem", lambda *_: ("1 · Cold sky", True))
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)

    reference_actions.delete_user_reference(window)

    snapshot = open_settings_snapshot(path)
    assert snapshot.document["default"]["reference_1_name"] == "Inherited sky"
    assert snapshot.settings["REFERENCES"]["reference_1_name"] == ""
    assert "reference_1_elevation" not in snapshot.settings["REFERENCES"]
    assert window.updated_references[-1] == {}
