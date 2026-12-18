from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QComboBox, QLabel, QMainWindow
from PyQt5.uic import loadUi

from antrack.core.antenna.config import load_antenna_connection_config
from antrack.core.antenna.types import AntennaTelemetry
from antrack.gui.connection_ui import (
    ConnectionUiMixin,
    axis_reference_valid,
    compute_axis_reference_indicator,
    format_antenna_endpoint_summary,
    format_axis_index_status,
    format_axis_index_tooltip,
    format_position_offset_indicator,
)
from antrack.gui.ui_styles import green_label_color, lightgrey_label_color, red_label_color


def test_accept_antenna_feedback_rejects_samples_queued_before_calibration_change():
    window = ConnectionUiMixin()
    window.axis_client = SimpleNamespace(position_offsets=(1.0, -2.0))
    window._latest_antenna_status_payload = {"status_update_monotonic": 20.0}
    assert not window._accept_antenna_telemetry_payload({
        "status_update_monotonic": 21.0, "az_position_offset": 0.0, "el_position_offset": 0.0,
    })
    assert window._accept_antenna_telemetry_payload({
        "status_update_monotonic": 21.0, "az_position_offset": 1.0, "el_position_offset": -2.0,
    })


@pytest.mark.parametrize(("mode", "backend", "versions", "expected"), [
    ("axis_driver", "AxisDriver", {"driver_version_az": "25.03", "driver_version_el": "25.12"},
     "AZ 25.03 / EL 25.12"),
    ("axis_driver", "AxisDriver", {"driver_version_az": "25.03"}, "AZ 25.03 / EL —"),
    ("axis_driver", "AxisDriver", {"driver_version_el": "25.12"}, "AZ — / EL 25.12"),
    ("axis_driver", "AxisDriver", {"server_version": "AxisDriver"}, "AZ — / EL —"),
    ("axis_server", "Axis Server", {"server_version": "1.24", "driver_version_az": "25.03"}, "1.24"),
    ("pst_rotator", "PstRotator", {}, "PstRotator"),
])
def test_connection_header_displays_versions_for_the_selected_backend(mode, backend, versions, expected):
    displayed = []
    owner = SimpleNamespace(selected_antenna_mode=lambda: mode, axis_client=SimpleNamespace(backend_name=backend),
                            label_axisapp_version=SimpleNamespace(setText=displayed.append))

    ConnectionUiMixin.ui_display_versions(owner, versions)

    assert displayed == [expected]


def test_connection_header_fits_both_axisdriver_firmware_releases():
    class ConnectionHeader(QMainWindow, ConnectionUiMixin):
        pass

    app = QApplication.instance() or QApplication([])
    if app.platformName() != "windows":
        pytest.skip("Banner widths are checked against the native Windows font metrics.")
    window = ConnectionHeader()
    window.setAttribute(Qt.WA_DontShowOnScreen)
    loadUi(str(Path(__file__).resolve().parents[1] / "src/antrack/gui/main_3.ui"), window)
    window.settings = {"ANTENNA_CONNECTION": {"mode": "axis_driver"}}
    window.label_antenna_mode = QLabel(window)
    window.combo_antenna_mode = QComboBox(window)
    window.combo_antenna_mode.addItem("AxisDriver", "axis_driver")
    window._setup_connection_link_panel()
    try:
        window.resize(1440, 900)
        window.show()
        app.processEvents()
        window.ui_display_versions({"server_version": "AxisDriver", "driver_version_az": "125.03",
                                    "driver_version_el": "125.12"})
        window.groupBox_10.layout().activate()
        app.processEvents()

        label = window.label_axisapp_version
        assert label.text() == "AZ 125.03 / EL 125.12"
        assert label.width() >= label.sizeHint().width()
        assert label.geometry().right() < window.groupBox_10.width()
    finally:
        window.close()
        app.processEvents()


