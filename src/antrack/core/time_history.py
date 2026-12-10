"""Bounded, asynchronous storage for time measurements and corrections."""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile


_FIELDS = (
    "recorded_at", "address", "protocol", "status", "offset_s", "rtt_s",
    "uncertainty_s", "applied_offset_s", "code", "detail",
)

_CREATE = """
CREATE TABLE IF NOT EXISTS time_history (
    sequence INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    address TEXT,
    protocol TEXT,
    status TEXT NOT NULL,
    offset_s REAL,
    rtt_s REAL,
    uncertainty_s REAL,
    applied_offset_s REAL,
    code TEXT,
    detail TEXT
)
"""


@dataclass(frozen=True, slots=True)
class TimeHistoryEntry:
    recorded_at: datetime
    address: str | None
    protocol: str | None
    status: str
    offset_s: float | None = None
    rtt_s: float | None = None
    uncertainty_s: float | None = None
    applied_offset_s: float | None = None
    code: str | None = None
    detail: str | None = None

    def values(self) -> tuple:
        return (_utc_text(self.recorded_at), *(getattr(self, field) for field in _FIELDS[1:]))


def _utc_text(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("Time history requires timezone-aware timestamps.")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


class TimeHistory:
    """Serialize file work on one thread and retain only the newest entries."""

    def __init__(self, path: Path, *, capacity: int = 10_000) -> None:
        if capacity < 1:
            raise ValueError("Time history capacity must be positive.")
        self.path = Path(path)
        self.capacity = capacity
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="AntrackTimeHistory")

    def record(self, entry: TimeHistoryEntry) -> Future[None]:
        return self._worker.submit(self._record, entry)

    def query(self, *, since: datetime | None = None, limit: int = 10_000, offset: int = 0) -> Future[list[TimeHistoryEntry]]:
        if limit < 1 or offset < 0:
            raise ValueError("History limit must be positive and offset must be nonnegative.")
        return self._worker.submit(self._query, since, min(limit, self.capacity), offset)

    def export_csv(self, path: Path, *, since: datetime | None = None) -> Future[Path]:
        return self._worker.submit(self._export_csv, Path(path), since)

    def clear(self) -> Future[None]:
        return self._worker.submit(self._clear)

    def close(self) -> None:
        self._worker.shutdown(wait=False)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=1.0)

    def _record(self, entry: TimeHistoryEntry) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute(_CREATE)
            row = db.execute(
                f"INSERT INTO time_history ({', '.join(_FIELDS)}) VALUES ({', '.join('?' for _ in _FIELDS)})",
                entry.values(),
            )
            db.execute("DELETE FROM time_history WHERE sequence <= ?", (row.lastrowid - self.capacity,))

    def _query(self, since: datetime | None, limit: int, offset: int) -> list[TimeHistoryEntry]:
        if not self.path.exists():
            return []
        where = "WHERE recorded_at >= ?" if since is not None else ""
        params = (_utc_text(since), limit, offset) if since is not None else (limit, offset)
        with closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT {', '.join(_FIELDS)} FROM time_history {where} ORDER BY sequence DESC LIMIT ? OFFSET ?",
                params,
            )
            return [TimeHistoryEntry(datetime.fromisoformat(row[0]), *row[1:]) for row in rows]

    def _export_csv(self, path: Path, since: datetime | None) -> Path:
        if path.resolve() == self.path.resolve():
            raise ValueError("The export path cannot be the time history database.")
        entries = self._query(since, self.capacity, 0)
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                writer = csv.writer(handle)
                writer.writerow(_FIELDS)
                writer.writerows(entry.values() for entry in reversed(entries))
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return path

    def _clear(self) -> None:
        if self.path.exists():
            with closing(self._connect()) as db, db:
                db.execute("DELETE FROM time_history")
