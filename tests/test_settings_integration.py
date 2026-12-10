import logging
from types import SimpleNamespace

from PyQt5.QtWidgets import QApplication, QComboBox, QMainWindow, QTabWidget

from antrack.gui.calibration_ui import CalibrationUiMixin
from antrack.gui.connection_ui import ConnectionUiMixin
from antrack.gui.settings_integration import SettingsUiMixin
from antrack.utils.settings_loader import open_settings_snapshot


def test_running_backend_keeps_its_config_until_the_next_connection(tmp_path):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "settings.txt"
    path.write_text(
        "[ANTENNA_CONNECTION]\nMODE=axis_driver\n[AXIS_DRIVER]\nCOMPORT=COM23\n"
        "[OBSERVER]\nLATITUDE=43\n",
        encoding="utf-8",
    )
    snapshot = open_settings_snapshot(path)

    class Window(ConnectionUiMixin, SettingsUiMixin):
        def _refresh_connection_panel(self):
            pass

    window = Window()
    window.settings = {
        "ANTENNA_CONNECTION": {"mode": "axis_server"},
        "AXIS_DRIVER": {"comport": "COM3"},
        "OBSERVER": {"latitude": 48},
    }
    window.combo_antenna_mode = QComboBox()
    window.combo_antenna_mode.addItem("Axis Server", "axis_server")
    window.combo_antenna_mode.addItem("AxisDriver", "axis_driver")
    window.connection_ready = True
    window.axis_client = SimpleNamespace(is_connected=lambda: True)
    window.logger = logging.getLogger(__name__)
    changes = []
    window.combo_antenna_mode.currentIndexChanged.connect(changes.append)
    started = []

    def start_thread(name, function, settings, mode):
        started.append((name, function, settings, mode))
        signal = SimpleNamespace(connect=lambda _handler: None)
        return SimpleNamespace(status=signal, error=signal, result=signal)

    window.thread_manager = SimpleNamespace(start_thread=start_thread)
    fields = frozenset({("ANTENNA_CONNECTION", "mode"), ("AXIS_DRIVER", "comport"), ("OBSERVER", "latitude")})
    window._on_configuration_saved(snapshot, fields)

    assert window.selected_antenna_mode() == "axis_server"
    assert window.settings["AXIS_DRIVER"]["comport"] == "COM3"
    assert not started

    window.connection_ready = False
    window.axis_client = None
    window.request_connect()

    [(name, function, settings, mode)] = started
    assert name == "AntennaConnection"
    assert function == window.connect_antenna_controller
    assert mode == "axis_driver"
    assert settings["AXIS_DRIVER"]["comport"] == "COM23"
    assert settings["OBSERVER"]["latitude"] == 48
    assert changes == []


def test_saved_horizon_shows_restart_notice_until_effective_profile_matches(tmp_path):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "settings.txt"
    path.write_text("[ARTIFICIAL_HORIZON]\nENABLED=true\nPOINTS=0.0, 9.0\n", encoding="utf-8")

    class Window(QMainWindow, SettingsUiMixin, CalibrationUiMixin):
        pass

    window = Window()
    window.logger = logging.getLogger(__name__)
    window.status_bar = window.statusBar()
    window.tabWidget = QTabWidget(window)
    window.setCentralWidget(window.tabWidget)
    window.ephem = SimpleNamespace(horizon_profile=None)
    window._setup_calibration_tab()
    fields = frozenset({("ARTIFICIAL_HORIZON", "ENABLED"), ("ARTIFICIAL_HORIZON", "POINTS")})
    try:
        notice = window.pass_horizon_restart_notice
        assert notice.isHidden()
        window._on_configuration_saved(open_settings_snapshot(path), fields)
        assert not notice.isHidden()
        assert "Restart Antrack" in notice.text()
        assert window.ephem.horizon_profile is None

        path.write_text("[ARTIFICIAL_HORIZON]\nENABLED=false\nPOINTS=0.0, 9.0\n", encoding="utf-8")
        window._on_configuration_saved(open_settings_snapshot(path), fields)
        assert notice.isHidden()
    finally:
        window.close_calibration_preview()
        window.close()
        app.processEvents()
