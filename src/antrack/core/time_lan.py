"""Optional read-only NTP replies for a private network."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from ipaddress import ip_address, ip_network
from math import isfinite
import socket
from threading import Event, Lock, Thread, current_thread

from antrack.core.time_protocols import _NTP_FIXED_POINT, _NTP_HEADER, _Stamp, _encode_timestamp


_LAN_NETWORKS = tuple(ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
_DRIFT_S_PER_S = 50e-6
_REQUEST_INTERVAL_S = 0.02


def lan_host_allowed(host: str) -> bool:
    """Allow numeric loopback, RFC 1918 IPv4 and unique-local IPv6 only."""
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or any(address in network for network in _LAN_NETWORKS)


@dataclass(frozen=True, slots=True)
class LanTimeReference:
    corrected_at: datetime
    corrected_monotonic: float
    stratum: int
    uncertainty_s: float
    rtt_s: float

    def error_bound(self, stamp: _Stamp, max_age_s: float) -> float | None:
        age = stamp.tick - self.corrected_monotonic
        if (
            not 0 <= age <= max_age_s or not 1 <= self.stratum < 15 or self.corrected_at.utcoffset() is None
            or not isfinite(self.uncertainty_s) or self.uncertainty_s < 0
            or not isfinite(self.rtt_s) or self.rtt_s < 0
        ):
            return None
        uncertainty = self.uncertainty_s + age * _DRIFT_S_PER_S
        wall_error = abs(stamp.wall - self.corrected_at.timestamp() - age)
        return uncertainty + wall_error if wall_error <= max(0.05, uncertainty) else None


@dataclass(frozen=True, slots=True)
class LanTimeStatus:
    state: str = "stopped"
    address: tuple[str, int] | None = None
    error: str | None = None


def _fixed_seconds(value: float) -> int:
    return round(min(value, 0x7fffffff / _NTP_FIXED_POINT) * _NTP_FIXED_POINT)


class LanTimeServer:
    """Respond at the request size and pace processing. Never change the PC clock."""

    def __init__(
        self, host: str, port: int, *, reference: Callable[[], LanTimeReference | None], max_reference_age_s: float = 3600.0,
    ) -> None:
        if not lan_host_allowed(host) or not 0 <= port <= 65535:
            raise ValueError("Choose a private or loopback IP address and a valid UDP port.")
        if not isfinite(max_reference_age_s) or max_reference_age_s <= 0:
            raise ValueError("The maximum reference age must be positive.")
        self._host = host
        self._port = port
        self._reference = reference
        self._max_reference_age_s = max_reference_age_s
        self._lock = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._status = LanTimeStatus()

    @property
    def status(self) -> LanTimeStatus:
        with self._lock:
            return self._status

    def has_fresh_reference(self) -> bool:
        reference = self._reference()
        return reference is not None and reference.error_bound(_Stamp.now(), self._max_reference_age_s) is not None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._stop.clear()
            self._status = LanTimeStatus("starting")
            self._thread = Thread(target=self._run, name="AntrackLanTime", daemon=True)
            self._thread.start()

    def close(self, timeout: float = 0.3) -> None:
        with self._lock:
            thread = self._thread
            if thread is None:
                self._status = LanTimeStatus()
                return
            self._stop.set()
            self._status = LanTimeStatus("stopping", self._status.address)
        if timeout > 0 and thread is not current_thread():
            thread.join(timeout)

    def _run(self) -> None:
        status = LanTimeStatus()
        try:
            if self._stop.is_set():
                return
            family = socket.AF_INET6 if ":" in self._host else socket.AF_INET
            with socket.socket(family, socket.SOCK_DGRAM) as listener:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind((self._host, self._port))
                listener.settimeout(.1)
                endpoint = listener.getsockname()[:2]
                with self._lock:
                    if self._stop.is_set():
                        return
                    self._status = LanTimeStatus("listening", endpoint)
                while not self._stop.is_set():
                    try:
                        packet, peer = listener.recvfrom(65536)
                    except (TimeoutError, ConnectionResetError):
                        continue
                    received = _Stamp.now()
                    if lan_host_allowed(peer[0]):
                        response = self._respond(packet, received)
                        if response and not self._stop.is_set():
                            try:
                                listener.sendto(response, peer)
                            except OSError:
                                pass
                    self._stop.wait(_REQUEST_INTERVAL_S)
        except OSError as exc:
            if not self._stop.is_set():
                status = LanTimeStatus("error", error=str(exc))
        finally:
            with self._lock:
                self._status = LanTimeStatus() if self._stop.is_set() else status
                self._thread = None

    def _respond(self, packet: bytes, received: _Stamp) -> bytes | None:
        if len(packet) != _NTP_HEADER.size:
            return None
        flags, _stratum, poll, _precision, _root, _dispersion, _id, _ref, _orig, _rx, transmit = _NTP_HEADER.unpack(packet)
        version = (flags >> 3) & 7
        if flags & 7 != 3 or version not in (3, 4) or not transmit:
            return None

        reference = self._reference()
        sent = _Stamp.now()
        # Check both timestamps so a wall jump while building the response cannot leak a false sample.
        bound = reference.error_bound(sent, self._max_reference_age_s) if reference is not None else None
        if (
            reference is None or bound is None
            or reference.error_bound(received, self._max_reference_age_s) is None
            or sent.wall < received.wall
        ):
            return _NTP_HEADER.pack(0xc0 | (version << 3) | 4, 16, poll, -20, 0, 0, b"INIT",
                                    0, transmit, 0, 0)
        return _NTP_HEADER.pack(
            (version << 3) | 4, reference.stratum + 1, poll, -20,
            _fixed_seconds(reference.rtt_s), _fixed_seconds(bound), b"ANTR",
            _encode_timestamp(reference.corrected_at.timestamp()), transmit,
            _encode_timestamp(received.wall), _encode_timestamp(sent.wall),
        )
