from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import socket
import struct
from time import monotonic, sleep
from types import SimpleNamespace

import numpy as np
import pytest
from PyQt5.QtWidgets import QApplication

from antrack.core.instruments import sdr_client
from antrack.core.instruments.iq_sources import UDP_RECEIVE_CLOCK
from antrack.core.instruments.scan_measurement import ScanAcquisitionError
from antrack.core.instruments.sdrbridge_udp import SDBUIQBlock, SDBUSampleFormat, SDBUTimeDomain
from antrack.tracking.scan_session import ScanSession


@pytest.fixture
def no_soapy_access(monkeypatch):
    def unexpected_enumeration(*_args):
        pytest.fail("An explicit non-Soapy source probed SoapySDR.")

    monkeypatch.setattr(sdr_client, "SoapySDR", SimpleNamespace(
        Device_enumerate=unexpected_enumeration,
        listModules=unexpected_enumeration,
    ))


def _remote_block(samples=512):
    return SDBUIQBlock(
        samples=np.full(samples, 0.25j, dtype=np.complex64),
        stream_id=7,
        epoch=1,
        sequence=0,
        first_sample_index=0,
        sample_rate_hz=96_000,
        center_frequency_hz=1_420_000_000,
        rf_revision=10,
        sample_format=SDBUSampleFormat.CF32,
        timestamp_ns=100,
        time_domain=SDBUTimeDomain.HOST_MONOTONIC,
        hardware_timestamp=False,
        replay=False,
        discontinuity=False,
        received_monotonic=monotonic(),
    )


def _udp_client():
    return sdr_client.SdrClient(settings={
        "SDR": {"source_mode": "sdrbridge_udp", "fft_size": 1024, "fft_size_mode": "manual"},
    })


def test_udp_monitors_use_a_contiguous_fft_and_drop_previous_rf(no_soapy_access):
    client = _udp_client()
    initial = _remote_block()
    client._accept_udp_block(initial)
    assert client._spectrum_work(0.1) is None
    client._accept_udp_block(replace(initial, sequence=1, first_sample_index=512))
    work = client._spectrum_work(0.2)
    assert work is not None
    assert np.all(work[0] == 0.25j)
    old_spectrum = client._compute_spectrum_payload(*work)

    # A loss clears the pre-loss samples even with unchanged RF metadata.
    gap = replace(initial, sequence=3, first_sample_index=1536, discontinuity=True, change_reason="sample_gap")
    client._accept_udp_block(gap)
    assert client._spectrum_work(0.3) is None
    client._apply_spectrum_payload(old_spectrum)
    assert client.data_storage.y is None

    # A retune cannot complete its window with samples from before the change.
    new_rf = replace(initial, sequence=4, first_sample_index=2048, rf_revision=11,
                     center_frequency_hz=1_421_000_000, samples=np.full(512, 0.5, dtype=np.complex64))
    client._accept_udp_block(new_rf)
    assert client._spectrum_work(0.4) is None
    client._accept_udp_block(replace(new_rf, sequence=5, first_sample_index=2560))
    client._publish_spectrum(timestamp=0.5)
    assert np.isfinite(client.data_storage.y).all()
    assert client.data_storage.x[512] == 1_421_000_000

    state = client.snapshot_state()
    assert state["source_mode"] == "sdrbridge_udp"
    assert state["rf_control_remote"] is True
    assert state["precision_scan_available"] is False
    assert state["udp_metadata"]["first_sample_index"] == 2560
    with pytest.raises(RuntimeError, match="sample freshness"):
        client.measure_band_power(0, 100, 0.05)


