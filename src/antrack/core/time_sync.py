"""Schedule time measurements and gate Windows corrections on the owner thread."""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import logging
from math import isfinite
from threading import Event
from time import monotonic
from typing import Literal, Protocol

from antrack.core.time_history import TimeHistory, TimeHistoryEntry
from antrack.core.time_protocols import DEFAULT_SNTP_PORT, TimeQueryError, TimeSample, measure_time


_FRESHNESS_S = 5.0
_CLOCK_JUMP_TOLERANCE_S = 0.05
_CORRECTION_PROTOCOLS = {"sntp", "ntp"}
_NETWORK_ERRORS = {"dns", "network", "timeout"}


@dataclass(frozen=True, slots=True)
class TimeServer:
    address: str
    protocol: str = "sntp"
    location: str = ""
    notes: str = ""
    enabled: bool = True
    port: int | None = None


@dataclass(frozen=True, slots=True)
class TimeSyncOptions:
    servers: tuple[TimeServer, ...] = ()
    enabled: bool = False
    preferred_index: int | None = None
    mode: Literal["measure", "manual", "automatic"] = "measure"
    schedule: Literal["manual", "once", "periodic"] = "manual"
    interval_s: float = 1800.0
    retry_s: float = 60.0
    timeout_s: float = 3.0
    maximum_correction_s: float = 7200.0
    wait_for_network: bool = True
    network_check_s: float = 5.0

    def __post_init__(self) -> None:
        timings = (self.interval_s, self.retry_s, self.timeout_s, self.maximum_correction_s, self.network_check_s)
        if not all(isfinite(value) and value > 0 for value in timings):
            raise ValueError("Time sync intervals, timeouts, and maximum correction must be positive.")
        if self.preferred_index is not None and not 0 <= self.preferred_index < len(self.servers):
            raise ValueError("Choose an existing fixed time server.")
        if self.mode not in {"measure", "manual", "automatic"}:
            raise ValueError("Invalid time synchronization mode.")
        if self.schedule not in {"manual", "once", "periodic"}:
            raise ValueError("Invalid time synchronization schedule.")


class AppliedCorrection(Protocol):
    @property
    def requested_offset_s(self) -> float: ...

    @property
    def applied_offset_s(self) -> float: ...

    @property
    def measured_at_utc(self) -> datetime: ...


@dataclass(frozen=True, slots=True)
class TimeSyncResult:
    recorded_at: datetime
    status: str
    server: TimeServer | None = None
    sample: TimeSample | None = None
    correction: AppliedCorrection | None = None
    code: str | None = None
    detail: str | None = None
    retry_after_s: float | None = None


@dataclass(frozen=True, slots=True)
class _Attempt:
    server: TimeServer | None = None
    sample: TimeSample | None = None
    code: str | None = None
    detail: str | None = None
    retry_after_s: float | None = None


@dataclass(slots=True)
class _Job:
    future: Future[_Attempt]
    cancelled: Event
    correct: bool
    test_only: bool
    scheduled: bool