def test_stop_polling_threads_does_not_stop_ephemeris_service():
    class ThreadManagerStub:
        def __init__(self):
            self.stopped = []

        def stop_thread(self, name):
            self.stopped.append(name)

    class EphemerisStub:
        def __init__(self):
            self.stop_all_calls = 0

        def stop_all(self):
            self.stop_all_calls += 1

    owner = type("Owner", (), {})()
    owner.thread_manager = ThreadManagerStub()
    owner.ephem = EphemerisStub()
    owner.logger = type("Logger", (), {"error": lambda self, message: None})()

    ConnectionUiMixin.stop_polling_threads(owner)

    assert owner.thread_manager.stopped == ["AxisPositionPoller", "AxisStatusPoller"]
    assert owner.ephem.stop_all_calls == 0


def test_position_offset_indicator_is_only_visible_for_nonzero_offsets():
    assert format_position_offset_indicator({"ANTENNA": {}}) == ""
    assert format_position_offset_indicator(
        {"ANTENNA": {"az_position_offset": 1.25, "el_position_offset": -0.5}}
    ) == "OFFSET  AZ +1.25° / EL -0.50°"


def test_format_axis_index_status_for_axis_driver():
    assert format_axis_index_status("axis_driver", 0) == "NOT REF"
    assert format_axis_index_status("axis_driver", 1) == "REF"
    assert format_axis_index_status("axis_driver", 2) == "TRIG"
    assert format_axis_index_status("axis_driver", None) == "UNKNOWN"


def test_format_axis_index_status_returns_na_for_other_modes():
    assert format_axis_index_status("axis_server", 1) == "N/A"
    assert format_axis_index_status("pst_rotator", 2) == "N/A"


def test_axis_reference_valid_is_limited_to_axis_driver():
    assert axis_reference_valid("axis_driver", 1, 2) is True
    assert axis_reference_valid("axis_driver", 1, 0) is False
    assert axis_reference_valid("axis_server", 1, 2) is None


def test_axis_reference_indicator_latches_after_reference_acquisition():
    state, latched = compute_axis_reference_indicator("axis_driver", 0, False)
    assert state == "NOT REF"
    assert latched is False

    state, latched = compute_axis_reference_indicator("axis_driver", 2, latched)
    assert state == "TRIG"
    assert latched is True

    state, latched = compute_axis_reference_indicator("axis_driver", 1, latched)
    assert state == "REF"
    assert latched is True

    state, latched = compute_axis_reference_indicator("axis_driver", 2, latched)
    assert state == "PASSING"
    assert latched is True

    state, latched = compute_axis_reference_indicator("axis_driver", 0, latched)
    assert state == "NOT REF"
    assert latched is False

    state, latched = compute_axis_reference_indicator("axis_driver", None, latched)
    assert state == "UNKNOWN"
    assert latched is False


def test_axis_reference_indicator_fresh_zero_clears_latch_even_during_flash():
    state, latched = compute_axis_reference_indicator("axis_driver", 0, True, flash_active=True)
    assert state == "NOT REF"
    assert latched is False


def test_axis_reference_indicator_reset_clears_latch():
    state, latched = compute_axis_reference_indicator("axis_driver", 1, False)
    assert state == "REF"
    assert latched is True

    state, latched = compute_axis_reference_indicator("axis_driver", 0, False)
    assert state == "NOT REF"
    assert latched is False


def test_format_axis_index_tooltip_matches_led_state():
    assert format_axis_index_tooltip("AZ", "axis_driver", 1, True) == "AZ index: referenced, raw=1"
    assert format_axis_index_tooltip("AZ", "axis_driver", 0, False) == "AZ index: not referenced, raw=0"
    assert format_axis_index_tooltip("EL", "axis_driver", 2, True, passing=True) == "EL index: referenced, raw=2, passing index"
    assert format_axis_index_tooltip("EL", "axis_driver", None, True) == "EL index: referenced, raw=unknown"
    assert format_axis_index_tooltip("EL", "pst_rotator", None) == "EL index: N/A"


def test_format_antenna_endpoint_summary_for_axis_server():
    config = load_antenna_connection_config(
        {
            "ANTENNA_CONNECTION": {"mode": "axis_server"},
            "AXIS_SERVER": {"ip_address": "192.168.1.48", "port": 10000},
        }
    )

    assert format_antenna_endpoint_summary(config, "axis_server") == "192.168.1.48:10000"


