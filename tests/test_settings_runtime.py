from concurrent.futures import ThreadPoolExecutor
import logging
import socket
import time
from types import SimpleNamespace

from PyQt5.QtWidgets import QApplication, QWidget

from antrack.core.instruments.sdr_client import SdrClient
from antrack.gui.instruments.sdr_settings import apply_sdr_profile
from antrack.gui.settings_runtime import SettingsRuntimeMixin
from antrack.utils.settings_activation import APPLIED, Activation, activation_group
from antrack.utils.settings_loader import open_settings_snapshot, save_settings_batch
from antrack.utils.settings_schema import SETTINGS_SCHEMA


class _Runtime(QWidget, SettingsRuntimeMixin):
    def __init__(self, snapshot):
        super().__init__()
        self.settings = snapshot.settings
        self.logger = logging.getLogger(__name__)
        self.setup_settings_runtime(snapshot)
        self._pointing_server = None
        self.telemetry = SimpleNamespace()

    def refresh_motion_configuration(self, _fields):
        pass


def _wait_for(predicate, timeout=3):
    app = QApplication.instance()
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Settings activation did not reach the expected state")


def test_every_declared_setting_has_an_activation_route():
    assert not [(section, key) for section, options in SETTINGS_SCHEMA.items() for key in options
                if activation_group(section, key) is None]


def _empty_snapshot(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version": 1}\n', encoding="utf-8")
    return open_settings_snapshot(path)


def test_direct_save_does_not_approve_an_external_edit_to_pending_motion(tmp_path):
    app = QApplication.instance() or QApplication([])
    snapshot = _empty_snapshot(tmp_path)
    snapshot = save_settings_batch(snapshot, {"ANTENNA": {"AZ_TRACKING_ERROR_THRESHOLD": 0.05}})
    runtime = _Runtime(snapshot)
    moving = True
    applied = []

    def activate(group, candidate, fields, allow_cycle):
        if moving:
            return Activation("waiting", "Waiting for motion to stop")
        applied.append(candidate["ANTENNA"]["az_tracking_error_threshold"])
        return APPLIED

    runtime._activate_settings_group = activate
    saved = save_settings_batch(snapshot, {"ANTENNA": {"AZ_TRACKING_ERROR_THRESHOLD": 0.03}})
    runtime._schedule_settings_activation(saved, {("ANTENNA", "AZ_TRACKING_ERROR_THRESHOLD")})
    save_settings_batch(saved, {"ANTENNA": {"AZ_TRACKING_ERROR_THRESHOLD": 0.01}})
    runtime._save_direct_settings({"NOISE_MONITOR": {"y_min": -110.0}})
    assert runtime.settings["ANTENNA"]["az_tracking_error_threshold"] == 0.05
    assert runtime._settings_saved.settings["ANTENNA"]["az_tracking_error_threshold"] == 0.03
    moving = False
    runtime._apply_pending_settings()
    assert applied == [0.03]
    assert open_settings_snapshot(snapshot.path).settings["ANTENNA"]["az_tracking_error_threshold"] == 0.01
    runtime.close_settings_runtime()
    app.processEvents()


def _unused_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def test_pointing_rebind_detects_conflict_and_restores_previous_listener(tmp_path):
    app = QApplication.instance() or QApplication([])
    snapshot = _empty_snapshot(tmp_path)
    runtime = _Runtime(snapshot)
    port = _unused_port()
    saved = save_settings_batch(snapshot, {"POINTING_SERVER": {"ENABLED": True, "PORT": port}})
    runtime._schedule_settings_activation(saved, {("POINTING_SERVER", "ENABLED"), ("POINTING_SERVER", "PORT")})
    _wait_for(lambda: not runtime._settings_pending)
    assert runtime._pointing_server.status.address == ("127.0.0.1", port)

    with socket.socket() as blocked:
        blocked.bind(("127.0.0.1", 0))
        blocked.listen()
        next_port = blocked.getsockname()[1]
        saved = save_settings_batch(saved, {"POINTING_SERVER": {"PORT": next_port}})
        runtime._schedule_settings_activation(saved, {("POINTING_SERVER", "PORT")})
        _wait_for(lambda: runtime._settings_pending["pointing"].status.state == "error")
        _wait_for(lambda: runtime._pointing_server.status.state == "listening")
        assert runtime._pointing_server.status.address == ("127.0.0.1", port)
        assert runtime.settings["POINTING_SERVER"]["port"] == port

    runtime._retry_settings_activation()
    _wait_for(lambda: not runtime._settings_pending)
    assert runtime._pointing_server.status.address == ("127.0.0.1", next_port)
    saved = save_settings_batch(saved, {"POINTING_SERVER": {"ENABLED": False}})
    runtime._schedule_settings_activation(saved, {("POINTING_SERVER", "ENABLED")})
    _wait_for(lambda: not runtime._settings_pending)
    assert runtime._pointing_server is None
    runtime.close_settings_runtime()
    app.processEvents()


def test_latest_horizon_is_installed_once_when_scan_is_idle(tmp_path):
    app = QApplication.instance() or QApplication([])
    snapshot = _empty_snapshot(tmp_path)
    runtime = _Runtime(snapshot)
    runtime.observer = runtime.planets = None
    installed = []
    runtime.ephem = SimpleNamespace(service=None, configure_site=lambda observer, horizon, caches: installed.append(horizon))
    runtime.target_table = runtime.multi_cards = SimpleNamespace(invalidate_geometry=lambda: None)
    runtime._queue_pass_forecast = runtime._show_pending_horizon = lambda *_: None
    busy = True
    runtime.motion_settings_busy = lambda: busy
    with ThreadPoolExecutor() as pool:
        runtime.thread_manager = SimpleNamespace(submit_task=pool.submit)
        fields = {("ARTIFICIAL_HORIZON", "ENABLED"), ("ARTIFICIAL_HORIZON", "POINTS")}
        one = save_settings_batch(snapshot, {"ARTIFICIAL_HORIZON": {"ENABLED": True, "POINTS": "0,9"}})
        runtime._schedule_settings_activation(one, fields)
        two = save_settings_batch(one, {"ARTIFICIAL_HORIZON": {"POINTS": "0,12"}})
        runtime._schedule_settings_activation(two, fields)
        assert installed == []
        busy = False
        runtime._apply_pending_settings()
        _wait_for(lambda: not runtime._settings_pending)
    assert len(installed) == 1 and installed[0].elevation_at(180) == 12.0
    runtime.close_settings_runtime()
    app.processEvents()


def test_sdr_acquisition_settings_wait_for_repeat_sequence():
    app = QApplication.instance() or QApplication([])
    settings = {"SDR": {"source_mode": "simulation", "bandwidth_hz": 25000}}
    client = SdrClient(settings)
    may_change = False
    rendered = []
    view = SimpleNamespace(sdr_client=client, settings=settings, logger=logging.getLogger(__name__),
                           _sdr_source_change_allowed=lambda: may_change, _refresh_sdr_controls=rendered.append)
    edits = {"SDR": {"source_mode": "simulation", "bandwidth_hz": 20000, "fft_window": "hann"}}
    fields = {("SDR", "BANDWIDTH_HZ"), ("SDR", "FFT_WINDOW")}
    assert apply_sdr_profile(view, edits, fields).state == "waiting"
    assert client.bandwidth_hz == 25000 and client.fft_window == "blackman" and rendered == []
    may_change = True
    assert apply_sdr_profile(view, edits, fields) == APPLIED
    assert rendered[-1]["bandwidth_hz"] == 20000
    assert rendered[-1]["fft_window"] == "hann"
    client.deleteLater()
    app.processEvents()