def test_udp_remote_controls_wait_and_preserve_local_frequency(no_soapy_access):
    client = _udp_client()
    local_center = client.center_freq
    client._accept_udp_block(_remote_block(1024))
    client.set_center_frequency(150_000_000)
    client.set_frequency(150_000_000)
    client.set_sample_rate(1_000_000)
    assert client.center_freq == 1_420_000_000
    assert client.sample_rate == 96_000
    client.set_receiver_frequency(1_420_001_000)
    assert client.receiver_freq_hz == 1_420_001_000
    client._publish_spectrum(timestamp=0.1)

    client._check_udp_interruption(monotonic() + 1)
    assert client.snapshot_state()["udp_status"] == "interrupted"
    assert client.snapshot_state()["udp_connected"] is False
    assert client.data_storage.y is None
    assert client._latest_iq_copy() is None

    assert client.set_source_mode("simulation")
    assert client.center_freq == local_center
    assert client.snapshot_state()["source_label"] == "Simulation"
    assert client.snapshot_state()["precision_scan_available"] is True


def test_scan_requires_live_udp_and_distinguishes_replay_and_retuning(no_soapy_access, monkeypatch):
    client = _udp_client()
    monkeypatch.setattr(type(client), "running", property(lambda _self: True))
    params = dict(bandwidth_hz=25_000, band_offset_hz=0, integration_s=0.1, metric="band_power")
    with pytest.raises(ScanAcquisitionError, match="Waiting for live"):
        client.freeze_scan_measurement(**params)
    initial = _remote_block()
    client._accept_udp_block(replace(initial, replay=True))
    with pytest.raises(ScanAcquisitionError, match="replaying"):
        client.freeze_scan_measurement(**params)
    client._accept_udp_block(replace(initial, discontinuity=True, change_reason="configuration_change"))
    settings = client.freeze_scan_measurement(**params)
    client._accept_udp_block(replace(initial, discontinuity=True, change_reason="sample_gap"))
    client.validate_scan_measurement(settings)  # no integration in progress
    client._accept_udp_block(replace(initial, rf_revision=11))
    with pytest.raises(ScanAcquisitionError, match="changed"):
        client.validate_scan_measurement(settings)
    client._check_udp_interruption(monotonic() + 1)
    with pytest.raises(ScanAcquisitionError, match="Waiting for live"):
        client.freeze_scan_measurement(**params)


def test_udp_interruption_preserves_frozen_scan_until_a_real_reconfiguration(no_soapy_access, monkeypatch):
    client = _udp_client()
    monkeypatch.setattr(type(client), "running", property(lambda _self: True))
    block = _remote_block()
    client._accept_udp_block(block)
    settings = client.freeze_scan_measurement(bandwidth_hz=25_000, band_offset_hz=0, integration_s=0, metric="band_power")

    client._check_udp_interruption(monotonic() + 1)
    client.validate_scan_measurement(settings)
    client._accept_udp_block(replace(block, sequence=4, first_sample_index=2048))
    client.validate_scan_measurement(settings)
    client._accept_udp_block(replace(block, replay=True))
    with pytest.raises(ScanAcquisitionError, match="replaying"):
        client.validate_scan_measurement(settings)


