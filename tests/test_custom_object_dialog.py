from concurrent.futures import Future, ThreadPoolExecutor
from threading import get_ident

import pytest
from PyQt5.QtCore import QDateTime, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog

from antrack.gui.custom_object_dialog import CustomObjectDialog
from antrack.gui.target_categories import TARGET_CATEGORIES
from antrack.tracking.custom_objects import CustomObject


@pytest.fixture
def editor(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    dialogs = []

    def create(category="Spacecraft", **kwargs):
        dialog = CustomObjectDialog(None, category=category, **kwargs)
        dialogs.append(dialog)
        dialog.show()
        app.processEvents()
        return dialog

    yield create
    for dialog in dialogs:
        dialog.close()
        dialog.deleteLater()
    app.processEvents()


def test_invalid_coordinates_and_valid_signed_declination(editor):
    dialog = editor(favorite=False)
    assert [dialog.category_combo.itemData(i) for i in range(5)] == [kind for kind, _ in TARGET_CATEGORIES]
    dialog.name_edit.setText("Test source")
    dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("radec"))
    dialog.ra_edit.setText("24:05:00.0")
    dialog.dec_edit.setText("-00:30:00.0")
    dialog.save_button.click()
    assert dialog.result_object is None and dialog.status.text()
    dialog.ra_edit.setText("12:30:00.0")
    dialog.save_button.click()
    assert dialog.result() == QDialog.Accepted
    obj = dialog.result_object
    assert (obj.source, obj.category, obj.ra_hours, obj.dec_deg) == ("radec", "Spacecraft", 12.5, -0.5)
    assert not dialog.add_to_favorites


def test_rename_and_duplicate_preserve_coordinates_and_validity(editor):
    obj = CustomObject("Sky", "Radio Source", "radec", ra_hours=2.123456789, dec_deg=-0.00000032,
                       description="Test", expires_utc="2027-03-31T23:59:59Z")
    dialog = editor(obj=obj)
    dialog.name_edit.setText("Renamed")
    dialog.accept()
    edited = dialog.result_object
    assert edited.uid == obj.uid and edited.created_utc == obj.created_utc
    assert edited.name == "Renamed" and edited.description == obj.description
    assert (edited.ra_hours, edited.dec_deg, edited.expires_utc) == (obj.ra_hours, obj.dec_deg, obj.expires_utc)
    copy = editor(obj=edited, duplicate=True)
    copy.accept()
    assert copy.result_object.uid != edited.uid and copy.result_object.name != edited.name
    assert copy.result_object.ra_hours == obj.ra_hours and copy.result_object.dec_deg == obj.dec_deg


def test_capture_and_manual_position(editor):
    positions = iter((None, (123.456789, 23.45)))
    dialog = editor(category="Star", capture=lambda: next(positions))
    dialog.name_edit.setText("Reference")
    dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("azel"))
    dialog.capture_button.click()
    assert dialog.status.text() and not dialog.az_edit.text()
    dialog.capture_button.click()
    assert dialog.az_edit.text() and dialog.el_edit.text()
    dialog.el_edit.setText("12:15:00.0")
    dialog.save_button.click()
    assert dialog.result_object.az_deg == 123.456789
    assert dialog.result_object.el_deg == 12.25


def test_check_runs_off_gui_thread_and_only_displays_current_result(editor):
    main_thread = get_ident()

    def check(obj):
        assert get_ident() != main_thread
        assert obj.target_id == "469219;"
        return "Kamoʻoalewa"

    with ThreadPoolExecutor(max_workers=1) as pool:
        dialog = editor(check=check, submit_task=pool.submit)
        dialog.horizons_edit.setText("469219;")
        dialog.check_button.click()
        for _ in range(50):
            QTest.qWait(10)
            if dialog.check_button.isEnabled():
                break
        assert dialog.status.text() == "Kamoʻoalewa"
        dialog.horizons_edit.setText("-31")
        assert not dialog.status.text()
        dialog.name_edit.setText("Voyager")
        dialog.approximate_box.setChecked(True)
        dialog.expiry_box.setChecked(True)
        dialog.expiry_edit.setDateTime(QDateTime.fromString("2027-01-02T03:04:05Z", Qt.ISODate))
        dialog.save_button.click()
        assert dialog.result_object.approximate and dialog.result_object.expires_utc == "2027-01-02T03:04:05Z"


def test_changing_source_discards_stale_results_and_unrelated_fields(editor):
    pending = Future()
    dialog = editor(check=str, submit_task=lambda *_: pending)
    dialog.name_edit.setText("ISS")
    dialog.horizons_edit.setText("-31")
    dialog.approximate_box.setChecked(True)
    dialog.check_button.click()
    dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("norad"))
    dialog.norad_edit.setText("25544")
    pending.set_result("Voyager")
    dialog._finish_check()
    assert "Voyager" not in dialog.status.text()
    dialog.save_button.click()
    obj = dialog.result_object
    assert (obj.source, obj.target_id, obj.approximate) == ("norad", "25544", False)


def test_csv_must_pass_async_validation_before_acceptance(editor, tmp_path):
    submitted = []

    def submit(check, obj):
        future = Future()
        submitted.append((future, obj))
        return future

    dialog = editor(check=str, submit_task=submit)
    dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("csv"))
    dialog.name_edit.setText("Probe")
    dialog.csv_path.setText(str(tmp_path / "test.csv"))
    dialog.save_button.click()
    assert not dialog.save_button.isEnabled() and dialog.result_object is None
    submitted[0][0].set_exception(ValueError("Bad CSV"))
    dialog._finish_check()
    assert dialog.result_object is None and dialog.status.text() == "Bad CSV"
    dialog.csv_path.clear()
    dialog.csv_url.setText("https://example.com/positions.csv")
    dialog.save_button.click()
    submitted[1][0].set_result("Available")
    dialog._finish_check()
    assert dialog.result() == QDialog.Accepted
    assert dialog.result_object == submitted[1][1]
    assert dialog.result_object.url == dialog.csv_url.text() and dialog.result_object.csv_path == ""


def test_cancel_pending_save(editor):
    future = Future()
    dialog = editor(check=str, submit_task=lambda *_: future)
    dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("csv"))
    dialog.name_edit.setText("Probe")
    dialog.csv_url.setText("https://example.com/positions.csv")
    dialog.save_button.click()
    dialog.reject()
    assert future.cancelled() and dialog.result_object is None
