import math
from dataclasses import replace
from threading import Thread
from time import monotonic

import numpy as np
import pytest

from antrack.core.instruments import scan_measurement, sdr_client
from antrack.core.instruments.iq_sources import (
    IQRead, LocalIQSource, SIMULATION_CLOCK, SOAPY_READ_CLOCK, UDP_RECEIVE_CLOCK,
)
from antrack.core.instruments.scan_measurement import (
    ScanAcquisitionError,
    ScanIQCollector,
    ScanMeasurementSettings,
)


def _settings(metric="band_power"):
    return ScanMeasurementSettings(
        generation=0,
        time_source=SIMULATION_CLOCK,
        metric=metric,
        bandwidth_hz=64,
        band_offset_hz=0,
        integration_s=0,
        sample_rate_hz=1024,
        center_frequency_hz=1_420_000_000,
        fft_size=16,
        fft_window="rectangular",
        noise_floor_ref_db=-100,
    )


def _timed_iq(samples, stamp, first_sample):
    return IQRead(
        np.asarray(samples, dtype=np.complex64),
        capture_started_monotonic=stamp,
        capture_ended_monotonic=stamp + 0.001,
        first_sample_index=first_sample,
    )


@pytest.mark.parametrize(("metric", "expected"), [("band_power", 0.0), ("snr_absolute", 100.0)])
def test_integrates_only_exact_fresh_samples_through_complete_windows(metric, expected):
    opened = monotonic() - 0.05
    point = ScanIQCollector(_settings(metric), opened)
    point.offer(_timed_iq(np.full(48, 50), opened - 0.0005, 0))
    point.offer(_timed_iq(np.ones(18), opened + 0.001, 48))
    point.offer(_timed_iq(np.r_[np.ones(30), np.full(5, 100)], opened + 0.003, 66))
    result = point.integrate(lambda: None)
    assert result.value == pytest.approx(expected)
    assert result.started_monotonic == opened + 0.001
    assert result.ended_monotonic == pytest.approx(opened + 0.004, abs=1e-6, rel=0)
    assert result.sample_count == 48
    assert result.fft_windows == 3
    assert result.first_block.first_sample_index == 48
    assert result.last_block.first_sample_index == 66
    assert result.first_block.clock_domain == "simulation_monotonic"


@pytest.mark.parametrize("next_index", [0, 17])
def test_duplicate_or_missing_samples_invalidate_point(next_index):
    opened = monotonic() - 0.05
    point = ScanIQCollector(_settings(), opened)
    point.offer(_timed_iq(np.ones(16), opened + 0.001, 0))
    point.offer(_timed_iq(np.ones(32), opened + 0.003, next_index))
    with pytest.raises(ScanAcquisitionError) as failure:
        point.integrate(lambda: None)
    assert failure.value.code == "discontinuity"


def test_timeout_overflow_and_missing_capture_time_are_distinct(monkeypatch):
    settings = _settings()
    opened = monotonic() - 0.05
    expired = ScanIQCollector(settings, opened - settings.timeout_s)
    with pytest.raises(ScanAcquisitionError) as pending:
        expired.integrate(lambda: None)
    assert pending.value.code == "timeout"

    untimed = ScanIQCollector(settings, opened)
    untimed.offer(IQRead(np.ones(16, np.complex64)))
    with pytest.raises(ScanAcquisitionError) as missing_time:
        untimed.integrate(lambda: None)
    assert missing_time.value.code == "missing_capture_time"

    monkeypatch.setattr(scan_measurement, "_MAX_PENDING_SAMPLES", 16)
    overflow = ScanIQCollector(settings, opened)
    overflow.offer(_timed_iq(np.ones(18), opened + 0.001, 0))
    with pytest.raises(ScanAcquisitionError) as overrun:
        overflow.integrate(lambda: None)
    assert overrun.value.code == "overflow"


def test_soapy_without_verified_time_cannot_open_precision_window(monkeypatch):
    monkeypatch.setattr(sdr_client, "SoapySDR", None)
    client = sdr_client.SdrClient(settings={"SDR": {"source_mode": "soapy"}})
    assert client.snapshot_state()["precision_scan_available"] is False
    with pytest.raises(ScanAcquisitionError) as error:
        client.freeze_scan_measurement(
            bandwidth_hz=25_000, band_offset_hz=0, integration_s=0.1, metric="band_power",
        )
    assert error.value.code == "unverified_source"


@pytest.mark.parametrize("clock", [UDP_RECEIVE_CLOCK, SOAPY_READ_CLOCK])
def test_receive_guard_requires_both_elapsed_time_and_discarded_samples(clock):
    opened = monotonic() - 0.4
    settings = replace(_settings(), time_source=clock)
    point = ScanIQCollector(settings, opened)

    def offer(offset, index, count, value):
        point.offer(IQRead(np.full(count, value, np.complex64), first_sample_index=index,
                           received_monotonic=opened + offset))

    offer(-0.1, 0, 256, 100)  # pre-open backlog cannot satisfy the guard
    offer(0.11, 256, 103, 100)  # a slow block arriving after the time guard
    point.notify_packet_gap()
    offer(0.12, 359, 24, 1)
    offer(0.115, 383, 24, 1)  # already reordered by SDBU sample index
    point.notify_packet_gap()
    result = point.integrate(lambda: None)
    assert result.value == pytest.approx(0.0)
    assert result.started_monotonic == opened + 0.12
    assert result.ended_monotonic >= result.started_monotonic

    point = ScanIQCollector(settings, opened)
    offer(0.01, 0, 1024, 100)
    offer(0.02, 1024, 1024, 100)  # buffered burst must still wait for the clock
    offer(0.11, 2048, 48, 1)
    assert point.integrate(lambda: None).value == pytest.approx(0.0)


