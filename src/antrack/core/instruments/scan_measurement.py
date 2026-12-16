"""Bounded integration over one settled position and a timed SDR stream."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import math
import threading
import time

import numpy as np

from antrack.core.dsp import compute_power_spectrum_db, frequency_axis, make_window
from antrack.core.dsp.snr import db_to_linear_power, linear_power_to_db
from antrack.core.instruments.iq_sources import ESTIMATED_SCAN_CLOCKS, IQRead
from antrack.core.instruments.iq_timing import BlockTiming


MIN_SCAN_FFT_WINDOWS = 3
MAX_SCAN_FFT_SIZE = 262_144
MAX_SCAN_INTEGRATION_S = 30.0
_MAX_PENDING_SAMPLES = 8_388_608  # 64 MiB of complex64 independent of integration time.
_CHECK_INTERVAL_S = 0.020
# Drain both queued bursts and slow arrivals. This reduces buffer carry-over,
# but cannot turn a receiver clock into a hardware acquisition timestamp.
RECEIVE_GUARD_S = 0.1
RETRYABLE_SCAN_READ_ERRORS = frozenset({
    "source_timeout", "stream_error", "overflow", "timeout", "packet_gap", "discontinuity",
})


class ScanAcquisitionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ScanMeasurementSettings:
    generation: int
    time_source: str
    metric: str
    bandwidth_hz: float
    band_offset_hz: float
    integration_s: float
    sample_rate_hz: float
    center_frequency_hz: float
    fft_size: int
    fft_window: str
    noise_floor_ref_db: float

    @property
    def fft_windows(self) -> int:
        return max(MIN_SCAN_FFT_WINDOWS, math.ceil(self.integration_s * self.sample_rate_hz / self.fft_size))

    @property
    def sample_count(self) -> int:
        return self.fft_windows * self.fft_size

    @property
    def timeout_s(self) -> float:
        # Allow for frame rounding, scheduling, and FFT processing.
        guard = RECEIVE_GUARD_S if self.time_source in ESTIMATED_SCAN_CLOCKS else 0.0
        return guard + max(1.0, 2.0 * self.sample_count / self.sample_rate_hz + 0.5)


@dataclass(frozen=True, slots=True)
class ScanIQMeasurement:
    value: float
    started_monotonic: float
    ended_monotonic: float
    sample_count: int
    fft_windows: int
    time_source: str
    band_power_db: float
    snr_db: float
    first_block: BlockTiming | None = None
    last_block: BlockTiming | None = None


class ScanIQCollector:
    """Accept consecutive blocks from the reader and compute FFTs on the scan worker."""

    def __init__(self, settings: ScanMeasurementSettings, opened_monotonic: float) -> None:
        self.settings = settings
        self.opened_monotonic = opened_monotonic
        self._deadline = opened_monotonic + settings.timeout_s
        self._condition = threading.Condition()
        self._pending: deque[np.ndarray] = deque()
        self._pending_samples = 0
        self._received = 0
        self._next_sample_index: int | None = None
        self._error: ScanAcquisitionError | None = None
        self._started: float | None = None
        self._ended: float | None = None
        self._first_block: BlockTiming | None = None
        self._last_block: BlockTiming | None = None
        self._receive_timed = settings.time_source in ESTIMATED_SCAN_CLOCKS
        self._target_samples = None if self._receive_timed and settings.integration_s > 0 else settings.sample_count
        self._discard_samples = math.ceil(settings.sample_rate_hz * RECEIVE_GUARD_S)

    def fail(self, code: str, message: str) -> None:
        with self._condition:
            if self._error is None:
                self._error = ScanAcquisitionError(code, message)
                self._condition.notify_all()

    def notify_packet_gap(self) -> None:
        with self._condition:
            # No FFT spans a gap while draining or once all IQ is in hand.
            if self._received > 0 and self._received != self._target_samples:
                self.fail("packet_gap", "SDRBridge UDP lost samples during the scan point.")

    def offer(self, block: IQRead) -> None:
        with self._condition:
            if self._error is not None or self._received == self._target_samples:
                return
            started = block.capture_started_monotonic
            ended = block.capture_ended_monotonic
            sample_index = block.first_sample_index
            if self._receive_timed:
                received = block.received_monotonic
                if received is None or not math.isfinite(received):
                    self.fail("missing_receive_time", "The SDR block has no local reception time.")
                    return
                if received < self.opened_monotonic + RECEIVE_GUARD_S or self._discard_samples > 0:
                    if self._started is not None:
                        self.fail("discontinuity", "A delayed SDR packet crossed the scan window boundary.")
                    elif received >= self.opened_monotonic:
                        self._discard_samples -= int(block.samples.size)
                    return
                # SDBU reorders by sample index. Ordered blocks may have arrived
                # in reverse order, or in one burst with identical host times.
                started = received if self._ended is None else self._ended
                ended = max(started, received)
            if (started is None or ended is None or sample_index is None
                    or not math.isfinite(started) or not math.isfinite(ended)
                    or started > ended or sample_index < 0):
                self.fail("missing_capture_time", "The SDR block has no verified capture timing.")
                return
            if started < self.opened_monotonic and self._started is None:
                return
            if self._ended is not None and (started < self._ended or sample_index != self._next_sample_index):
                self.fail("discontinuity", "The SDR stream repeated or skipped samples during the scan point.")
                return
            if ended > self._deadline:
                self.fail("timeout", "The SDR did not supply enough fresh samples before the scan deadline.")
                return
            samples = block.samples
            if samples.ndim != 1 or samples.size == 0:
                self.fail("invalid_samples", "The SDR delivered an invalid IQ block during the scan point.")
                return
            if (self._target_samples is None and self._started is not None
                    and ended >= self._started + self.settings.integration_s):
                # Include this block in a complete FFT even if a receive burst
                # already supplied enough samples before the duration elapsed.
                next_fft_boundary = (self._received // self.settings.fft_size + 1) * self.settings.fft_size
                self._target_samples = max(self.settings.sample_count, next_fft_boundary)
            count = int(samples.size)
            if self._target_samples is not None:
                count = min(count, self._target_samples - self._received)
            if self._pending_samples + count > _MAX_PENDING_SAMPLES:
                self.fail("overflow", "The scan IQ buffer overflowed before the point could be measured.")
                return
            self._pending.append(samples if count == samples.size else samples[:count].copy())
            self._pending_samples += count
            self._received += count
            self._next_sample_index = sample_index + int(samples.size)
            if self._started is None:
                self._started = started
                self._first_block = BlockTiming.from_block(block)
            if self._received == self._target_samples:
                self._last_block = BlockTiming.from_block(block)
            self._ended = ended
            self._condition.notify()

    def _next_block(self) -> np.ndarray | None:
        with self._condition:
            if self._error is not None:
                raise self._error
            remaining_s = self._deadline - time.monotonic()
            if remaining_s <= 0.0:
                raise ScanAcquisitionError("timeout", "The SDR did not supply enough fresh samples before the scan deadline.")
            if not self._pending:
                self._condition.wait(min(remaining_s, _CHECK_INTERVAL_S))
                return None
            samples = self._pending.popleft()
            self._pending_samples -= int(samples.size)
            return samples

    def integrate(self, check_point: Callable[[], None]) -> ScanIQMeasurement:
        settings = self.settings
        buffer = np.empty(settings.fft_size, dtype=np.complex64)
        spectrum_sum = np.zeros(settings.fft_size, dtype=np.float64)
        window = make_window(settings.fft_size, settings.fft_window)
        window_power = float(np.sum(window)) ** 2
        windows_done = 0
        filled = 0
        next_check = 0.0
        while True:
            now = time.monotonic()
            if now >= next_check:
                check_point()
                next_check = now + _CHECK_INTERVAL_S
            samples = self._next_block()
            if samples is None:
                continue
            if not np.isfinite(samples).all():
                raise ScanAcquisitionError("invalid_samples", "The SDR delivered non-finite IQ samples.")
            offset = 0
            while offset < samples.size:
                count = min(int(samples.size) - offset, settings.fft_size - filled)
                buffer[filled:filled + count] = samples[offset:offset + count]
                filled += count
                offset += count
                if filled == settings.fft_size:
                    spectrum_db = compute_power_spectrum_db(buffer, settings.fft_size, window, window_power)
                    spectrum_sum += db_to_linear_power(spectrum_db)
                    windows_done += 1
                    filled = 0
                    check_point()
            with self._condition:
                if windows_done * settings.fft_size == self._target_samples:
                    break

        with self._condition:
            if self._error is not None:
                raise self._error
            if time.monotonic() > self._deadline:
                raise ScanAcquisitionError("timeout", "The scan point exceeded the SDR integration budget.")
            assert self._started is not None and self._ended is not None
            started, ended = self._started, self._ended
        band_power_db, snr_db = _scan_metrics(spectrum_sum / windows_done, settings)
        value = band_power_db if settings.metric == "band_power" else snr_db
        if not math.isfinite(value):
            raise ScanAcquisitionError("invalid_measurement", "The fresh IQ did not produce a finite scan measurement.")
        check_point()
        return ScanIQMeasurement(
            value=value,
            started_monotonic=started,
            ended_monotonic=ended,
            sample_count=windows_done * settings.fft_size,
            fft_windows=windows_done,
            time_source=settings.time_source,
            band_power_db=band_power_db,
            snr_db=snr_db,
            first_block=self._first_block,
            last_block=self._last_block,
        )


def _scan_metrics(spectrum: np.ndarray, settings: ScanMeasurementSettings) -> tuple[float, float]:
    freqs = frequency_axis(settings.fft_size, settings.sample_rate_hz, 0.0)
    half_bandwidth = settings.bandwidth_hz / 2.0
    mask = np.abs(freqs - settings.band_offset_hz) <= half_bandwidth
    if not np.any(mask):
        mask[np.argmin(np.abs(freqs - settings.band_offset_hz))] = True
    band = spectrum[mask]
    band_power_db = float(linear_power_to_db(np.sum(band)))
    peak_db = float(linear_power_to_db(np.max(band)))
    if settings.metric == "snr_absolute":
        noise_floor_db = settings.noise_floor_ref_db
    else:
        noise_floor_db = float(linear_power_to_db(np.median(spectrum)))
    return band_power_db, peak_db - noise_floor_db
