"""Sample acquisition interfaces shared by the SDR processing pipeline."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import time
from typing import TYPE_CHECKING, Protocol

import numpy as np

if TYPE_CHECKING:
    from antrack.core.instruments.sdrbridge_udp import SDBUIQBlock


@dataclass(frozen=True, slots=True)
class IQRead:
    samples: np.ndarray
    remote: SDBUIQBlock | None = None
    capture_started_monotonic: float | None = None
    capture_ended_monotonic: float | None = None
    first_sample_index: int | None = None
    received_monotonic: float | None = None
    driver_flags: int | None = None
    driver_timestamp_ns: int | None = None


SIMULATION_CLOCK = "simulation_monotonic"
UDP_RECEIVE_CLOCK = "sdrbridge_udp_receive_monotonic"
SOAPY_READ_CLOCK = "soapy_read_monotonic"
ESTIMATED_SCAN_CLOCKS = frozenset((UDP_RECEIVE_CLOCK, SOAPY_READ_CLOCK))


class IQSource(Protocol):
    def open(self) -> None: ...
    def read(self) -> IQRead | None: ...
    def close(self) -> None: ...


class LocalIQSource:
    """Use the existing local Soapy or simulated sample producer."""

    def __init__(
        self,
        read_block: Callable[[], np.ndarray | IQRead | None],
        *,
        open_stream: Callable[[], None] | None = None,
        close_stream: Callable[[], None] | None = None,
        generated_locally: bool = False,
    ) -> None:
        self._read_block = read_block
        self._open_stream = open_stream
        self._close_stream = close_stream
        self._generated_locally = generated_locally
        self._sample_index = 0

    def open(self) -> None:
        if self._open_stream is not None:
            self._open_stream()

    def read(self) -> IQRead | None:
        started = time.monotonic() if self._generated_locally else None
        read = self._read_block()
        if read is None:
            return None
        first_sample_index = self._sample_index
        samples = read.samples if isinstance(read, IQRead) else read
        self._sample_index += int(samples.size)
        if isinstance(read, IQRead):
            return replace(read, first_sample_index=first_sample_index)
        if started is None:
            return IQRead(samples, first_sample_index=first_sample_index, received_monotonic=time.monotonic())
        return IQRead(
            samples,
            capture_started_monotonic=started,
            capture_ended_monotonic=time.monotonic(),
            first_sample_index=first_sample_index,
        )

    def close(self) -> None:
        if self._close_stream is not None:
            self._close_stream()


class SDRBridgeIQSource:
    """Adapt a versioned UDP sample block to the same processing loop."""

    def __init__(self, host: str, port: int, *, peer_host: str | None = None) -> None:
        from antrack.core.instruments.sdrbridge_udp import SDRBridgeUDPReceiver

        self.receiver = SDRBridgeUDPReceiver(host, port, peer_host=peer_host)

    def open(self) -> None:
        self.receiver.open()

    def read(self) -> IQRead | None:
        block = self.receiver.read_block()
        if block is None:
            return None
        return IQRead(
            block.samples, block, first_sample_index=block.first_sample_index,
            received_monotonic=block.received_monotonic,
        )

    def close(self) -> None:
        self.receiver.close()