def test_format_antenna_endpoint_summary_for_axis_driver():
    config = load_antenna_connection_config(
        {
            "ANTENNA_CONNECTION": {"mode": "axis_driver"},
            "AXIS_DRIVER": {"comport": "COM11", "baudrate": 38400},
        }
    )

    assert format_antenna_endpoint_summary(config, "axis_driver") == "COM11 @ 38400"


def test_format_antenna_endpoint_summary_for_pst_rotator():
    config = load_antenna_connection_config(
        {
            "ANTENNA_CONNECTION": {"mode": "pst_rotator"},
            "PST_ROTATOR": {"host": "127.0.0.1", "udp_port": 12000},
        }
    )

    assert format_antenna_endpoint_summary(config, "pst_rotator") == "127.0.0.1 12000"


def test_antenna_telemetry_to_dict_includes_index_fields():
    telemetry = AntennaTelemetry(index_az=1, index_el=2)

    payload = telemetry.to_dict()

    assert payload["index_az"] == 1
    assert payload["index_el"] == 2


def test_axis_panel_displays_independent_endstop_and_motor_indicators(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])

    class Window(QMainWindow, ConnectionUiMixin):
        pass

    window = Window()
    loadUi(str(Path(__file__).resolve().parents[1] / "src/antrack/gui/main_3.ui"), window)
    window.selected_antenna_mode = lambda: "axis_driver"
    window._reset_reference_latches()
    window._setup_reference_status_panel()
    window._refresh_tracking_permission_ui = lambda _permission: None
    permissions = []
    window._handle_active_tracking_permission = permissions.append
    window.status_bar = window.statusBar()
    window.show()
    app.processEvents()
    assert window.label_LocalTime_25.text() == "Endstop"
    assert window.label_antenna_axis_status_title.text() == "Motor"
    assert window.label_antenna_endstop_az.x() == window.label_antenna_index_az.x()
    assert window.label_antenna_endstop_el.x() == window.label_antenna_index_el.x()

    feedback = {
        "endstop_az": 0, "endstop_el": 1, "motor_alarm_az": 1, "motor_alarm_el": 0,
        "index_az": 1, "index_el": 1, "modbus_status_az": 1, "modbus_status_el": 1,
        "status_update_monotonic": monotonic(), "status_update_timestamp": 1_700_000_000.0,
    }
    window._refresh_reference_status_panel(feedback)
    assert window.label_antenna_endstop_az.accessibleDescription() == "Disabled"
    assert "background-color: #eef6fc" in window.label_antenna_endstop_az.styleSheet()
    assert window.label_antenna_endstop_el.accessibleDescription() == "Monitoring"
    assert window.label_antenna_endstop_el.styleSheet() == green_label_color
    assert window.label_antenna_status_az.styleSheet() == red_label_color
    assert window.label_antenna_status_el.styleSheet() == green_label_color

    window._refresh_reference_status_panel({**feedback, "endstop_az": 2, "endstop_el": 3, "motor_alarm_az": 0})
    assert window.label_antenna_endstop_az.styleSheet() == red_label_color
    assert window.label_antenna_endstop_el.styleSheet() == red_label_color
    assert "Forced return" in window.label_antenna_endstop_el.toolTip()
    assert "Last update:" in window.label_antenna_endstop_el.toolTip()
    assert window.label_antenna_status_az.styleSheet() == green_label_color
    assert window.label_antenna_endstop_el.text() == ""
    assert window.label_antenna_index_az.accessibleDescription() == "REF"
    assert permissions[-1].forced_return_axes == ("EL",)
    assert not permissions[-1].allowed

    window._refresh_reference_status_panel({**feedback, "status_update_monotonic": monotonic() - 20})
    assert window.label_antenna_endstop_az.styleSheet() == lightgrey_label_color
    assert window.label_antenna_status_el.styleSheet() == lightgrey_label_color
    assert window.label_antenna_status_el.accessibleDescription() == "Unavailable"
    window.close()
