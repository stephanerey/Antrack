"""Analyze a single stable RF power step in a saved IQ timing trace."""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np

from antrack.core.instruments.iq_timing import BlockTiming, TimingRow


_MAX_TRACE_BYTES = 32 * 1024**2
_MAX_TRACE_ROWS = 50_000
_MIN_STABLE_BLOCKS = 8


@dataclass(frozen=True, slots=True)
class StepAnalysis:
    status: str
    reason: str
    sample_rows: int
    before_dbfs: float | None = None
    after_dbfs: float | None = None
    change_db: float | None = None
    before_receive_ns: int | None = None
    after_receive_ns: int | None = None
    after_sample_index: int | None = None
    source_timestamp_ns: int | None = None
    source_clock_domain: str | None = None
    reference_ns: int | None = None
    arrival_offset_ms: float | None = None
    receive_basis: str | None = None


def receiver_stamp_ns(row: TimingRow) -> int:
    received = row.block.received_monotonic_ns
    return row.read_completed_monotonic_ns if received is None else received


def _identity(row: TimingRow) -> tuple:
    return (
        row.source, row.stream_id, row.epoch, row.rf_revision, row.sample_rate_hz,
        row.center_frequency_hz, row.block.clock_domain, row.block.hardware_timestamp,
    )


def _continuous_trace(rows: Sequence[TimingRow]) -> str | None:
    first = rows[0]
    # The first UDP read can start before the receiver establishes its epoch.
    generation = rows[1].generation if first.change_reason == "start" else first.generation
    for previous, row in zip(rows, rows[1:]):
        if _identity(row) != _identity(first) or row.generation != generation:
            return "The stream, RF settings or clock domain changed during the trace."
        if row.discontinuity:
            return "The IQ stream reports a gap or a discontinuity."
        start = row.block.first_sample_index
        last = previous.block.first_sample_index
        if start is None or last is None or start != last + previous.block.sample_count:
            return "The IQ sample indexes are incomplete or discontinuous."
        if receiver_stamp_ns(row) < receiver_stamp_ns(previous):
            return "The receive timestamps go backwards within the IQ sequence."
    return None


