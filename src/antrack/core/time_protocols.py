"""Read-only network time measurements using standard Python networking."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
from enum import StrEnum
from math import isfinite
from secrets import randbits
import socket
import ssl
from struct import Struct
from threading import BoundedSemaphore, Event, Thread
from time import monotonic
from urllib.parse import quote, urlsplit

from antrack.core.windows_time import wall_time_ns


_NTP_EPOCH = 2_208_988_800
_NTP_ERA = 1 << 32
DEFAULT_SNTP_PORT = 123
_TIME_PORT = 37
_HTTP_PORT = 80
_HTTPS_PORT = 443
_NTP_HEADER = Struct("!BBbbiI4sQQQQ")
_NTP_FIXED_POINT = 65536
_MAX_NTP_BYTES = 4096
_MAX_HTTP_HEADERS = 16384
# Keep the query deadline even when the operating system's DNS resolver stalls.
_DNS_SLOTS = BoundedSemaphore(4)


class TimeProtocol(StrEnum):
    SNTP = "sntp"
    TIME_TCP = "time_tcp"
    TIME_UDP = "time_udp"
    HTTP = "http"

    @classmethod
    def parse(cls, value: str) -> "TimeProtocol":
        token = value.strip().casefold().replace("-", "_")
        return cls.SNTP if token == "ntp" else cls(token)


@dataclass(frozen=True, slots=True)
class TimeSample:
    host: str
    protocol: TimeProtocol
    measured_at: datetime
    offset_s: float
    rtt_s: float
    uncertainty_s: float
    stratum: int | None
    measured_monotonic: float

    @property
    def can_correct(self) -> bool:
        return self.protocol is TimeProtocol.SNTP


class TimeQueryError(RuntimeError):
    def __init__(self, code: str, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after_s = retry_after_s


@dataclass(frozen=True, slots=True)
class _Stamp:
    wall: float
    tick: float

    @classmethod
    def now(cls) -> "_Stamp":
        return cls(wall=wall_time_ns() / 1_000_000_000, tick=monotonic())

    def elapsed_since(self, earlier: "_Stamp") -> float:
        elapsed = self.tick - earlier.tick
        if elapsed < 0 or abs((self.wall - earlier.wall) - elapsed) > 0.050:
            raise TimeQueryError("clock_step", "The PC clock changed during the time query.")
        return elapsed


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError("The time query reached its deadline.")
    return seconds


def _resolve(host: str, port: int, socket_type: socket.SocketKind, deadline: float) -> list[tuple]:
    ready = Event()
    resolved = []
    errors = []

    def resolve() -> None:
        try:
            resolved.extend(socket.getaddrinfo(host, port, type=socket_type))
        except OSError as exc:
            errors.append(exc)
        finally:
            _DNS_SLOTS.release()
            ready.set()

    if not _DNS_SLOTS.acquire(timeout=_remaining(deadline)):
        raise TimeoutError("Waiting for DNS resolution reached the time query deadline.")
    try:
        Thread(target=resolve, name="AntrackTimeDNS", daemon=True).start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise
    if not ready.wait(_remaining(deadline)):
        raise TimeoutError(f"DNS resolution timed out for {host}.")
    if not resolved:
        reason = errors[0] if errors else "No addresses returned."
        raise TimeQueryError("dns", f"Unable to resolve {host}: {reason}")
    return list(dict.fromkeys(resolved))


def _request_peer(
    host: str, port: int, socket_type: socket.SocketKind, deadline: float,
    exchange: Callable[[socket.socket, float, _Stamp], TimeSample],
) -> TimeSample:
    peers = _resolve(host, port, socket_type, deadline)
    last_error = None
    for index, (family, kind, protocol, _canon, address) in enumerate(peers):
        budget = _remaining(deadline) / (len(peers) - index)
        peer_deadline = min(deadline, monotonic() + budget)
        try:
            with socket.socket(family, kind, protocol) as stream:
                stream.settimeout(_remaining(peer_deadline))
                connecting = _Stamp.now()
                stream.connect(address)
                return exchange(stream, peer_deadline, connecting)
        except OSError as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise TimeQueryError("dns", f"No server address for {host}.")


def _from_ntp_seconds(seconds: float, reference_wall: float) -> float:
    """Unfold the 32-bit NTP seconds field to the era nearest the PC clock."""
    wall = seconds - _NTP_EPOCH
    return wall + round((reference_wall - wall) / _NTP_ERA) * _NTP_ERA


def _decode_timestamp(value: int, reference_wall: float) -> float:
    seconds, fraction = divmod(value, _NTP_ERA)
    return _from_ntp_seconds(seconds, reference_wall) + fraction / _NTP_ERA


def _encode_timestamp(wall: float) -> int:
    seconds = int(wall // 1)
    fraction = int((wall - seconds) * _NTP_ERA)
    return (((seconds + _NTP_EPOCH) % _NTP_ERA) << 32) | fraction


def _ntp_request_stamp(wall: float) -> int:
    # Randomize the least significant bits beneath the wall read and send precision.
    return ((_encode_timestamp(wall) & ~0xffff) | randbits(16)) or 1


def _query_ntp(stream: socket.socket, deadline: float, host: str) -> TimeSample:
    stream.settimeout(_remaining(deadline))
    sent = _Stamp.now()
    request_stamp = _ntp_request_stamp(sent.wall)
    stream.send(_NTP_HEADER.pack(0x23, 0, 0, 0, 0, 0, b"\0" * 4, 0, 0, 0, request_stamp))
    stream.settimeout(_remaining(deadline))
    response = stream.recv(_MAX_NTP_BYTES + 1)
    received = _Stamp.now()
    elapsed = received.elapsed_since(sent)
    if not _NTP_HEADER.size <= len(response) <= _MAX_NTP_BYTES or len(response) % 4:
        raise TimeQueryError("packet", "Invalid NTP response length.")
    (
        flags, stratum, poll, precision, root_delay, dispersion, reference_id,
        _reference, originate, receive, transmit,
    ) = _NTP_HEADER.unpack_from(response)
    if flags & 7 != 4 or ((flags >> 3) & 7) not in (3, 4):
        raise TimeQueryError("packet", "The response is not an NTPv3 or NTPv4 server reply.")
    if originate != request_stamp:
        raise TimeQueryError("packet", "The NTP response does not match this request.")
    if stratum == 0:
        kiss_code = reference_id.decode("ascii", errors="replace")
        # Honor RATE, bounded to one hour and without using it to increase the poll rate.
        cooldown = min(3600.0, 2.0 ** min(12, max(6, poll))) if kiss_code == "RATE" else None
        raise TimeQueryError("kod", f"The NTP server declined the request ({kiss_code!r}).", retry_after_s=cooldown)
    if flags >> 6 == 3 or not 1 <= stratum <= 15:
        raise TimeQueryError("unsynchronized", "The NTP server clock is not synchronized.")
    if not receive or not transmit:
        raise TimeQueryError("packet", "The NTP response omits the server timestamps.")
    server_sent = _decode_timestamp(transmit, received.wall)
    server_received = _decode_timestamp(receive, server_sent)
    processing = server_sent - server_received
    if processing < 0 or processing > elapsed + 0.001:
        raise TimeQueryError("packet", "The NTP server timestamps are inconsistent with the round trip.")

    rtt = max(0.0, elapsed - processing)
    offset = ((server_received - sent.wall) + (server_sent - received.wall)) / 2
    clock_disagreement = abs((received.wall - sent.wall) - elapsed)
    uncertainty = (rtt + max(0, root_delay) / _NTP_FIXED_POINT) / 2 + dispersion / _NTP_FIXED_POINT
    uncertainty += max(2.0 ** precision, clock_disagreement, 0.000001)
    return TimeSample(host, TimeProtocol.SNTP, datetime.fromtimestamp(received.wall, UTC),
                      offset, rtt, uncertainty, stratum, received.tick)


def _legacy_sample(
    host: str, protocol: TimeProtocol, server_wall: float, sent: _Stamp, received: _Stamp,
) -> TimeSample:
    elapsed = received.elapsed_since(sent)
    # These timestamps have whole-second resolution and no separate server receive time.
    midpoint = sent.wall + (received.wall - sent.wall) / 2
    estimate = server_wall + 0.5
    uncertainty = 0.5 + elapsed / 2 + abs((received.wall - sent.wall) - elapsed)
    return TimeSample(host, protocol, datetime.fromtimestamp(received.wall, UTC),
                      estimate - midpoint, elapsed, uncertainty, None, received.tick)


def _query_time(stream: socket.socket, deadline: float, host: str, protocol: TimeProtocol, sent: _Stamp) -> TimeSample:
    if protocol is TimeProtocol.TIME_UDP:
        stream.settimeout(_remaining(deadline))
        sent = _Stamp.now()
        stream.send(b"")
        stream.settimeout(_remaining(deadline))
        response = stream.recv(5)
    else:
        response = bytearray()
        while len(response) < 4:
            stream.settimeout(_remaining(deadline))
            chunk = stream.recv(4 - len(response))
            if not chunk:
                break
            response.extend(chunk)
    received = _Stamp.now()
    if len(response) != 4:
        raise TimeQueryError("packet", "The Time server did not send a 32-bit timestamp.")
    wall = _from_ntp_seconds(int.from_bytes(response, "big"), received.wall)
    return _legacy_sample(host, protocol, wall, sent, received)


def _http_endpoint(host: str, port: int | None) -> tuple[str, int, bool, bytes]:
    addr = urlsplit(host if "://" in host else f"https://{host}")
    if addr.scheme not in {"http", "https"} or not addr.hostname or addr.username or addr.password or addr.fragment:
        raise TimeQueryError("config", "Enter an HTTP or HTTPS URL without credentials or a fragment.")
    tls = addr.scheme == "https"
    if port is not None and addr.port is not None and port != addr.port:
        raise TimeQueryError("config", "The server port conflicts with the port in the URL.")
    chosen_port = port or addr.port or (_HTTPS_PORT if tls else _HTTP_PORT)
    hostname = addr.hostname.encode("idna").decode("ascii")
    authority = f"[{hostname}]" if ":" in hostname else hostname
    path = quote(addr.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if addr.query:
        path += "?" + quote(addr.query, safe="%=&/:@!$'()*+,;?-._~")
    return hostname, chosen_port, tls, (
        f"HEAD {path} HTTP/1.1\r\nHost: {authority}:{chosen_port}\r\n"
        "Connection: close\r\nCache-Control: no-cache, no-store\r\n\r\n"
    ).encode("ascii")


def _http_exchange(stream: socket.socket, deadline: float, host: str, request: bytes) -> TimeSample:
    stream.settimeout(_remaining(deadline))
    sent = _Stamp.now()
    stream.sendall(request)
    response = bytearray()
    while b"\r\n\r\n" not in response and len(response) < _MAX_HTTP_HEADERS:
        stream.settimeout(_remaining(deadline))
        chunk = stream.recv(min(1024, _MAX_HTTP_HEADERS - len(response)))
        if not chunk:
            break
        response.extend(chunk)
    received = _Stamp.now()
    headers, end, _body = bytes(response).partition(b"\r\n\r\n")
    status_line, _linefeed, fields = headers.partition(b"\r\n")
    status = status_line.split()
    if (
        not end or len(status) < 2 or status[0] not in {b"HTTP/1.0", b"HTTP/1.1"}
        or len(status[1]) != 3 or not status[1].isdigit() or not status[1].startswith(b"2")
    ):
        raise TimeQueryError("http", "The HTTP server did not return a successful HEAD response.")
    parsed = BytesHeaderParser().parsebytes(fields)
    dates = parsed.get_all("Date", [])
    ages = parsed.get_all("Age", [])
    if len(dates) != 1 or any(age.strip() != "0" for age in ages):
        raise TimeQueryError("http", "A single fresh HTTP Date header is required.")
    try:
        server_time = parsedate_to_datetime(dates[0])
    except (TypeError, ValueError) as exc:
        raise TimeQueryError("http", "The HTTP Date header is invalid.") from exc
    if server_time.utcoffset() != timedelta(0):
        raise TimeQueryError("http", "The HTTP Date header does not include UTC.")
    return _legacy_sample(host, TimeProtocol.HTTP, server_time.timestamp(), sent, received)


def measure_time(
    host: str, protocol: TimeProtocol | str = TimeProtocol.SNTP, *, port: int | None = None,
    timeout_s: float = 2.0,
) -> TimeSample:
    """Measure signed server–PC offset. Never update the PC's clock."""
    if not host or any(char.isspace() or ord(char) < 32 for char in host):
        raise TimeQueryError("config", "Enter a server name, address or HTTP URL without spaces.")
    if port is not None and not 1 <= port <= 65535:
        raise TimeQueryError("config", "The time server port must be between 1 and 65535.")
    if not isfinite(timeout_s) or timeout_s <= 0:
        raise TimeQueryError("config", "The response timeout must be positive.")
    deadline = monotonic() + timeout_s
    try:
        selected = TimeProtocol.parse(protocol)
        if selected is TimeProtocol.HTTP:
            name, chosen_port, tls, request = _http_endpoint(host, port)
            context = ssl.create_default_context() if tls else None

            def http(stream: socket.socket, peer_deadline: float, _connecting: _Stamp) -> TimeSample:
                if context is not None:
                    stream.settimeout(_remaining(peer_deadline))
                    with context.wrap_socket(stream, server_hostname=name) as secure_stream:
                        return _http_exchange(secure_stream, peer_deadline, host, request)
                return _http_exchange(stream, peer_deadline, host, request)

            return _request_peer(name, chosen_port, socket.SOCK_STREAM, deadline, http)
        name = host[1:-1] if host.startswith("[") and host.endswith("]") else host
        if selected is TimeProtocol.SNTP:
            return _request_peer(name, port or DEFAULT_SNTP_PORT, socket.SOCK_DGRAM, deadline,
                                 lambda stream, end, _connecting: _query_ntp(stream, end, host))
        kind = socket.SOCK_STREAM if selected is TimeProtocol.TIME_TCP else socket.SOCK_DGRAM
        # The TCP server sends before the client can issue a command, so include connect in RTT.
        return _request_peer(name, port or _TIME_PORT, kind, deadline,
                             lambda stream, end, connecting: _query_time(stream, end, host, selected, connecting))
    except TimeoutError as exc:
        raise TimeQueryError("timeout", f"The request to {host} timed out.") from exc
    except OSError as exc:
        raise TimeQueryError("network", f"The request to {host} failed: {exc}") from exc
    except ValueError as exc:
        raise TimeQueryError("config", f"Invalid time server configuration: {exc}") from exc
