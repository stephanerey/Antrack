"""Isolated TCP and UDP checks for settings applied to station services."""

from dataclasses import replace
from datetime import UTC, datetime
import json
import logging
import socket
import time
from types import SimpleNamespace

from PyQt5.QtWidgets import QApplication, QWidget

from antrack.core.pointing_feed import PointingFeed
from antrack.core.telemetry import TelemetryJournal
from antrack.core.time_config import load_time_settings
from antrack.core.time_lan import LanTimeReference
from antrack.gui import time_sync_integration
from antrack.gui.settings_runtime import SettingsRuntimeMixin
from antrack.gui.time_sync_integration import TimeSyncUiMixin
from antrack.utils.settings_loader import open_settings_snapshot, save_settings_batch


class _Station(QWidget, SettingsRuntimeMixin, TimeSyncUiMixin):
    def __init__(self, snapshot, journal):
        super().__init__()
        self.settings = snapshot.settings
        self.telemetry = journal
        self.logger = logging.getLogger(__name__)
        self.setup_settings_runtime(snapshot)
        self._pointing_server = None
        self._pointing_server_error = None

    def save(self, section, values):
        snapshot = save_settings_batch(open_settings_snapshot(self._settings_saved.path), {section: values})
        self._schedule_settings_activation(snapshot, {(section, key) for key in values})


def _wait_for(condition, timeout=4.0):
    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("Service state did not change before the deadline")


def _snapshot(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"schema_version":1}\n', encoding="utf-8")
    return open_settings_snapshot(path)


def _unused_port(kind):
    with socket.socket(socket.AF_INET, kind) as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _connect_tcp(port):
    return socket.create_connection(("127.0.0.1", port), timeout=4.0)


def test_pointing_sockets_and_session_sequence_survive_period_change_rebind_and_retry(tmp_path):
    app = QApplication.instance() or QApplication([])
    journal = TelemetryJournal(tmp_path / "journal")
    station = _Station(_snapshot(tmp_path), journal)
    journal.publish("target", "reference", {"name": "Reference", "az": 4, "el": 11})
    port = _unused_port(socket.SOCK_STREAM)
    try:
        station.save("POINTING_SERVER", {"ENABLED": True, "PORT": port, "INTERVAL_S": 0.1})
        _wait_for(lambda: not station._settings_pending)
        listener = station._pointing_server
        with _connect_tcp(port) as first, _connect_tcp(port) as second, first.makefile("rb") as a, second.makefile("rb") as b:
            first_sample = json.loads(a.readline())
            second_sample = json.loads(b.readline())
            assert first_sample["sequence"] == 1
            assert second_sample["sequence"] >= first_sample["sequence"]
            station.save("POINTING_SERVER", {"INTERVAL_S": 0.2})
            assert station._pointing_server is listener
            assert not station._settings_pending
            assert listener.status.client_count == 2
            previous = first_sample["sequence"]
            published_at = []
            for _ in range(3):
                sample = json.loads(a.readline())
                assert sample["sequence"] > previous
                assert sample["target"]["sequence"] == first_sample["target"]["sequence"]
                previous = sample["sequence"]
                published_at.append(datetime.fromisoformat(sample["published_at"]))
            assert 0.16 <= (published_at[2] - published_at[1]).total_seconds() <= 1.2
            assert json.loads(b.readline())["sequence"] > second_sample["sequence"]

        with socket.socket() as blocked:
            blocked.bind(("127.0.0.1", 0))
            blocked.listen()
            target_port = blocked.getsockname()[1]
            station.save("POINTING_SERVER", {"PORT": target_port})
            _wait_for(lambda: station._settings_pending["pointing"].status.state == "error")
            _wait_for(lambda: station._pointing_server.status.state == "listening")
            assert station.settings["POINTING_SERVER"]["port"] == port
            with _connect_tcp(port) as restored, restored.makefile("rb") as frames:
                sample = json.loads(frames.readline())
                assert sample["session_id"] == journal.session_id
                assert sample["sequence"] > previous
                previous = sample["sequence"]

        station._retry_settings_activation()
        _wait_for(lambda: not station._settings_pending)
        with _connect_tcp(target_port) as rebound, rebound.makefile("rb") as frames:
            sample = json.loads(frames.readline())
            assert sample["sequence"] > previous
            previous = sample["sequence"]

        station.save("POINTING_SERVER", {"PORT": _unused_port(socket.SOCK_STREAM)})
        station.save("POINTING_SERVER", {"PORT": target_port})
        _wait_for(lambda: not station._settings_pending)
        assert station._pointing_server.status.address == ("127.0.0.1", target_port)

        station.save("POINTING_SERVER", {"ENABLED": False})
        _wait_for(lambda: not station._settings_pending)
        assert station._pointing_server is None
        station.save("POINTING_SERVER", {"ENABLED": True})
        _wait_for(lambda: not station._settings_pending)
        with _connect_tcp(target_port) as reopened, reopened.makefile("rb") as frames:
            sample = json.loads(frames.readline())
            assert sample["sequence"] > previous
            assert sample["session_id"] == journal.session_id

        fresh = TelemetryJournal(tmp_path / "fresh")
        try:
            new_session = PointingFeed(fresh).snapshot()
            assert new_session["session_id"] != journal.session_id
            assert new_session["sequence"] == 1
        finally:
            fresh.close()
    finally:
        if station._pointing_server is not None:
            station._pointing_server.close()
        station.close_settings_runtime()
        journal.close()
        app.processEvents()


