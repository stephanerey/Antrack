from datetime import UTC, datetime
from email.utils import format_datetime
import socket
from threading import Event, Thread
from time import monotonic

import pytest

from antrack.core import time_protocols as protocols
from antrack.core.time_protocols import TimeProtocol, TimeQueryError, measure_time
from antrack.core.windows_time import wall_time_ns


def _wire_stamp(unix_s: float) -> int:
    seconds = int(unix_s)
    fraction = int((unix_s - seconds) * protocols._NTP_ERA)
    return (((seconds + protocols._NTP_EPOCH) % protocols._NTP_ERA) << 32) | fraction


def _reply(
    originate: int, start: float, finish: float, *, flags: int = 0x24, stratum: int = 2, reference: bytes = b"REF\0",
) -> bytes:
    return protocols._NTP_HEADER.pack(
        flags, stratum, 6, -20, 0, 0, reference, 0, originate, _wire_stamp(start), _wire_stamp(finish),
    )


class _ScriptedDatagram:
    def __init__(self, build_response):
        self.build_response = build_response
        self.request = None

    def settimeout(self, value):
        assert value > 0

    def send(self, data):
        assert len(data) == 48
        assert data[0] & 7 == 3
        self.request = data

    def recv(self, max_size):
        nonce = int.from_bytes(self.request[40:48], "big")
        assert nonce
        return self.build_response(nonce)[:max_size]


@pytest.mark.parametrize("offset", [0.361, -0.219])
def test_ntp_signed_offset_rtt_and_era_after_2036(monkeypatch, offset):
    t1 = datetime(2041, 6, 10, tzinfo=UTC).timestamp()
    stamps = iter((protocols._Stamp(t1, 10.0), protocols._Stamp(t1 + 0.12, 10.12)))
    monkeypatch.setattr(protocols._Stamp, "now", staticmethod(stamps.__next__))
    # Out and back both take 40 ms, with 40 ms of server processing.
    stream = _ScriptedDatagram(lambda nonce: _reply(nonce, t1 + offset + .04, t1 + offset + .08))
    result = protocols._query_ntp(stream, monotonic() + 2, "local-test")
    assert result.offset_s == pytest.approx(offset, abs=0.000001)
    assert result.rtt_s == pytest.approx(0.08, abs=0.000001)
    assert result.uncertainty_s >= 0.039999
    assert result.measured_at.year == 2041
    assert result.protocol is TimeProtocol.SNTP
    assert result.stratum == 2
    assert result.can_correct


@pytest.mark.parametrize("issue, code", [
    ("replayed", "packet"), ("truncated", "packet"), ("bad_mode", "packet"),
    ("backwards", "packet"), ("unsync", "unsynchronized"), ("rate", "kod"),
    ("jump", "clock_step"),
])
def test_ntp_rejects_unusable_replies_and_clock_steps(monkeypatch, issue, code):
    t1 = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    t4 = t1 + 0.1 if issue != "jump" else t1 + 12
    stamps = iter((protocols._Stamp(t1, 3.0), protocols._Stamp(t4, 3.1)))
    monkeypatch.setattr(protocols._Stamp, "now", staticmethod(stamps.__next__))

    def response(nonce):
        if issue == "replayed":
            nonce ^= 1
        if issue == "truncated":
            return _reply(nonce, t1 + .02, t1 + .03)[:-8]
        if issue == "rate":
            return _reply(nonce, t1 + .02, t1 + .03, stratum=0, reference=b"RATE")
        flags = {"bad_mode": 0x25, "unsync": 0xE4}.get(issue, 0x24)
        finish = t1 - .01 if issue == "backwards" else t1 + .03
        return _reply(nonce, t1 + .02, finish, flags=flags)

    with pytest.raises(TimeQueryError) as outcome:
        protocols._query_ntp(_ScriptedDatagram(response), monotonic() + 2, "local-test")
    assert outcome.value.code == code
    if issue == "rate":
        assert outcome.value.retry_after_s == 64


