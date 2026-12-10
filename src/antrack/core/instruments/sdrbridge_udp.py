"""Read SDRBridge's SDBU v2 IQ datagrams without a radio-control channel."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, fields, replace
from enum import IntEnum
from ipaddress import ip_address
import math
import socket
import struct
from time import monotonic

import numpy as np


_HEADER = struct.Struct(">4sBBHHBBIQQQQIIQII")
MAX_DATAGRAM_BYTES = 65_507
_COUNTER_MAX = (1 << 64) - 1
_TIME_VALID = 1 << 0
_HARDWARE_ORIGIN = 1 << 1
_DISCONTINUITY = 1 << 2
_REPLAY = 1 << 3
_KNOWN_FLAGS = _TIME_VALID | _HARDWARE_ORIGIN | _DISCONTINUITY | _REPLAY
_STREAM_IDLE_S = 1.0
_RETIRED_EPOCHS = 16


class SDBUSampleFormat(IntEnum):
    CS16 = 1
    CF32 = 2


class SDBUTimeDomain(IntEnum):
    UNKNOWN = 0
    DEVICE_RELATIVE = 1
    HOST_MONOTONIC = 2
    UNIX_UTC = 3
    REPLAY_RELATIVE = 4


@dataclass(frozen=True, slots=True)
class SDBUIQBlock:
    samples: np.ndarray
    stream_id: int
    epoch: int
    sequence: int
    first_sample_index: int
    sample_rate_hz: int
    center_frequency_hz: int
    rf_revision: int
    sample_format: SDBUSampleFormat
    timestamp_ns: int | None
    time_domain: SDBUTimeDomain
    hardware_timestamp: bool
    replay: bool
    discontinuity: bool
    received_monotonic: float
    change_reason: str | None = None

    @property
    def sample_count(self) -> int:
        return self.samples.size


@dataclass(frozen=True, slots=True)
class SDBUReceiverStats:
    received_packets: int = 0
    delivered_packets: int = 0
    invalid_packets: int = 0
    ignored_packets: int = 0
    lost_packets: int = 0
    lost_samples: int = 0
    reordered_packets: int = 0
    discontinuities: int = 0
    stream_resets: int = 0


def decode_sdbu_datagram(data: bytes, *, received_monotonic: float | None = None) -> SDBUIQBlock:
    """Decode and validate one complete v2 datagram as normalized complex64 IQ."""
    if not _HEADER.size <= len(data) <= MAX_DATAGRAM_BYTES:
        raise ValueError("Invalid SDBU datagram size.")
    (magic, version, format_code, flags, header_bytes, domain_code, reserved8, stream_id,
     epoch, sequence, index, timestamp, revision, rate, center, count, reserved32) = _HEADER.unpack_from(data)
    if magic != b"SDBU" or version != 2 or header_bytes != _HEADER.size:
        raise ValueError("Unsupported SDBU header.")
    if flags & ~_KNOWN_FLAGS or reserved8 or reserved32:
        raise ValueError("Reserved SDBU flags or fields are set.")
    if not (stream_id and revision and rate and count):
        raise ValueError("A required SDBU field is zero.")
    if sequence == _COUNTER_MAX or index > _COUNTER_MAX - count:
        raise ValueError("SDBU counters overflow.")
    try:
        sample_format = SDBUSampleFormat(format_code)
        domain = SDBUTimeDomain(domain_code)
    except ValueError as exc:
        raise ValueError("Unknown SDBU sample format or time domain.") from exc
    valid_time = bool(flags & _TIME_VALID)
    hardware = bool(flags & _HARDWARE_ORIGIN)
    if valid_time != (domain is not SDBUTimeDomain.UNKNOWN) or (not valid_time and (timestamp or hardware)):
        raise ValueError("Inconsistent SDBU timestamp metadata.")
    iq_bytes = 4 if sample_format is SDBUSampleFormat.CS16 else 8
    if len(data) != _HEADER.size + count * iq_bytes:
        raise ValueError("SDBU payload size does not match its sample count.")

    if sample_format is SDBUSampleFormat.CS16:
        interleaved = np.frombuffer(data, dtype="<i2", offset=_HEADER.size).astype(np.float32)
        interleaved *= 1.0 / 32768.0
        samples = interleaved.view(np.complex64)
    else:
        samples = np.frombuffer(data, dtype="<c8", offset=_HEADER.size).astype(np.complex64, copy=False)
        if not np.isfinite(samples).all():
            raise ValueError("SDBU CF32 samples contain non-finite data.")
    discontinuity = bool(flags & _DISCONTINUITY)
    return SDBUIQBlock(
        samples=samples, stream_id=stream_id, epoch=epoch, sequence=sequence, first_sample_index=index,
        sample_rate_hz=rate, center_frequency_hz=center, rf_revision=revision, sample_format=sample_format,
        timestamp_ns=timestamp if valid_time else None, time_domain=domain, hardware_timestamp=hardware,
        replay=bool(flags & _REPLAY) or domain is SDBUTimeDomain.REPLAY_RELATIVE, discontinuity=discontinuity,
        received_monotonic=monotonic() if received_monotonic is None else received_monotonic,
        change_reason="source_discontinuity" if discontinuity else None,
    )


def _host_key(value: str) -> str:
    address = ip_address(value)
    return str(getattr(address, "ipv4_mapped", None) or address)


class SDRBridgeUDPReceiver:
    """Single socket and current stream, with a bounded in-order jitter buffer."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout_s: float = 0.1,
        expected_stream_id: int | None = None,
        peer_host: str | None = None,
        reorder_window: int = 8,
        reorder_wait_s: float = 0.012,
    ) -> None:
        self._host = str(ip_address(host))
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("UDP bind port must be between 0 and 65535.")
        if expected_stream_id is not None and (
            type(expected_stream_id) is not int or not 1 <= expected_stream_id <= 0xFFFFFFFF
        ):
            raise ValueError("SDBU stream ID must be a non-zero uint32.")
        if type(reorder_window) is not int or not 1 <= reorder_window <= 128:
            raise ValueError("SDBU reorder window must hold between 1 and 128 datagrams.")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("SDBU read timeout must be positive.")
        if not math.isfinite(reorder_wait_s) or reorder_wait_s < 0:
            raise ValueError("SDBU reorder delay must be finite and non-negative.")
        self._port = port
        self._peer_host = _host_key(peer_host) if peer_host else None
        self._timeout_s = timeout_s
        self._stream_id = expected_stream_id
        self._reorder_window = reorder_window
        self._reorder_wait_s = reorder_wait_s
        self._socket: socket.socket | None = None
        self._reset()

    def _reset(self) -> None:
        self._active: tuple[tuple, int, int] | None = None
        self._retired: deque[tuple[tuple, int, int]] = deque(maxlen=_RETIRED_EPOCHS)
        self._pending: dict[int, SDBUIQBlock] = {}
        self._last_received = -math.inf
        self._next_sequence = 0
        self._next_index = 0
        self._boundary: str | None = None
        self._metadata: tuple | None = None
        self._counts = dict.fromkeys((field.name for field in fields(SDBUReceiverStats)), 0)

    @property
    def stats(self) -> SDBUReceiverStats:
        return SDBUReceiverStats(**self._counts)

    @property
    def address(self) -> tuple[str, int] | None:
        stream = self._socket
        if stream is None:
            return None
        try:
            sockname = stream.getsockname()
        except OSError:
            if self._socket is not stream:
                return None
            raise
        return sockname[0], sockname[1]

    def open(self) -> None:
        if self._socket is not None:
            return
        family = socket.AF_INET6 if ":" in self._host else socket.AF_INET
        stream = socket.socket(family, socket.SOCK_DGRAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                stream.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            stream.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
            stream.bind((self._host, self._port))
        except OSError:
            stream.close()
            raise
        self._reset()
        self._socket = stream

    def close(self) -> None:
        stream, self._socket = self._socket, None
        if stream is not None:
            stream.close()

    def __enter__(self) -> SDRBridgeUDPReceiver:
        self.open()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _start_epoch(self, key: tuple[tuple, int, int], packet: SDBUIQBlock) -> None:
        previous = self._active
        if previous is None:
            self._boundary = "start"
        else:
            self._counts["stream_resets"] += 1
            self._boundary = "epoch_change" if previous[:2] == key[:2] and previous != key else "stream_restart"
            if previous != key:
                self._retired.append(previous)
        self._active = key
        self._pending.clear()
        self._next_sequence = packet.sequence
        self._next_index = packet.first_sample_index
        self._metadata = None

    def _accept(self, peer: tuple, packet: SDBUIQBlock) -> None:
        key = peer, packet.stream_id, packet.epoch
        idle = packet.received_monotonic - self._last_received >= _STREAM_IDLE_S
        start = packet.sequence == 0 and packet.discontinuity
        if self._active is None:
            self._start_epoch(key, packet)
        elif key != self._active:
            active_peer, active_stream, active_epoch = self._active
            older_epoch = (peer, packet.stream_id) == (active_peer, active_stream) and packet.epoch < active_epoch
            different_host = peer[0] != active_peer[0]
            if key in self._retired or (different_host and not idle) or (older_epoch and not (idle and start)):
                self._counts["ignored_packets"] += 1
                return
            if not start and not idle:
                self._counts["ignored_packets"] += 1
                return
            self._start_epoch(key, packet)
        elif idle and start and packet.sequence < self._next_sequence:
            self._start_epoch(key, packet)

        if (packet.sequence < self._next_sequence or packet.sequence in self._pending
                or packet.first_sample_index < self._next_index):
            self._counts["ignored_packets"] += 1
            return
        if packet.sequence > self._next_sequence:
            self._counts["reordered_packets"] += 1
        self._pending[packet.sequence] = packet
        self._last_received = packet.received_monotonic

    def _reorder_deadline(self) -> float:
        return min(packet.received_monotonic for packet in self._pending.values()) + self._reorder_wait_s

    def _pop_ready(self, now: float) -> SDBUIQBlock | None:
        while self._pending:
            sequence = min(self._pending)
            if (sequence != self._next_sequence and now < self._reorder_deadline()
                    and max(self._pending) - self._next_sequence < self._reorder_window):
                return None
            packet = self._pending.pop(sequence)
            if packet.first_sample_index < self._next_index:
                self._counts["ignored_packets"] += 1
                continue
            lost_packets = sequence - self._next_sequence
            lost_samples = packet.first_sample_index - self._next_index
            self._counts["lost_packets"] += lost_packets
            self._counts["lost_samples"] += lost_samples
            self._next_sequence = sequence + 1
            self._next_index = packet.first_sample_index + packet.sample_count
            metadata = (
                packet.rf_revision, packet.sample_rate_hz, packet.center_frequency_hz,
                packet.sample_format, packet.time_domain, packet.hardware_timestamp, packet.replay,
            )
            reason, self._boundary = self._boundary, None
            if reason is None and self._metadata is not None and metadata != self._metadata:
                reason = "configuration_change"
            if reason is None and (lost_packets or lost_samples):
                reason = "sample_gap"
            reason = reason or packet.change_reason
            self._metadata = metadata
            self._counts["delivered_packets"] += 1
            if reason is not None:
                self._counts["discontinuities"] += 1
                return replace(packet, discontinuity=True, change_reason=reason)
            return packet
        return None

    def read_block(self) -> SDBUIQBlock | None:
        """Return the next ordered packet or None after the receive timeout."""
        stream = self._socket
        if stream is None:
            return None
        deadline = monotonic() + self._timeout_s
        while self._socket is stream:
            now = monotonic()
            ready = self._pop_ready(now)
            if ready is not None:
                return ready
            if now >= deadline:
                return None
            wake_at = min(deadline, self._reorder_deadline()) if self._pending else deadline
            try:
                stream.settimeout(max(0.0001, wake_at - now))
                payload, peer = stream.recvfrom(65_535)
            except (socket.timeout, BlockingIOError):
                continue
            except OSError:
                if self._socket is not stream:
                    return None
                raise
            received = monotonic()
            self._counts["received_packets"] += 1
            if self._peer_host is not None and _host_key(peer[0]) != self._peer_host:
                self._counts["ignored_packets"] += 1
                continue
            try:
                packet = decode_sdbu_datagram(payload, received_monotonic=received)
            except ValueError:
                self._counts["invalid_packets"] += 1
                continue
            if self._stream_id is not None and packet.stream_id != self._stream_id:
                self._counts["ignored_packets"] += 1
                continue
            self._accept(peer, packet)
        return None