class TimeSyncController:
    """Run queries off-thread. The owner calls tick and authorizes every write there."""

    def __init__(
        self,
        history: TimeHistory,
        *,
        correction_allowed: Callable[[], str | None],
        apply_correction: Callable[[float], AppliedCorrection],
        on_result: Callable[[TimeSyncResult], None] | None = None,
        measure: Callable[..., TimeSample] = measure_time,
        monotonic_clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._history = history
        self._correction_allowed = correction_allowed
        self._apply_correction = apply_correction
        self._on_result = on_result
        self._measure = measure
        self._monotonic = monotonic_clock
        self._wall = wall_clock
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="AntrackTimeQuery")
        self._server_cooldowns: dict[tuple[str, int | None], float] = {}
        self._job: _Job | None = None
        self._closed = False
        self.options = TimeSyncOptions()
        self.latest: TimeSyncResult | None = None
        self.latest_sample: TimeSample | None = None
        self.latest_correction: AppliedCorrection | None = None
        self.next_run_monotonic: float | None = None

    @property
    def busy(self) -> bool:
        return self._job is not None

    def configure(self, options: TimeSyncOptions) -> None:
        if self._closed or options == self.options:
            return
        self._cancel_job()
        self.options = options
        self.next_run_monotonic = (
            self._monotonic() if options.enabled and options.schedule != "manual" else None
        )

    def stop(self) -> None:
        self.configure(replace(self.options, enabled=False))

    def close(self) -> None:
        if not self._closed:
            self.stop()
            self._closed = True
            self._executor.shutdown(wait=False, cancel_futures=True)

    def request(self, *, correct: bool = False, server: TimeServer | None = None, test_only: bool = False) -> bool:
        if self._closed or not self.options.enabled or self.busy:
            return False
        if correct and (test_only or self.options.mode == "measure"):
            return False
        self._start(correct=correct, server=server, test_only=test_only, scheduled=False)
        return True

    def tick(self) -> None:
        if self._closed or not self.options.enabled:
            return
        if self._job is not None:
            if self._job.future.done():
                job, self._job = self._job, None
                result = self._finish(job)
                if job.scheduled:
                    self._schedule_followup(result)
                self._publish(result)
            return
        if self.next_run_monotonic is not None and self._monotonic() >= self.next_run_monotonic:
            self.next_run_monotonic = None
            self._start(correct=self.options.mode == "automatic", server=None, test_only=False, scheduled=True)

    def _cancel_job(self) -> None:
        if self._job is not None:
            self._job.cancelled.set()
            self._job.future.cancel()
            self._job = None

    def _start(self, *, correct: bool, server: TimeServer | None, test_only: bool, scheduled: bool) -> None:
        if server is not None:
            configured = (server,)
        elif self.options.preferred_index is not None:
            configured = (self.options.servers[self.options.preferred_index],)
        else:
            configured = self.options.servers
        enabled = tuple(item for item in configured if item.enabled)
        eligible = tuple(item for item in enabled if not correct or item.protocol.casefold() in _CORRECTION_PROTOCOLS)
        cancelled = Event()
        if eligible:
            future = self._executor.submit(self._query, eligible, self.options.timeout_s, correct, cancelled)
        else:
            future = Future()
            if enabled:
                attempt = _Attempt(
                    enabled[0], code="protocol_cannot_correct",
                    detail="Select an SNTP server for clock correction.",
                )
            else:
                attempt = _Attempt(code="no_server", detail="No enabled time server is selected.")
            future.set_result(attempt)
        self._job = _Job(future, cancelled, correct, test_only, scheduled)

    def _query(self, servers: tuple[TimeServer, ...], timeout_s: float, correct: bool, cancelled: Event) -> _Attempt:
        attempts = []
        for server in servers:
            if cancelled.is_set():
                break
            attempts.append(self._query_server(server, timeout_s))
        if not attempts:
            return _Attempt(code="cancelled")
        successful = [attempt for attempt in attempts if attempt.sample is not None]
        if not successful:
            return attempts[0]
        # Favor the lowest uncertainty, then the lowest round-trip delay. This also
        # prevents a fast legacy HTTP Date header from beating reliable SNTP.
        best = min(successful, key=lambda entry: (entry.sample.uncertainty_s, entry.sample.rtt_s))
        if correct and not cancelled.is_set() and self._monotonic() - best.sample.measured_monotonic > _FRESHNESS_S:
            return self._query_server(best.server, timeout_s)
        return best

    def _query_server(self, server: TimeServer, timeout_s: float) -> _Attempt:
        key = (server.address.casefold(), server.port or DEFAULT_SNTP_PORT)
        if server.protocol.casefold() in _CORRECTION_PROTOCOLS:
            now = self._monotonic()
            cooldown = self._server_cooldowns.get(key, now) - now
            if cooldown > 0:
                return _Attempt(server, code="kod", detail="The SNTP server requested a waiting period.",
                                retry_after_s=cooldown)
            self._server_cooldowns.pop(key, None)
        try:
            sample = self._measure(server.address, server.protocol, port=server.port, timeout_s=timeout_s)
            values = (sample.offset_s, sample.rtt_s, sample.uncertainty_s, sample.measured_monotonic)
            if not all(isfinite(value) for value in values) or sample.rtt_s < 0 or sample.uncertainty_s < 0:
                return _Attempt(server, code="invalid_sample", detail="The server measurement is invalid.")
            return _Attempt(server, sample)
        except TimeQueryError as exc:
            retry = exc.retry_after_s
            if retry is not None:
                self._server_cooldowns[key] = self._monotonic() + retry
            return _Attempt(server, code=exc.code, detail=str(exc), retry_after_s=retry)
        except OSError as exc:
            return _Attempt(server, code="network", detail=str(exc))

    def _finish(self, job: _Job) -> TimeSyncResult:
        now = self._wall()
        try:
            attempt = job.future.result()
        except Exception as exc:
            return TimeSyncResult(now, "error", code="measurement_failed", detail=str(exc))
        result = TimeSyncResult(
            now, "tested" if job.test_only else "measured", attempt.server, attempt.sample,
            code=attempt.code, detail=attempt.detail, retry_after_s=attempt.retry_after_s,
        )
        if attempt.sample is None:
            return replace(result, status="refused" if result.code == "protocol_cannot_correct" else "error")
        return self._correct(result, attempt.sample) if job.correct else result

    def _correct(self, result: TimeSyncResult, sample: TimeSample) -> TimeSyncResult:
        if not sample.can_correct:
            return replace(result, status="refused", code="protocol_cannot_correct",
                           detail="Only an SNTP measurement can be used to correct the clock.")
        if abs(sample.offset_s) > self.options.maximum_correction_s:
            return replace(result, status="refused", code="offset_limit",
                           detail="The offset exceeds the configured maximum correction.")
        elapsed = self._monotonic() - sample.measured_monotonic
        wall_elapsed = (self._wall() - sample.measured_at).total_seconds()
        if not 0 <= elapsed <= _FRESHNESS_S or abs(wall_elapsed - elapsed) > _CLOCK_JUMP_TOLERANCE_S:
            return replace(result, status="refused", code="stale_sample",
                           detail="The measurement expired or the PC clock changed. Measure again before correction.")
        try:
            if reason := self._correction_allowed():
                return replace(result, status="deferred", code="activity_in_progress", detail=reason)
            correction = self._apply_correction(sample.offset_s)
        except Exception as exc:
            return replace(
                result, status="refused", code=getattr(exc, "code", "clock_correction_failed"),
                detail=getattr(exc, "detail", str(exc)),
            )
        return replace(result, recorded_at=correction.measured_at_utc, status="synchronized", correction=correction)

    def _schedule_followup(self, result: TimeSyncResult) -> None:
        if result.code in {"no_server", "protocol_cannot_correct"}:
            return
        automatic = self.options.mode == "automatic"
        incomplete = result.status == "error" or result.code == "stale_sample"
        if automatic and result.status == "deferred":
            delay = self.options.network_check_s
        elif incomplete and self.options.wait_for_network:
            delay = self.options.network_check_s if result.code in _NETWORK_ERRORS else self.options.retry_s
        elif self.options.schedule == "periodic":
            delay = self.options.interval_s
        else:
            return
        self.next_run_monotonic = self._monotonic() + max(delay, result.retry_after_s or 0.0)

    def _publish(self, result: TimeSyncResult) -> None:
        self.latest = result
        if result.sample is not None:
            self.latest_sample = result.sample
        if result.correction is not None:
            self.latest_correction = result.correction
        address = result.server.address if result.server else None
        protocol = result.server.protocol if result.server else None
        sample = result.sample
        self._history.record(TimeHistoryEntry(
            recorded_at=result.recorded_at, address=address, protocol=protocol, status=result.status,
            offset_s=sample.offset_s if sample else None, rtt_s=sample.rtt_s if sample else None,
            uncertainty_s=sample.uncertainty_s if sample else None, code=result.code, detail=result.detail,
            applied_offset_s=result.correction.applied_offset_s if result.correction else None,
        )).add_done_callback(self._log_history_error)
        if self._on_result is not None:
            self._on_result(result)

    @staticmethod
    def _log_history_error(future: Future[None]) -> None:
        if not future.cancelled() and (error := future.exception()) is not None:
            logging.getLogger(__name__).warning("Could not save time history: %s", error)
