import logging
from types import SimpleNamespace

import pytest
from PyQt5.QtWidgets import QApplication, QComboBox, QWidget

from antrack.core.instruments import sdr_client
from antrack.gui.instruments.sdr_settings import apply_sdr_profile
from antrack.gui.instruments.sdr_ui import SdrUiMixin
from antrack.gui.settings_runtime import SettingsRuntimeMixin
from antrack.utils.settings_activation import APPLIED
from antrack.utils.settings_loader import open_settings_snapshot, save_settings_batch


@pytest.fixture
def radio(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    application = QApplication.instance() or QApplication([])

    def no_soapy(*args, **kwargs):
        pytest.fail("Simulation or UDP probed the hardware drivers")

    monkeypatch.setattr(sdr_client, "SoapySDR", SimpleNamespace(Device_enumerate=no_soapy, listModules=no_soapy))
    settings = {"SDR": {"source_mode": "simulation"}}
    client = sdr_client.SdrClient(settings)
    view = SimpleNamespace(sdr_client=client, settings=settings, logger=logging.getLogger(__name__),
                           _sdr_source_change_allowed=lambda: True, _refresh_sdr_controls=lambda _state: None)
    yield view, client
    client.deleteLater()
    application.processEvents()


@pytest.mark.parametrize(("field", "value", "rate", "plot", "effective"), [
    ("fft_fps", 13, 13.0, None, 13.0),
    ("plot_refresh_fps", "6", 20.0, 6.0, 6.0),
    ("plot_refresh_fps", "auto", 20.0, None, 20.0),
    ("plot_refresh_fps", "none", 20.0, None, 20.0),
    ("plot_refresh_fps", None, 20.0, None, 20.0),
])
def test_a06_profile_uses_numeric_cadence_and_resolves_automatic_rate(radio, field, value, rate, plot, effective):
    view, client = radio
    client._set_fft_configuration("auto", 8192)
    approved = {"SDR": {"source_mode": "simulation", field: value}}
    assert apply_sdr_profile(view, approved, {("SDR", field.upper())}) == APPLIED
    assert client.fft_fps == rate
    assert client.plot_refresh_fps == plot
    assert client.snapshot_state()["effective_plot_fps"] == effective
    assert client._plot_interval_s == pytest.approx(1 / effective)


def test_a06_default_fixed_and_auto_plot_rates_are_visible_on_the_main_combo(radio):
    view, client = radio
    view.sdr_refresh_rate_combo = QComboBox()
    default = {"SDR": {"source_mode": "simulation", "fft_fps": 13}}
    assert client.fft_size == 65_536
    assert apply_sdr_profile(view, default, {("SDR", "FFT_FPS")}) == APPLIED
    assert client.fft_fps == 13
    assert client._plot_interval_s == pytest.approx(1 / 5)

    fixed = {"SDR": {**default["SDR"], "plot_refresh_fps": "6"}}
    assert apply_sdr_profile(view, fixed, {("SDR", "PLOT_REFRESH_FPS")}) == APPLIED
    SdrUiMixin._populate_refresh_rate_combo(view, client.snapshot_state())
    assert view.sdr_refresh_rate_combo.currentText() == "6 fps"
    assert view.sdr_refresh_rate_combo.toolTip().endswith("6 fps")
    assert client._plot_interval_s == pytest.approx(1 / 6)

    assert apply_sdr_profile(view, default, {("SDR", "PLOT_REFRESH_FPS")}) == APPLIED
    SdrUiMixin._populate_refresh_rate_combo(view, client.snapshot_state())
    assert view.sdr_refresh_rate_combo.currentText() == "Auto"
    assert view.sdr_refresh_rate_combo.toolTip().endswith("5 fps")
    assert client._plot_interval_s == pytest.approx(1 / 5)


def test_a06_cpu_caps_apply_to_manual_request_and_restore_requested_values(radio):
    view, client = radio
    approved = {"SDR": {"source_mode": "simulation", "fft_fps": 13, "plot_refresh_fps": "6",
                        "fft_size_mode": "manual", "fft_size": 8192},
                "PERFORMANCE": {"cpu_optimized": True, "fft_fps": 10, "plot_refresh_fps": "4", "max_fft_size": 4096}}
    assert apply_sdr_profile(view, approved, {("PERFORMANCE", "CPU_OPTIMIZED")}) == APPLIED
    assert (client.fft_fps, client.plot_refresh_fps, client.fft_size) == (10.0, 4.0, 4096)
    assert client.fft_size_mode == "manual"
    assert client.snapshot_state()["effective_plot_fps"] == 4.0
    client.set_plot_refresh_fps(None)
    assert client.snapshot_state()["effective_plot_fps"] == 4.0

    approved = {**approved, "PERFORMANCE": {**approved["PERFORMANCE"], "cpu_optimized": False}}
    assert apply_sdr_profile(view, approved, {("PERFORMANCE", "CPU_OPTIMIZED")}) == APPLIED
    assert (client.fft_fps, client.plot_refresh_fps, client.fft_size) == (13.0, 6.0, 8192)


def test_a06_invalid_plot_rate_does_not_apply_any_mutation(radio):
    view, client = radio
    approved = {"SDR": {"source_mode": "sdrbridge_udp", "plot_refresh_fps": "invalid"}}
    outcome = apply_sdr_profile(view, approved, {("SDR", "SOURCE_MODE"), ("SDR", "PLOT_REFRESH_FPS")})
    assert outcome.state == "error"
    assert "Plot refresh rate" in outcome.reason
    assert client.source_mode == "simulation"
    assert client.plot_refresh_fps is None


def test_a06_restore_uses_the_actual_fft_configuration_after_late_failure(radio):
    view, client = radio
    client._set_fft_configuration("auto", 8192)
    client.set_plot_refresh_fps(8)
    renders = []

    def render(snapshot):
        renders.append(snapshot)
        if len(renders) == 1:
            raise RuntimeError("Injected late activation failure")

    view._refresh_sdr_controls = render
    approved = {"SDR": {"source_mode": "simulation", "fft_size_mode": "manual", "fft_size": 2048,
                        "plot_refresh_fps": "6"}}
    fields = {("SDR", key) for key in ("FFT_SIZE_MODE", "FFT_SIZE", "PLOT_REFRESH_FPS")}
    outcome = apply_sdr_profile(view, approved, fields)
    assert outcome.reason == "Injected late activation failure"
    assert (client.fft_size_mode, client.fft_size, client.plot_refresh_fps) == ("auto", 8192, 8.0)
    assert client._plot_interval_s == pytest.approx(1 / 8)


def test_a07_mixed_udp_request_waits_for_scan_then_keeps_local_gain_inactive(radio, monkeypatch):
    view, client = radio
    initial_gain = client.rf_gain
    monkeypatch.setattr(client, "update_rf_gain", lambda *_: pytest.fail("RF gain was written in UDP mode"))
    approved = {"SDR": {"source_mode": "sdrbridge_udp", "rf_gain": 3}}
    fields = {("SDR", "SOURCE_MODE"), ("SDR", "RF_GAIN")}
    view._sdr_source_change_allowed = lambda: False
    assert apply_sdr_profile(view, approved, fields).state == "waiting"
    assert client.source_mode == "simulation"

    view._sdr_source_change_allowed = lambda: True
    outcome = apply_sdr_profile(view, approved, fields)
    assert outcome.state == "inactive" and "Controlled by SDRbridge" in outcome.reason
    assert client.source_mode == "sdrbridge_udp"
    assert client.rf_gain == initial_gain
    assert not client.running


def test_a07_soapy_transition_reports_unavailable_and_restores_udp_before_retry(radio, monkeypatch):
    view, client = radio
    assert client.set_source_mode("sdrbridge_udp")
    probes = []

    class FakeReceiver:
        def __init__(self):
            self.rf_gain = 4

        def listGains(self, *_):
            return ["RFGR"]

        def setGain(self, _direction, _channel, _component, gain):
            self.rf_gain = gain

        def getGain(self, *_):
            return self.rf_gain

    devices = []
    receiver = FakeReceiver()

    def enumerate_devices():
        probes.append(True)
        return list(devices)

    monkeypatch.setattr(client, "_enumerate_devices", enumerate_devices)
    monkeypatch.setattr(sdr_client, "SoapySDR", SimpleNamespace(listModules=lambda: (), Device=lambda *_: receiver))
    approved = {"SDR": {"source_mode": "soapy"}}
    fields = {("SDR", "SOURCE_MODE")}
    outcome = apply_sdr_profile(view, approved, fields)
    assert outcome.state == "error" and "unavailable" in outcome.reason
    assert client.source_mode == "sdrbridge_udp"
    assert len(probes) == 1

    devices.append({"driver": "fake"})
    assert apply_sdr_profile(view, approved, fields) == APPLIED
    assert client.source_mode == "soapy" and client.mode == "hardware" and len(probes) == 2
    gain_fields = {("SDR", "RF_GAIN")}
    assert apply_sdr_profile(view, {"SDR": {"source_mode": "soapy", "rf_gain": 3}}, gain_fields) == APPLIED
    assert receiver.rf_gain == 3

    original = receiver.setGain
    monkeypatch.setattr(receiver, "setGain", lambda *args: original(*args) if args[-1] == 3 else None)
    outcome = apply_sdr_profile(view, {"SDR": {"source_mode": "soapy", "rf_gain": 2}}, gain_fields)
    assert outcome.state == "error" and "reports" in outcome.reason
    assert client.rf_gain == receiver.rf_gain == 3


def test_a07_candidate_source_is_activated_before_local_rf_and_only_retried_on_request(radio, tmp_path, monkeypatch):
    _, client = radio

    class Window(QWidget, SettingsRuntimeMixin):
        _apply_sdr_profile = apply_sdr_profile

        @staticmethod
        def _sdr_source_change_allowed():
            return True

        @staticmethod
        def _refresh_sdr_controls(_state):
            pass

    path = tmp_path / "settings.json"
    path.write_text('{"schema_version":1,"sdr":{"source_mode":"simulation"}}', encoding="utf-8")
    snapshot = open_settings_snapshot(path)
    window = Window()
    window.sdr_client = client
    window.settings = snapshot.settings
    window.logger = logging.getLogger(__name__)
    window.setup_settings_runtime(snapshot)
    gain_changes = []
    probes = []
    monkeypatch.setattr(client, "update_rf_gain", gain_changes.append)
    monkeypatch.setattr(client, "_enumerate_devices", lambda: probes.append(True) or [])
    monkeypatch.setattr(sdr_client, "SoapySDR", SimpleNamespace(listModules=lambda: ()))

    try:
        saved = save_settings_batch(snapshot, {"SDR": {"SOURCE_MODE": "sdrbridge_udp", "RF_GAIN": 3}})
        window._schedule_settings_activation(saved, {("SDR", "RF_GAIN"), ("SDR", "SOURCE_MODE")})
        assert window.settings["SDR"] == {"source_mode": "sdrbridge_udp"}
        assert window._settings_pending["sdr_rf"].status.state == "inactive"
        assert not window._settings_timer.isActive()
        assert gain_changes == []

        soapy = save_settings_batch(saved, {"SDR": {"SOURCE_MODE": "soapy"}})
        window._schedule_settings_activation(soapy, {("SDR", "SOURCE_MODE")})
        assert window._settings_pending["sdr_input"].status.state == "error"
        assert window.settings["SDR"] == {"source_mode": "sdrbridge_udp"}
        for _ in range(3):
            window._apply_pending_settings()
        assert len(probes) == 1
        window._retry_settings_activation("sdr_input")
        assert len(probes) == 2
        assert gain_changes == []
    finally:
        window.close_settings_runtime()
