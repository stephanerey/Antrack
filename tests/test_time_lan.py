from datetime import UTC, datetime, timedelta
import socket
from time import monotonic, sleep

import pytest

from antrack.core.time_lan import LanTimeReference, LanTimeServer, lan_host_allowed
from antrack.core.time_protocols import TimeQueryError, measure_time
from antrack.core.windows_time import wall_time_ns


@pytest.mark.parametrize("address, allowed", [
    ("127.0.0.1", True), ("::1", True), ("192.168.1.7", True), ("172.16.0.2", True),
    ("10.1.1.1", True), ("fd00::1", True), ("0.0.0.0", False), ("::", False),
    ("8.8.8.8", False), ("224.1.2.3", False), ("localhost", False),
])
def test_lan_bind_requires_a_private_numeric_address(address, allowed):
    assert lan_host_allowed(address) is allowed


def _port(server: LanTimeServer) -> int:
    deadline = monotonic() + 2
    while server.status.state == "starting" and monotonic() < deadline:
        sleep(.01)
    status = server.status
    assert status.state == "listening", status
    return status.address[1]


def test_lan_time_server_when_reference_is_valid_or_invalid():
    corrected = datetime.fromtimestamp(wall_time_ns() / 1e9, UTC)
    corrected_tick = monotonic()
    reference = LanTimeReference(corrected, corrected_tick, 2, .0005, .004)
    server = LanTimeServer("127.0.0.1", 0, reference=lambda: reference)
    server.start()
    try:
        port = _port(server)
        sample = measure_time("127.0.0.1", port=port, timeout_s=.5)
        assert sample.stratum == 3
        assert abs(sample.offset_s) < .1

        reference = LanTimeReference(corrected, corrected_tick - 7200, 2, .0005, .004)
        with pytest.raises(TimeQueryError) as expired:
            measure_time("127.0.0.1", port=port, timeout_s=.5)
        assert expired.value.code == "unsynchronized"

        reference = LanTimeReference(corrected - timedelta(hours=1), corrected_tick, 2, .0005, .004)
        with pytest.raises(TimeQueryError) as jumped:
            measure_time("127.0.0.1", port=port, timeout_s=.5)
        assert jumped.value.code == "unsynchronized"

        reference = None
        with pytest.raises(TimeQueryError) as missing:
            measure_time("127.0.0.1", port=port, timeout_s=.5)
        assert missing.value.code == "unsynchronized"
    finally:
        server.close()
    assert server.status.state == "stopped"


def test_lan_time_server_drops_control_and_malformed_packets_without_reply():
    server = LanTimeServer("127.0.0.1", 0, reference=lambda: None)
    server.start()
    try:
        port = _port(server)
        with socket.socket(type=socket.SOCK_DGRAM) as client:
            client.connect(("127.0.0.1", port))
            client.settimeout(.1)
            client.send(bytes([0x26]) + bytes(46) + b"\x01")
            client.send(bytes(512))
            with pytest.raises(TimeoutError):
                client.recv(16)
            # A valid query remains usable after the invalid packets.
            cookie = b"abcdefgh"
            client.send(bytes([0x23]) + bytes(39) + cookie)
            reply = client.recv(512)
            assert len(reply) == 48
            assert reply[24:32] == cookie
            assert reply[0] >> 6 == 3 and reply[1] == 16
    finally:
        server.close()