@pytest.mark.parametrize("clock", [UDP_RECEIVE_CLOCK, SOAPY_READ_CLOCK])
def test_receive_timed_scan_averages_through_the_selected_duration(clock):
    settings = replace(_settings(), time_source=clock, integration_s=2.0)
    opened = monotonic() - 2.4
    point = ScanIQCollector(settings, opened)
    point.offer(IQRead(np.full(128, 100, np.complex64), first_sample_index=0,
                       received_monotonic=opened + 0.11))
    started = opened + 0.15
    point.offer(IQRead(np.ones(settings.sample_count, np.complex64), first_sample_index=128,
                       received_monotonic=started))
    point.offer(IQRead(np.full(settings.fft_size, 4, np.complex64),
                       first_sample_index=128 + settings.sample_count,
                       received_monotonic=started + settings.integration_s + 0.01))
    point.notify_packet_gap()

    result = point.integrate(lambda: None)
    assert result.started_monotonic == started
    assert result.ended_monotonic - result.started_monotonic >= settings.integration_s
    assert result.sample_count == settings.sample_count + settings.fft_size
    assert result.fft_windows == settings.fft_windows + 1
    assert result.value == pytest.approx(10 * math.log10((settings.fft_windows + 16) / result.fft_windows))


def test_packet_gap_invalidates_fast_burst_before_integration_duration():
    settings = replace(_settings(), time_source=UDP_RECEIVE_CLOCK, integration_s=2.0)
    opened = monotonic() - 0.3
    point = ScanIQCollector(settings, opened)
    point.offer(IQRead(np.ones(128, np.complex64), first_sample_index=0,
                       received_monotonic=opened + 0.11))
    point.offer(IQRead(np.ones(settings.sample_count, np.complex64), first_sample_index=128,
                       received_monotonic=opened + 0.15))
    point.notify_packet_gap()

    with pytest.raises(ScanAcquisitionError, match="lost samples"):
        point.integrate(lambda: None)


def test_soapy_reads_have_local_reception_time_only(monkeypatch):
    source = LocalIQSource(lambda: np.ones(16, np.complex64))
    first, second = source.read(), source.read()
    assert first.first_sample_index == 0 and second.first_sample_index == 16
    assert first.received_monotonic <= second.received_monotonic
    assert first.capture_started_monotonic is first.capture_ended_monotonic is None
    monkeypatch.setattr(sdr_client, "SoapySDR", None)
    client = sdr_client.SdrClient(settings={"SDR": {"source_mode": "soapy"}})
    client.mode = "hardware"
    assert not client.snapshot_state()["scan_available"]
    client._cache_iq_block(first.samples)
    assert client.snapshot_state()["scan_available"]
    assert not client.snapshot_state()["precision_scan_available"]
    settings = client.freeze_scan_measurement(
        bandwidth_hz=25_000, band_offset_hz=0, integration_s=0.1, metric="band_power",
    )
    assert settings.time_source == SOAPY_READ_CLOCK
    monkeypatch.setattr(type(client), "running", property(lambda _self: True))
    client.validate_scan_measurement(settings)
    client._reset_if_iq_exists()
    assert not client.snapshot_state()["scan_available"]
    client.validate_scan_measurement(settings)
    client._cache_iq_block(first.samples)
    client.validate_scan_measurement(settings)
    old_gain = client.rf_gain
    client.update_rf_gain(old_gain + 1)
    client.update_rf_gain(old_gain)
    with pytest.raises(ScanAcquisitionError, match="changed"):
        client.validate_scan_measurement(settings)


def test_running_simulation_and_frozen_generation():
    client = sdr_client.SdrClient(settings={"SDR": {"source_mode": "simulation"}})
    client._thread = Thread(target=client._stream_loop, daemon=True)
    client._thread.start()
    try:
        settings = client.freeze_scan_measurement(
            bandwidth_hz=25_000, band_offset_hz=120_000, integration_s=0.06, metric="band_power",
        )
        settled = monotonic()
        result = client.measure_scan_point(settings, not_before_monotonic=settled, cancel_requested=lambda: False)
        assert settled <= result.started_monotonic <= result.ended_monotonic <= monotonic()
        assert math.isfinite(result.snr_db)
        assert result.sample_count == settings.fft_size * result.fft_windows
        assert result.sample_count >= settings.sample_rate_hz * settings.integration_s
        assert result.time_source == SIMULATION_CLOCK

        with pytest.raises(ScanAcquisitionError) as cancelled:
            client.measure_scan_point(settings, not_before_monotonic=settled, cancel_requested=lambda: True)
        assert cancelled.value.code == "cancelled"

        pose_checks = 0

        def check_pose():
            nonlocal pose_checks
            pose_checks += 1
            if pose_checks == 3:
                raise RuntimeError("Antenna moved")

        with pytest.raises(RuntimeError, match="Antenna moved"):
            client.measure_scan_point(
                settings, not_before_monotonic=settled, cancel_requested=lambda: False, validate_pose=check_pose,
            )
        recovered = client.measure_scan_point(settings, not_before_monotonic=settled, cancel_requested=lambda: False)
        assert recovered.started_monotonic >= result.ended_monotonic

        client.set_center_frequency(client.center_freq + 100_000)
        with pytest.raises(ScanAcquisitionError) as retuned:
            client.measure_scan_point(settings, not_before_monotonic=settled, cancel_requested=lambda: False)
        assert retuned.value.code == "stream_changed"
    finally:
        client.close()