def _start_peer(listener, serve):
    errors = []

    def run():
        try:
            serve(listener)
        except Exception as exc:
            errors.append(exc)

    listener.settimeout(2.0)
    listener.bind(("127.0.0.1", 0))
    if listener.type == socket.SOCK_STREAM:
        listener.listen(1)
    worker = Thread(target=run, daemon=True)
    worker.start()
    return listener.getsockname()[1], worker, errors


def test_ntp_queries_a_real_ephemeral_udp_peer():
    def serve(listener):
        packet, peer = listener.recvfrom(512)
        now = wall_time_ns() / 1e9 + 15
        nonce = int.from_bytes(packet[40:48], "big")
        listener.sendto(_reply(nonce, now, now), peer)

    with socket.socket(type=socket.SOCK_DGRAM) as listener:
        port, worker, errors = _start_peer(listener, serve)
        result = measure_time("127.0.0.1", "ntp", port=port)
        worker.join(2)
        assert not errors
    assert result.offset_s == pytest.approx(15, abs=.1)
    assert result.can_correct


@pytest.mark.parametrize("protocol, transport", [
    (TimeProtocol.TIME_TCP, socket.SOCK_STREAM), (TimeProtocol.TIME_UDP, socket.SOCK_DGRAM),
])
def test_legacy_time_measurement_never_grants_correction(protocol, transport):
    def network_time():
        return int(wall_time_ns() / 1e9 + protocols._NTP_EPOCH + 15).to_bytes(4, "big")

    def serve(listener):
        if transport == socket.SOCK_STREAM:
            client, _address = listener.accept()
            with client:
                response = network_time()
                client.sendall(response[:2])
                client.sendall(response[2:])
        else:
            empty, peer = listener.recvfrom(128)
            assert empty == b""
            listener.sendto(network_time(), peer)

    with socket.socket(type=transport) as listener:
        port, worker, errors = _start_peer(listener, serve)
        result = measure_time("127.0.0.1", protocol, port=port)
        worker.join(2)
        assert not errors
    assert result.offset_s == pytest.approx(15, abs=.7)
    assert result.uncertainty_s >= .5
    assert not result.can_correct


@pytest.mark.parametrize("age", ["0", "30"])
def test_http_date_uses_uncached_result_only(age):
    def serve(listener):
        client, _address = listener.accept()
        with client:
            assert client.recv(1024).startswith(b"HEAD /clock HTTP/1.1\r\n")
            now = datetime.fromtimestamp(wall_time_ns() / 1e9 + 20, UTC)
            stamp = format_datetime(now, usegmt=True)
            client.sendall(f"HTTP/1.1 200 OK\r\nDate: {stamp}\r\nAge: {age}\r\n\r\n".encode("ascii"))

    with socket.socket() as listener:
        port, worker, errors = _start_peer(listener, serve)
        endpoint = f"http://127.0.0.1:{port}/clock"
        if age == "0":
            result = measure_time(endpoint, TimeProtocol.HTTP)
            assert result.offset_s == pytest.approx(20, abs=.7)
            assert result.uncertainty_s >= .5
            assert not result.can_correct
        else:
            with pytest.raises(TimeQueryError, match="fresh HTTP Date"):
                measure_time(endpoint, TimeProtocol.HTTP)
        worker.join(2)
        assert not errors


def test_nonresponding_udp_peer_is_bounded():
    with socket.socket(type=socket.SOCK_DGRAM) as listener:
        listener.bind(("127.0.0.1", 0))
        started = monotonic()
        with pytest.raises(TimeQueryError) as outcome:
            measure_time("127.0.0.1", port=listener.getsockname()[1], timeout_s=.05)
        assert outcome.value.code == "timeout"
        assert monotonic() - started < 1


def test_stalled_dns_cannot_hold_caller_past_query_deadline(monkeypatch):
    release = Event()
    finished = Event()

    def stalled_dns(*_args, **_kwargs):
        release.wait(2)
        finished.set()
        return []

    monkeypatch.setattr(socket, "getaddrinfo", stalled_dns)
    started = monotonic()
    try:
        with pytest.raises(TimeQueryError) as outcome:
            measure_time("slow.localhost", timeout_s=.05)
        assert outcome.value.code == "timeout"
        assert monotonic() - started < 1
    finally:
        release.set()
        assert finished.wait(2)
