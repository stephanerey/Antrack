"""Read recorded telemetry into a seekable, read-only replay."""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from dataclasses import dataclass, field
from math import isfinite
from os import SEEK_END, fstat
from pathlib import Path
from typing import BinaryIO

from antrack.core.telemetry import TelemetryEvent, _decode_event, _iter_session_records


@dataclass(frozen=True, slots=True)
class ReplaySnapshot:
    position_s: float
    events: dict[str, TelemetryEvent]


@dataclass(slots=True)
class _Timeline:
    positions: array = field(default_factory=lambda: array("d"))
    offsets: array = field(default_factory=lambda: array("Q"))


def _file_revision(handle: BinaryIO) -> tuple[int, int, int, int]:
    stat = fstat(handle.fileno())
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


class ReplaySession:
    """Index record offsets without keeping the recorded payloads in memory."""

    def __init__(self, path: Path, *, cancelled: Callable[[], bool] | None = None) -> None:
        if cancelled is not None and cancelled():
            raise CancelledError()
        path = path.resolve()
        self.path = path
        self._timelines: dict[str, _Timeline] = {}
        first: TelemetryEvent | None = None
        last_monotonic = 0.0
        last_sequence = 0
        self.missing_events = 0
        session_closed = False

        with path.open("rb") as handle:
            self._revision = _file_revision(handle)
            for offset, event in _iter_session_records(handle, path):
                if cancelled is not None and cancelled():
                    raise CancelledError()
                if first is None:
                    first = event
                elif event.received_monotonic < last_monotonic:
                    raise ValueError(f"{path}: received monotonic time decreased at event {event.sequence}")
                position_s = event.received_monotonic - first.received_monotonic
                if not isfinite(position_s):
                    raise ValueError(f"{path}: invalid replay time at event {event.sequence}")
                timeline = self._timelines.get(event.kind)
                if timeline is None:
                    timeline = _Timeline()
                    self._timelines[event.kind] = timeline
                timeline.positions.append(position_s)
                timeline.offsets.append(offset)
                self.missing_events += event.sequence - last_sequence - 1
                last_sequence = event.sequence
                last_monotonic = event.received_monotonic
                if event.kind == "session":
                    session_closed = event.valid and event.payload.get("state") == "closed"

            self._check_revision(handle)
            if first is None:
                raise ValueError(f"{path}: no complete telemetry events")
            handle.seek(-1, SEEK_END)
            self.ended_cleanly = session_closed and handle.read(1) == b"\n"
            self._check_revision(handle)

        self.session_id = first.session_id
        self.started_at = first.received_at
        self.origin_monotonic = first.received_monotonic
        self.duration_s = last_monotonic - first.received_monotonic

    def _check_revision(self, handle: BinaryIO) -> None:
        if _file_revision(handle) != self._revision:
            raise ValueError(f"Session file changed: {self.path}. Reopen the recording.")

    def snapshot_at(self, position_s: float) -> ReplaySnapshot:
        """Seek to the clamped time and read the latest event of each kind."""
        if not isfinite(position_s):
            raise ValueError("Replay position must be finite")
        position_s = min(max(0.0, position_s), self.duration_s)
        events: dict[str, TelemetryEvent] = {}
        with self.path.open("rb") as handle:
            self._check_revision(handle)
            for kind, timeline in self._timelines.items():
                index = bisect_right(timeline.positions, position_s) - 1
                if index >= 0:
                    handle.seek(timeline.offsets[index])
                    events[kind] = _decode_event(handle.readline())
            self._check_revision(handle)
        return ReplaySnapshot(position_s, events)

    def events_between(
        self,
        start_s: float,
        end_s: float,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[TelemetryEvent]:
        """Read an inclusive interval in sequence order without reopening the index."""
        if not isfinite(start_s) or not isfinite(end_s) or start_s > end_s:
            raise ValueError("Replay interval must have finite and ordered endpoints")
        if cancelled is not None and cancelled():
            raise CancelledError()
        start_offsets = []
        for timeline in self._timelines.values():
            index = bisect_left(timeline.positions, start_s)
            if index < len(timeline.positions) and timeline.positions[index] <= end_s:
                start_offsets.append(timeline.offsets[index])
        with self.path.open("rb") as handle:
            self._check_revision(handle)
            if start_offsets:
                handle.seek(min(start_offsets))
                for _, event in _iter_session_records(handle, self.path):
                    if cancelled is not None and cancelled():
                        raise CancelledError()
                    if event.received_monotonic - self.origin_monotonic > end_s:
                        break
                    yield event
            self._check_revision(handle)