class _TimeController:
    def __init__(self, *_args, **kwargs):
        self.options = load_time_settings({}).options
        self.correction = kwargs["apply_correction"]

    def configure(self, options):
        self.options = options

    def stop(self):
        self.options = replace(self.options, enabled=False)

    def close(self):
        self.stop()

    def tick(self):
        pass


def test_udp_time_bind_error_preserves_active_reference_and_retry_uses_same_endpoint(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    corrections = []
    monkeypatch.setattr(time_sync_integration, "TimeHistory", lambda path: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(time_sync_integration, "TimeSyncController", _TimeController)
    monkeypatch.setattr(time_sync_integration, "WindowsClock", lambda: SimpleNamespace(apply=corrections.append))
    station = _Station(_snapshot(tmp_path), None)
    station.setup_time_sync()
    station._time_sync_timer.stop()
    port = _unused_port(socket.SOCK_DGRAM)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as blocked:
            blocked.bind(("127.0.0.1", port))
            station.save("TIME_SYNC", {"ENABLED": True, "LAN_ENABLED": True, "LAN_PORT": port})
            _wait_for(lambda: station._settings_pending["time_sync"].status.state == "error")
            assert station._time_lan_status().startswith("Error")
            assert not station._time_sync.options.enabled

        station._retry_settings_activation()
        _wait_for(lambda: not station._settings_pending)
        assert station._time_lan.status.address == ("127.0.0.1", port)
        assert "awaiting a fresh correction" in station._time_lan_status()
        reference = station._time_lan_ref = LanTimeReference(datetime.now(UTC), time.monotonic(), 2, 0.002, 0.001)
        assert "reference ready" in station._time_lan_status()
        listener = station._time_lan

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as blocked:
            blocked.bind(("127.0.0.1", 0))
            next_port = blocked.getsockname()[1]
            station.save("TIME_SYNC", {"LAN_PORT": next_port})
            _wait_for(lambda: station._settings_pending["time_sync"].status.state == "error")
            assert station._time_lan is listener and listener.status.state == "listening"
            assert station._time_lan_ref is reference
            assert station.settings["TIME_SYNC"]["lan_port"] == port

        station._retry_settings_activation()
        _wait_for(lambda: not station._settings_pending)
        assert station._time_lan.status.address == ("127.0.0.1", next_port)
        assert listener.status.state == "stopped"
        assert corrections == []

        current = station._time_lan
        station.save("TIME_SYNC", {"LAN_PORT": _unused_port(socket.SOCK_DGRAM)})
        station.save("TIME_SYNC", {"LAN_PORT": next_port})
        _wait_for(lambda: not station._settings_pending)
        assert station._time_lan is current and current.status.state == "listening"

        station.save("TIME_SYNC", {"ENABLED": False})
        _wait_for(lambda: not station._settings_pending)
        assert station._time_lan is None
        assert not station._time_sync.options.enabled
    finally:
        station.close_time_sync()
        station.close_settings_runtime()
        app.processEvents()


def test_startup_time_lan_bind_failure_can_retry_from_lan_status(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(time_sync_integration, "TimeHistory", lambda path: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(time_sync_integration, "TimeSyncController", _TimeController)
    monkeypatch.setattr(time_sync_integration, "WindowsClock", lambda: SimpleNamespace(apply=lambda _: None))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as blocked:
        blocked.bind(("127.0.0.1", 0))
        port = blocked.getsockname()[1]
        snapshot = save_settings_batch(
            _snapshot(tmp_path), {"TIME_SYNC": {"ENABLED": True, "LAN_ENABLED": True, "LAN_PORT": port}},
        )
        station = _Station(snapshot, None)
        station.setup_time_sync()
        _wait_for(station._can_retry_time_sync_resume)
        assert station._time_lan_status().startswith("Error")
        assert not station._time_sync.options.enabled

    try:
        station._retry_time_sync_resume()
        _wait_for(lambda: station._time_lan is not None and station._time_lan.status.state == "listening")
        assert station._time_lan.status.address == ("127.0.0.1", port)
        assert station._time_sync.options.enabled
        assert not station._can_retry_time_sync_resume()
    finally:
        station.close_time_sync()
        station.close_settings_runtime()
        app.processEvents()
