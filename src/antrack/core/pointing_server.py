"""Read-only delivery of live pointing snapshots over TCP/JSON Lines."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
import json
import logging
import math
import selectors
import socket
from threading import Event, Lock, Thread, current_thread
from time import monotonic


MAX_FRAME_BYTES = 64 * 1024  # Includes the terminating newline.
_SEND_DEADLINE_S = 1.0
_STOP_POLL_S = 0.1
_SOCKET_SEND_BUFFER_BYTES = 16 * 1024
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PointingServerStatus:
    state: str = "stopped"
    address: tuple[str, int] | None = None
    client_count: int = 0
    error: str | None = None
    snapshot_error: str | None = None


@dataclass(slots=True)
class _Client:
    pending: memoryview | None = None
    deadline: float = 0.0


class PointingServer:
    """Sample a thread-safe live source on a worker that owns all network I/O.

    A connection receives at most one application frame at a time. If a send
    falls behind, newer samples are skipped for that peer until it catches up
    or the send deadline expires. Other connections keep their own cadence.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        interval_s: float,
        snapshot: Callable[[], Mapping[str, object] | None],
        max_clients: int = 8,
    ) -> None:
        if not host.strip() or not 0 <= port <= 65535:
            raise ValueError("An explicit bind address and a valid TCP port are required.")
        if not math.isfinite(interval_s) or interval_s <= 0:
            raise ValueError("The publication interval must be positive and finite.")
        if max_clients < 1:
            raise ValueError("The pointing server requires space for at least one client.")
        self._host = host.strip()
        self._port = port
        self._interval_s = interval_s
        self._snapshot = snapshot
        self._max_clients = max_clients
        self._lock = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._status = PointingServerStatus()

    @property
    def status(self) -> PointingServerStatus:
        with self._lock:
            return self._status

    @property
    def endpoint(self) -> tuple[str, int]:
        """Return the requested bind address, which remains stable after start."""
        return self._host, self._port

    def set_interval_s(self, interval_s: float) -> None:
        """Change publication cadence without rebinding or dropping clients."""
        if not math.isfinite(interval_s) or interval_s <= 0:
            raise ValueError("The publication interval must be positive and finite.")
        with self._lock:
            self._interval_s = interval_s

    def start(self) -> None:
        """Request a bind without waiting for the network on the caller's thread."""
        with self._lock:
            if self._thread is not None:
                return
            self._stop.clear()
            self._status = PointingServerStatus(state="starting")
            self._thread = Thread(target=self._run, name="PointingServer", daemon=True)
            self._thread.start()

    def close(self, timeout: float = 1.0) -> None:
        """Request shutdown, optionally waiting up to timeout seconds."""
        with self._lock:
            thread = self._thread
            if thread is None:
                self._status = PointingServerStatus()
                return
            self._stop.set()
            self._status = replace(self._status, state="stopping")
        if timeout > 0 and thread is not current_thread():
            thread.join(timeout)

    def _update_status(self, **changes: object) -> None:
        with self._lock:
            self._status = replace(self._status, **changes)

    def _run(self) -> None:
        error = None
        try:
            family = socket.AF_INET6 if ":" in self._host else socket.AF_INET
            with (
                socket.create_server((self._host, self._port), family=family, backlog=self._max_clients) as listener,
                selectors.DefaultSelector() as selector,
            ):
                listener.setblocking(False)
                selector.register(listener, selectors.EVENT_READ)
                address = listener.getsockname()[:2]
                with self._lock:
                    if self._stop.is_set():
                        return
                    self._status = PointingServerStatus(state="listening", address=address)
                self._stream(listener, selector)
        except OSError as exc:
            error = str(exc)
            _LOGGER.warning("Pointing server on %s port %d: %s", self._host, self._port, exc)
        finally:
            with self._lock:
                self._status = (
                    PointingServerStatus(state="error", error=error)
                    if error is not None and not self._stop.is_set()
                    else PointingServerStatus()
                )
                self._thread = None

    def _stream(self, listener: socket.socket, selector: selectors.BaseSelector) -> None:
        clients: dict[socket.socket, _Client] = {}
        next_sample = monotonic()
        last_sample = None
        active_interval = None
        try:
            while not self._stop.is_set():
                now = monotonic()
                with self._lock:
                    interval = self._interval_s
                if interval != active_interval:
                    active_interval = interval
                    if last_sample is not None:
                        next_sample = last_sample + interval
                for conn, client in tuple(clients.items()):
                    if client.pending is not None and now >= client.deadline:
                        self._disconnect(selector, clients, conn)
                if now >= next_sample:
                    last_sample = now
                    next_sample = now + active_interval
                    if clients and (frame := self._encode_snapshot()) is not None:
                        for conn, client in clients.items():
                            if client.pending is None:
                                client.pending = memoryview(frame)
                                client.deadline = now + _SEND_DEADLINE_S
                                selector.modify(conn, selectors.EVENT_READ | selectors.EVENT_WRITE)
                timeout = min(_STOP_POLL_S, max(0.0, next_sample - monotonic()))
                for key, events in selector.select(timeout):
                    if self._stop.is_set():
                        break
                    conn = key.fileobj
                    if conn is listener:
                        if self._accept(listener, selector, clients) and len(clients) == 1:
                            last_sample = None
                            next_sample = monotonic()
                    elif not self._advance_client(selector, conn, clients[conn], events):
                        self._disconnect(selector, clients, conn)
        finally:
            for conn in tuple(clients):
                self._disconnect(selector, clients, conn)

    def _accept(
        self,
        listener: socket.socket,
        selector: selectors.BaseSelector,
        clients: dict[socket.socket, _Client],
    ) -> bool:
        try:
            conn, _address = listener.accept()
        except (BlockingIOError, ConnectionAbortedError):
            return False
        if len(clients) >= self._max_clients:
            conn.close()
            return False
        try:
            conn.setblocking(False)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, _SOCKET_SEND_BUFFER_BYTES)
            selector.register(conn, selectors.EVENT_READ)
        except OSError:
            conn.close()
            return False
        clients[conn] = _Client()
        self._update_status(client_count=len(clients))
        return True

    @staticmethod
    def _advance_client(
        selector: selectors.BaseSelector, conn: socket.socket, client: _Client, events: int,
    ) -> bool:
        try:
            if events & selectors.EVENT_READ:
                conn.recv(1)
                # EOF or an attempted request. The protocol has no input messages.
                return False
            if events & selectors.EVENT_WRITE and client.pending is not None:
                sent = conn.send(client.pending)
                if sent == 0:
                    return False
                client.pending = client.pending[sent:] or None
                if client.pending is None:
                    selector.modify(conn, selectors.EVENT_READ)
        except BlockingIOError:
            return True
        except OSError:
            return False
        return True

    def _disconnect(
        self,
        selector: selectors.BaseSelector,
        clients: dict[socket.socket, _Client],
        conn: socket.socket,
    ) -> None:
        selector.unregister(conn)
        conn.close()
        del clients[conn]
        self._update_status(client_count=len(clients))

    def _encode_snapshot(self) -> bytes | None:
        frame = None
        error = None
        try:
            snapshot = self._snapshot()
            if snapshot is not None:
                frame = (json.dumps(dict(snapshot), ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
                if len(frame) > MAX_FRAME_BYTES:
                    raise ValueError("Pointing snapshot exceeds 64 KiB.")
        except Exception as exc:
            frame = None
            error = str(exc) or type(exc).__name__
        if self.status.snapshot_error != error:
            self._update_status(snapshot_error=error)
        return frame
