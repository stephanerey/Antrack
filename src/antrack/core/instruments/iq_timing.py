"""Short, bounded timing traces for bench measurements of an IQ source."""

from __future__ import annotations

import csv
import math
import time
from dataclasses import dataclass, fields
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from antrack.core.instruments.iq_sources import IQRead


_NANOSECONDS = 1_000_000_000
_DURATION_NS = 5 * _NANOSECONDS
_MAX_ROWS = 50_000


def _ns(seconds: float | None) -> int | None:
    return round(seconds * _NANOSECONDS) if seconds is not None else None


@dataclass(frozen=True, slots=True)
class BlockTiming:
    """Receiver and source clock readings without an assumed relationship."""

    sample_count: int
    first_sample_index: int | None
    received_monotonic_ns: int | None
    timestamp_ns: int | None
    clock_domain: str
    hardware_timestamp: bool | None
    driver_flags: int | None
    capture_started_monotonic_ns: int | None = None
    capture_ended_monotonic_ns: int | None = None

    @classmethod
    def from_block(cls, block: IQRead) -> BlockTiming:
        remote = block.remote
        if remote is not None:
            timestamp_ns = remote.timestamp_ns
            clock_domain = remote.time_domain.name.lower()
            hardware = remote.hardware_timestamp
        elif block.capture_started_monotonic is not None:
            timestamp_ns = _ns(block.capture_started_monotonic)
            clock_domain = "simulation_monotonic"
            hardware = False
        else:
            timestamp_ns = block.driver_timestamp_ns
            clock_domain = "soapy_driver" if timestamp_ns is not None else "unknown"
            hardware = None
        return cls(
            int(block.samples.size), block.first_sample_index,
            _ns(block.received_monotonic), timestamp_ns, clock_domain,
            hardware, block.driver_flags, _ns(block.capture_started_monotonic),
            _ns(block.capture_ended_monotonic),
        )


@dataclass(frozen=True, slots=True)
class TimingRow:
    source: str
    generation: int
    event: str
    read_started_monotonic_ns: int
    read_completed_monotonic_ns: int
    sample_rate_hz: float
    center_frequency_hz: float
    average_power_dbfs: float | None
    stream_id: int | None
    epoch: int | None
    sequence: int | None
    rf_revision: int | None
    replay: bool | None
    discontinuity: bool | None
    change_reason: str | None
    block: BlockTiming


@dataclass(frozen=True, slots=True)
class TimingStatus:
    active: bool
    rows: int
    reason: str
    latest: TimingRow | None


class IQTimingRecorder:
    """Collect metadata and block power only while an operator requests a trace."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._window: tuple[int, int] | None = None
        self._reason = "idle"
        self._rows: list[TimingRow] = []

    def start(self) -> None:
        with self._lock:
            self._rows.clear()
            started = time.monotonic_ns()
            self._window = (started, started + _DURATION_NS)
            self._reason = "recording"

    def stop(self, reason: str = "stopped") -> None:
        with self._lock:
            if self._window is not None:
                self._window = None
                self._reason = reason

    def _expire_locked(self, now_ns: int) -> None:
        if self._window is not None and now_ns >= self._window[1]:
            self._window = None
            self._reason = "complete"

    def status(self) -> TimingStatus:
        with self._lock:
            self._expire_locked(time.monotonic_ns())
            return TimingStatus(
                self._window is not None, len(self._rows), self._reason,
                self._rows[-1] if self._rows else None,
            )

    def rows(self) -> tuple[TimingRow, ...]:
        with self._lock:
            return tuple(self._rows)

    @property
    def recording(self) -> bool:
        return self._window is not None

    def record(
        self,
        started_ns: int,
        ended_ns: int,
        *,
        source: str,
        generation: int,
        sample_rate_hz: float,
        center_frequency_hz: float,
        block: IQRead | None,
        event: str,
    ) -> None:
        window = self._window
        # A blocking read may already be pending when the operator starts the
        # trace. Its completion still belongs to the trace if it falls inside.
        if window is None or not window[0] <= ended_ns < window[1]:
            return
        remote = block.remote if block is not None else None
        avg_dbfs = None
        if block is not None and block.samples.size:
            power = float(np.vdot(block.samples, block.samples).real) / block.samples.size
            if math.isfinite(power) and power > 0.0:
                avg_dbfs = 10.0 * math.log10(power)
        timing = BlockTiming.from_block(block) if block is not None else BlockTiming(
            0, None, None, None, "unknown", None, None,
        )
        row = TimingRow(
            source=source, generation=generation, event=event, read_started_monotonic_ns=started_ns,
            read_completed_monotonic_ns=ended_ns,
            sample_rate_hz=remote.sample_rate_hz if remote is not None else sample_rate_hz,
            center_frequency_hz=remote.center_frequency_hz if remote is not None else center_frequency_hz,
            average_power_dbfs=avg_dbfs,
            stream_id=remote.stream_id if remote is not None else None,
            epoch=remote.epoch if remote is not None else None,
            sequence=remote.sequence if remote is not None else None,
            rf_revision=remote.rf_revision if remote is not None else None,
            replay=remote.replay if remote is not None else None,
            discontinuity=remote.discontinuity if remote is not None else None,
            change_reason=remote.change_reason if remote is not None else None,
            block=timing,
        )
        with self._lock:
            if window is not self._window:
                return
            self._rows.append(row)
            if len(self._rows) >= _MAX_ROWS:
                self._window = None
                self._reason = "row_limit"


def write_timing_csv(path: Path, rows: tuple[TimingRow, ...]) -> None:
    row_columns = [field.name for field in fields(TimingRow) if field.name != "block"]
    block_columns = [field.name for field in fields(BlockTiming)]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow((*row_columns, *block_columns))
        for row in rows:
            writer.writerow((
                *(getattr(row, col) for col in row_columns),
                *(getattr(row.block, col) for col in block_columns),
            ))
