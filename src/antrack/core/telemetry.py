"""Live telemetry snapshots and a bounded, asynchronous session journal."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from enum import Enum
import json
import logging
import math
from pathlib import Path, PurePath
from threading import Condition, Thread
from time import monotonic
from typing import BinaryIO
from uuid import UUID, uuid4


SCHEMA_VERSION = 1

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class TelemetryEvent:
    version: int
    session_id: str
    sequence: int
    received_at: datetime
    received_monotonic: float
    measured_at: datetime | None
    measured_monotonic: float | None
    kind: str
    source: str
    payload: dict[str, JsonValue]
    valid: bool

    def _record(self) -> dict[str, JsonValue]:
        return {
            "version": self.version,
            "session_id": self.session_id,
            "sequence": self.sequence,
            "received_at": self.received_at.isoformat(),
            "received_monotonic": self.received_monotonic,
            "measured_at": self.measured_at.isoformat() if self.measured_at else None,
            "measured_monotonic": self.measured_monotonic,
            "kind": self.kind,
            "source": self.source,
            "payload": self.payload,
            "valid": self.valid,
        }


@dataclass(frozen=True, slots=True)
class TelemetryStatus:
    dropped_events: int
    disk_error: str | None
    pending_events: int
    closed: bool


def _utc(value: datetime) -> datetime:
    """Use UTC for timestamps whose source did not attach a timezone."""
    if value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _finite(value: float | None) -> float | None:
    if value is not None and math.isfinite(value):
        return float(value)
    return None


def _json_value(value: object, depth: int = 0) -> JsonValue:
    # Bound nesting so cyclic or unexpectedly deep input cannot break collection.
    if depth >= 16:
        return None
    if isinstance(value, Enum):
        return _json_value(value.value, depth + 1)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return _finite(value)
    if isinstance(value, (str, PurePath, UUID)):
        return str(value)
    if isinstance(value, datetime):
        return _utc(value).isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {
            str(key): _json_value(item, depth + 1)
            for key, item in value.items()
            if isinstance(key, str)
        }
    if isinstance(value, (tuple, list)):
        return [_json_value(item, depth + 1) for item in value]
    return None


class TelemetryJournal:
    """Keep live state even when the writer is slower than the producers or fails.

    When the queue fills, discard the oldest queued event and retain the most
    recent events. Sequence gaps on disk identify loss. An I/O error disables
    persistence for this session and leaves live publication running.
    """

    def __init__(
        self,
        directory: Path,
        *,
        capacity: int = 512,
        history_capacity: int = 16_384,
        logger: logging.Logger | None = None,
    ) -> None:
        if capacity < 1 or history_capacity < 1:
            raise ValueError("telemetry capacities must be positive")
        self._session_id = uuid4().hex
        self._path = directory / f"telemetry-{self._session_id}.jsonl"
        self._logger = logger if logger is not None else logging.getLogger(__name__)
        self._condition = Condition()
        self._pending: deque[TelemetryEvent] = deque(maxlen=capacity)
        self._history: deque[TelemetryEvent] = deque(maxlen=history_capacity)
        self._latest: dict[str, TelemetryEvent] = {}
        self._sequence = 0
        self._pointing_sequence = 0
        self._dropped_events = 0
        self._disk_error: str | None = None
        self._closed = False
        self._writer = Thread(target=self._write_events, name="AntrackTelemetry", daemon=True)
        self._writer.start()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def session_id(self) -> str:
        return self._session_id

    def next_pointing_sequence(self) -> int:
        """Reserve a publication number independently of measurement sequences."""
        with self._condition:
            self._pointing_sequence += 1
            return self._pointing_sequence

    def publish(
        self,
        kind: str,
        source: str,
        payload: Mapping[str, object],
        *,
        measured_at: datetime | None = None,
        measured_monotonic: float | None = None,
        valid: bool = True,
    ) -> TelemetryEvent | None:
        """Publish a detached snapshot without waiting for disk I/O."""
        try:
            valid = bool(valid)
            snapshot = _json_value(payload)
            if not isinstance(snapshot, dict):
                snapshot, valid = {}, False
            measured_at = _utc(measured_at) if measured_at is not None else None
            measured_monotonic = _finite(measured_monotonic)
        except Exception:
            # An unusable measurement must not interrupt its producer.
            snapshot, measured_at, measured_monotonic, valid = {}, None, None, False

        with self._condition:
            if self._closed:
                return None
            self._sequence += 1
            event = TelemetryEvent(
                version=SCHEMA_VERSION,
                session_id=self._session_id,
                sequence=self._sequence,
                received_at=datetime.now(UTC),
                received_monotonic=monotonic(),
                measured_at=measured_at,
                measured_monotonic=measured_monotonic,
                kind=kind,
                source=source,
                payload=snapshot,
                valid=valid,
            )
            self._latest[kind] = event
            self._history.append(event)
            if self._disk_error is None:
                if len(self._pending) == self._pending.maxlen:
                    self._dropped_events += 1
                self._pending.append(event)
                self._condition.notify()
            else:
                self._dropped_events += 1
        return replace(event, payload=deepcopy(event.payload))

    def latest(self, kind: str) -> TelemetryEvent | None:
        with self._condition:
            event = self._latest.get(kind)
        if event is None:
            return None
        return replace(event, payload=deepcopy(event.payload))

    def latest_many(self, *kinds: str) -> dict[str, TelemetryEvent]:
        """Read the current events together at one point in the journal sequence."""
        with self._condition:
            events = {kind: self._latest[kind] for kind in kinds if kind in self._latest}
        return {kind: replace(event, payload=deepcopy(event.payload)) for kind, event in events.items()}

    def recent_events(self, *, duration_s: float | None = None) -> tuple[TelemetryEvent, ...]:
        """Read a detached, bounded window in journal order, ending at the newest event."""
        if duration_s is not None and (not math.isfinite(duration_s) or duration_s < 0):
            raise ValueError("Telemetry history duration must be finite and non-negative.")
        with self._condition:
            events = tuple(self._history)
        if events and duration_s is not None:
            start = events[-1].received_monotonic - duration_s
            events = tuple(event for event in events if event.received_monotonic >= start)
        return tuple(replace(event, payload=deepcopy(event.payload)) for event in events)

    def status(self) -> TelemetryStatus:
        """Report cumulative loss and the queue length, excluding an in-flight write."""
        with self._condition:
            return TelemetryStatus(
                dropped_events=self._dropped_events,
                disk_error=self._disk_error,
                pending_events=len(self._pending),
                closed=self._closed,
            )

    def close(self, timeout: float = 1.0) -> bool:
        """Stop accepting events and give the background thread time to drain."""
        with self._condition:
            self._closed = True
            self._condition.notify()
        self._writer.join(timeout=timeout)
        return not self._writer.is_alive()

    def _write_events(self) -> None:
        writing = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("x", encoding="utf-8", buffering=1, newline="\n") as handle:
                while True:
                    with self._condition:
                        self._condition.wait_for(lambda: self._pending or self._closed)
                        if not self._pending:
                            break
                        event = self._pending.popleft()
                    try:
                        line = json.dumps(event._record(), allow_nan=False, separators=(",", ":"))
                    except (TypeError, ValueError, OverflowError):
                        with self._condition:
                            self._dropped_events += 1
                        continue
                    writing = True
                    handle.write(line + "\n")
                    writing = False
        except (OSError, ValueError) as exc:
            with self._condition:
                self._disk_error = f"{type(exc).__name__}: {exc}"
                self._dropped_events += len(self._pending) + int(writing)
                self._pending.clear()
            self._logger.warning("Unable to persist telemetry session %s: %s", self.path.name, exc)


def _reject_constant(token: str) -> None:
    raise ValueError(f"Invalid JSON value {token}")


def _parse_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"Invalid JSON value {token}")
    return value


def _decode_event(line: bytes) -> TelemetryEvent:
    record = json.loads(line.decode("utf-8"), parse_constant=_reject_constant, parse_float=_parse_float)
    if not isinstance(record, dict) or type(record.get("version")) is not int:
        raise ValueError("Missing or invalid schema version")
    if record["version"] != SCHEMA_VERSION:
        raise ValueError(f"Unsupported schema version {record['version']}")
    if type(record["sequence"]) is not int or record["sequence"] < 1:
        raise ValueError("Invalid sequence")
    if not all(isinstance(record[key], str) for key in ("session_id", "kind", "source")):
        raise ValueError("Invalid session, kind or source")
    if not isinstance(record["valid"], bool) or not isinstance(record["payload"], dict):
        raise ValueError("Invalid payload or validity")
    received_monotonic = _finite(record["received_monotonic"])
    if received_monotonic is None:
        raise ValueError("Invalid received monotonic time")
    measured_at = record["measured_at"]
    return TelemetryEvent(
        version=record["version"],
        session_id=record["session_id"],
        sequence=record["sequence"],
        received_at=_utc(datetime.fromisoformat(record["received_at"])),
        received_monotonic=received_monotonic,
        measured_at=_utc(datetime.fromisoformat(measured_at)) if measured_at is not None else None,
        measured_monotonic=_finite(record["measured_monotonic"]),
        kind=record["kind"],
        source=record["source"],
        payload=record["payload"],
        valid=record["valid"],
    )


def iter_session(path: Path) -> Iterator[TelemetryEvent]:
    """Read a session in sequence order, ignoring an unfinished final line."""
    with path.open("rb") as handle:
        for _, event in _iter_session_records(handle, path):
            yield event


def publish_motion_command(
    journal: TelemetryJournal,
    source: str,
    command: str,
    *,
    backend: str | None,
    started_monotonic_s: float,
    result: object = None,
    error_type: str | None = None,
    axis: str | None = None,
    requested_speed: float | None = None,
    target: tuple[float | None, float | None] | None = None,
) -> None:
    """Record host-side dispatch without letting a diagnostic failure interrupt motion."""
    ended = monotonic()
    try:
        payload = {
            "backend": backend,
            "command": command,
            "axis": axis,
            "started_monotonic_s": started_monotonic_s,
            "latency_s": max(0.0, ended - started_monotonic_s),
            "requested_speed": requested_speed,
            "result": result if type(result) in (bool, int, float) else None,
            "error_type": error_type,
        }
        if target is not None:
            payload.update(az_set_deg=target[0], el_set_deg=target[1])
        journal.publish(
            "motion_command", source, payload, measured_monotonic=ended,
            valid=error_type is None and result is not False,
        )
    except Exception:
        pass


def _iter_session_records(handle: BinaryIO, path: Path) -> Iterator[tuple[int, TelemetryEvent]]:
    """Yield the byte offset and validated event for each complete record."""
    session_id = None
    sequence = 0
    offset = handle.tell()
    for line_number, line in enumerate(handle, 1):
        if not line.endswith(b"\n"):
            return
        try:
            event = _decode_event(line)
            if session_id is not None and event.session_id != session_id:
                raise ValueError("Mixed sessions")
            if event.sequence <= sequence:
                raise ValueError("Sequence must increase")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{path}:{line_number}: {exc}") from exc
        session_id = event.session_id
        sequence = event.sequence
        yield offset, event
        offset += len(line)