def analyze_iq_step(
    rows: Sequence[TimingRow], *, reference_monotonic_ns: int | None = None,
) -> StepAnalysis:
    """Locate a sustained step and optionally compare its arrival with a local marker."""
    if reference_monotonic_ns is not None and (
        type(reference_monotonic_ns) is not int or reference_monotonic_ns < 0
    ):
        raise ValueError("Enter the receiver reference as a non-negative integer in nanoseconds.")
    iq_indexes = [index for index, row in enumerate(rows) if row.event == "iq"]
    count = len(iq_indexes)
    if count < 2 * _MIN_STABLE_BLOCKS:
        return StepAnalysis("unresolved", "Record at least eight IQ blocks at each RF level.", count)
    trace = rows[iq_indexes[0]:iq_indexes[-1] + 1]
    if len(trace) != count:
        return StepAnalysis("unresolved", "A read or an overflow interrupted the IQ trace.", count)
    if any(row.replay for row in trace):
        return StepAnalysis("unresolved", "The trace came from a replay. Record the step on a live input.", count)
    if any(
        row.block.sample_count < 1 or row.average_power_dbfs is None or not math.isfinite(row.average_power_dbfs)
        for row in trace
    ):
        return StepAnalysis("unresolved", "One or more IQ blocks have no valid mean power.", count)
    if problem := _continuous_trace(trace):
        return StepAnalysis("unresolved", problem, count)
    has_receive_times = trace[0].block.received_monotonic_ns is not None
    if any((row.block.received_monotonic_ns is not None) != has_receive_times for row in trace):
        return StepAnalysis("unresolved", "The local timing basis changed within the trace.", count)

    if reference_monotonic_ns is not None and not (
        receiver_stamp_ns(trace[0]) <= reference_monotonic_ns <= receiver_stamp_ns(trace[-1])
    ):
        raise ValueError("The receiver reference is outside the recorded time window.")

    power = np.array([row.average_power_dbfs for row in trace], dtype=np.float64)
    wing = max(_MIN_STABLE_BLOCKS, count // 5)
    first, last = power[:wing], power[-wing:]
    start_level, end_level = float(np.median(first)), float(np.median(last))
    delta = end_level - start_level
    scatter = max(np.median(np.abs(first - start_level)), np.median(np.abs(last - end_level)))
    if abs(delta) < max(3.0, 8.0 * 1.4826 * scatter):
        return StepAnalysis("unresolved", "The trace needs two stable RF levels separated by at least 3 dB.", count)

    # A five-block median removes isolated power spikes. The crossing of the
    # two-level midpoint is an arrival marker at block resolution.
    windows = np.lib.stride_tricks.sliding_window_view(np.pad(power, (2, 2), mode="edge"), 5)
    normalized = (np.median(windows, axis=-1) - start_level) / delta
    after = normalized >= 0.5
    switches = np.flatnonzero(after[1:] != after[:-1]) + 1
    if len(switches) != 1 or after[0]:
        return StepAnalysis("unresolved", "The trace does not contain one sustained RF step.", count)
    crossing = int(switches[0])
    if min(crossing, count - crossing) < _MIN_STABLE_BLOCKS:
        return StepAnalysis("unresolved", "The step is too close to the start or end of the trace.", count)

    before_dbfs, after_dbfs = float(np.median(power[:crossing])), float(np.median(power[crossing:]))
    final_delta = after_dbfs - before_dbfs
    tolerance = max(0.30, abs(final_delta) * 0.20)
    if (
        abs(final_delta) < 3.0
        or np.quantile(np.abs(power[:crossing] - before_dbfs), 0.9) > tolerance
        or np.quantile(np.abs(power[crossing:] - after_dbfs), 0.9) > tolerance
    ):
        return StepAnalysis("unresolved", "The RF levels did not stay stable before and after the step.", count)

    previous, changed = trace[crossing - 1], trace[crossing]
    after_ns = receiver_stamp_ns(changed)
    return StepAnalysis(
        "accepted", "", count, before_dbfs, after_dbfs, final_delta,
        before_receive_ns=receiver_stamp_ns(previous), after_receive_ns=after_ns,
        after_sample_index=changed.block.first_sample_index, source_timestamp_ns=changed.block.timestamp_ns,
        source_clock_domain=changed.block.clock_domain, reference_ns=reference_monotonic_ns,
        arrival_offset_ms=(after_ns - reference_monotonic_ns) / 1_000_000
        if reference_monotonic_ns is not None else None,
        receive_basis="local receive" if has_receive_times else "local read completion",
    )


def _integer(row: Mapping[str, str], name: str, *, optional: bool = False) -> int | None:
    value = row[name]
    if not value and optional:
        return None
    digits = value.removeprefix("-") if name == "timestamp_ns" else value
    if not digits.isascii() or not digits.isdecimal():
        raise ValueError(f"{name} must contain an exact decimal integer")
    return int(value)


def _decimal(row: Mapping[str, str], name: str, *, optional: bool = False) -> float | None:
    value = row[name]
    if not value and optional:
        return None
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _flag(row: Mapping[str, str], name: str) -> bool | None:
    value = row[name].casefold()
    if not value:
        return None
    if value not in ("true", "false", "1", "0"):
        raise ValueError(f"{name} must be a Boolean")
    return value in ("true", "1")


def _read_row(row: Mapping[str, str]) -> TimingRow:
    timing = BlockTiming(
        sample_count=_integer(row, "sample_count"),
        first_sample_index=_integer(row, "first_sample_index", optional=True),
        received_monotonic_ns=_integer(row, "received_monotonic_ns", optional=True),
        timestamp_ns=_integer(row, "timestamp_ns", optional=True),
        clock_domain=row["clock_domain"],
        hardware_timestamp=_flag(row, "hardware_timestamp"),
        driver_flags=_integer(row, "driver_flags", optional=True),
        capture_started_monotonic_ns=_integer(row, "capture_started_monotonic_ns", optional=True),
        capture_ended_monotonic_ns=_integer(row, "capture_ended_monotonic_ns", optional=True),
    )
    start = _integer(row, "read_started_monotonic_ns")
    end = _integer(row, "read_completed_monotonic_ns")
    sample_rate_hz = _decimal(row, "sample_rate_hz")
    if start > end or sample_rate_hz <= 0:
        raise ValueError("check the read times and sample rate")
    return TimingRow(
        source=row["source"], generation=_integer(row, "generation"), event=row["event"],
        read_started_monotonic_ns=start, read_completed_monotonic_ns=end, sample_rate_hz=sample_rate_hz,
        center_frequency_hz=_decimal(row, "center_frequency_hz"),
        average_power_dbfs=_decimal(row, "average_power_dbfs", optional=True),
        stream_id=_integer(row, "stream_id", optional=True), epoch=_integer(row, "epoch", optional=True),
        sequence=_integer(row, "sequence", optional=True), rf_revision=_integer(row, "rf_revision", optional=True),
        replay=_flag(row, "replay"), discontinuity=_flag(row, "discontinuity"),
        change_reason=row["change_reason"] or None, block=timing,
    )


def read_iq_timing_csv(path: Path) -> tuple[TimingRow, ...]:
    """Open an Antrack timing export, keeping nanosecond integers exact."""
    if path.stat().st_size > _MAX_TRACE_BYTES:
        raise ValueError("The CSV exceeds the IQ timing trace size limit.")
    required = {field.name for field in (*fields(TimingRow), *fields(BlockTiming))} - {"block"}
    rows = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source, strict=True)
            if not required.issubset(reader.fieldnames or ()):
                raise ValueError("Expected a CSV exported from Antrack IQ Timing.")
            for index, record in enumerate(reader, 2):
                if len(rows) >= _MAX_TRACE_ROWS:
                    raise ValueError("The CSV exceeds the IQ timing trace row limit.")
                if None in record or any(record.get(column) is None for column in required):
                    raise ValueError(f"IQ timing row {index} has an unexpected number of columns.")
                try:
                    rows.append(_read_row(record))
                except (ValueError, OverflowError) as error:
                    raise ValueError(f"IQ timing row {index} is invalid. {error}") from error
    except (csv.Error, UnicodeError) as error:
        raise ValueError("The IQ timing CSV could not be read.") from error
    return tuple(rows)
