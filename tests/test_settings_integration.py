import logging
from concurrent.futures import Future
from types import SimpleNamespace

from PyQt5.QtWidgets import QApplication, QComboBox, QMainWindow, QWidget

from antrack.gui.connection_ui import ConnectionUiMixin
from antrack.gui.settings_integration import SettingsUiMixin
from antrack.gui.settings_runtime import SettingsRuntimeMixin
from antrack.tracking.horizon import load_artificial_horizon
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

    class Window(QWidget, ConnectionUiMixin, SettingsUiMixin, SettingsRuntimeMixin):
        def _refresh_connection_panel(self):
            pass

    window = Window()
    window.setup_settings_runtime()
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
    fields = frozenset({("ANTENNA_CONNECTION", "mode"), ("AXIS_DRIVER", "comport")})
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


def test_saved_horizon_waits_for_idle_and_applies_prepared_site_geometry(tmp_path):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "settings.txt"
    path.write_text("[ARTIFICIAL_HORIZON]\nENABLED=true\nPOINTS=0.0, 9.0\n", encoding="utf-8")

    class Window(QMainWindow, SettingsUiMixin, SettingsRuntimeMixin):
        def motion_settings_busy(self):
            return self.busy

        def _show_pending_horizon(self, _pending):
            pass

        def _queue_pass_forecast(self):
            pass

    window = Window()
    window.setup_settings_runtime()
    window.logger = logging.getLogger(__name__)
    window.settings = {}
    window.busy = True
    window.observer = object()
    window.planets = {}
    activated = []
    window.ephem = SimpleNamespace(service=object(), configure_site=lambda *values: activated.append(values))
    window.target_table = window.multi_cards = SimpleNamespace(invalidate_geometry=lambda: None)
    expected = open_settings_snapshot(path)
    prepared = Future()
    requested = []

    def submit(_worker, *_args):
        requested.append(True)
        return prepared

    window.thread_manager = SimpleNamespace(submit_task=submit)
    fields = frozenset({("ARTIFICIAL_HORIZON", "ENABLED"), ("ARTIFICIAL_HORIZON", "POINTS")})
    try:
        window._on_configuration_saved(expected, fields)
        assert not requested and not activated
        assert "motion and scanning" in window._settings_pending["geometry"].status.reason

        window.busy = False
        window._apply_pending_settings()
        assert requested == [True] and not activated
        horizon = load_artificial_horizon(expected.settings)
        prepared.set_result((window.observer, horizon, {}))
        window._apply_pending_settings()
        assert activated == [(window.observer, horizon, {})]
        assert not window._settings_pending
    finally:
        window.close_settings_runtime()
        window.close()
        app.processEvents()