def test_live_udp_scan_integrates_new_iq_and_retries_one_lost_packet(no_soapy_access, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    client = _udp_client()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve:
        reserve.bind(("127.0.0.1", 0))
        address = reserve.getsockname()
    client.configure_udp_source(*address)
    sequence = 0
    header = struct.Struct(">4sBBHHBBIQQQQIIQII")

    def send(amplitude):
        nonlocal sequence
        samples = np.full(512, amplitude, dtype="<c8").tobytes()
        packet = header.pack(b"SDBU", 2, 2, 0, 72, 0, 0, 7, 1, sequence, sequence * 512,
                             0, 10, 96_000, 1_420_000_000, 512, 0) + samples
        sender.sendto(packet, address)
        sequence += 1
        app.processEvents()
        sleep(0.004)

    try:
        client.start()
        deadline = monotonic() + 2
        while (client._udp_receiver is None or not client._udp_receiver.address) and monotonic() < deadline:
            sleep(0.005)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender, ThreadPoolExecutor(1) as worker:
            while not client.snapshot_state()["scan_available"] and monotonic() < deadline:
                send(0.9)
            settings = client.freeze_scan_measurement(
                bandwidth_hz=25_000, band_offset_hz=0, integration_s=0.05, metric="band_power",
            )
            assert settings.time_source == UDP_RECEIVE_CLOCK

            def acquire(config):
                return asdict(client.measure_scan_point(
                    settings, not_before_monotonic=config["_scan_settled_monotonic_s"],
                    cancel_requested=lambda: False,
                ))

            session = ScanSession(measure=acquire)
            values = []
            for amplitude in (0.25, 0.5):
                settled = monotonic()
                measurement = worker.submit(
                    session._measure_point, {"az": 0.0, "el": 0.0}, {"settle_s": 0},
                )
                inject_loss = not values
                while not measurement.done() and monotonic() - settled < 3:
                    point = client._scan_point
                    if inject_loss and point is not None and point._started is not None:
                        sequence += 1
                        inject_loss = False
                    send(0.9 if inject_loss else amplitude)
                sample = measurement.result(timeout=2)
                assert sample.get("attempts", 1) == (1 if values else 2)
                result = sample["iq_evidence"]
                assert result["started_monotonic"] >= settled + 0.1
                assert result["ended_monotonic"] >= result["started_monotonic"] + settings.integration_s
                assert result["sample_count"] >= settings.sample_count
                assert result["sample_count"] == result["fft_windows"] * settings.fft_size
                values.append(sample["value"])
            assert client.snapshot_state()["udp_stats"]["lost_packets"] == 1
            assert values[1] - values[0] == pytest.approx(6.0206, abs=0.01)
    finally:
        client.close()


def test_soapy_timeout_does_not_fabricate_iq(monkeypatch):
    monkeypatch.setattr(sdr_client, "SoapySDR", None)
    client = sdr_client.SdrClient()
    client.mode = "hardware"
    client._stream = object()
    client._sdr = SimpleNamespace(readStream=lambda *args, **kwargs: SimpleNamespace(ret=client._timeout_code))
    assert client._read_next_block() is None
    assert client._latest_iq_copy() is None
    assert client._perf_timeouts == 1


def test_live_loopback_source_produces_fft_and_releases_socket_on_mode_change(no_soapy_access, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]

    client = _udp_client()
    assert client.configure_udp_source("127.0.0.1", port)

    def wait_for(check):
        stop = monotonic() + 2
        while monotonic() < stop:
            app.processEvents()
            if check():
                return True
            sleep(0.01)
        return False

    try:
        client.start()
        assert wait_for(lambda: client._udp_receiver is not None and client._udp_receiver.address is not None)
        client.iq_timing.start()
        header = struct.Struct(">4sBBHHBBIQQQQIIQII")
        samples = np.full(128, 0.25j, dtype="<c8").tobytes()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            for sequence in range(8):
                packet = header.pack(
                    b"SDBU", 2, 2, 3, 72, 1, 0, 7, 1, sequence, sequence * 128, round(sequence * 128e9 / 96_000),
                    10, 96_000, 1_420_000_000, 128, 0,
                ) + samples
                sender.sendto(packet, ("127.0.0.1", port))
        assert wait_for(lambda: client.data_storage.y is not None)
        assert wait_for(lambda: sum(row.event == "iq" for row in client.iq_timing.rows()) == 8)
        assert client.snapshot_state()["udp_stats"]["delivered_packets"] == 8
        assert client.snapshot_state()["udp_metadata"]["sample_format"] == "CF32"
        rows = tuple(row for row in client.iq_timing.rows() if row.event == "iq")
        assert [row.block.first_sample_index for row in rows] == list(range(0, 1024, 128))
        assert rows[0].block.hardware_timestamp
        assert rows[0].block.clock_domain == "device_relative"
        assert rows[0].block.timestamp_ns == 0
        assert rows[0].block.received_monotonic_ns > 0
        assert not client.snapshot_state()["precision_scan_available"]

        assert client.set_source_mode("simulation")
        assert client.iq_timing.status().reason == "stream_stopped"
        assert not client.running
        assert client.data_storage.y is None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as bound_again:
            bound_again.bind(("127.0.0.1", port))
    finally:
        client.close()
