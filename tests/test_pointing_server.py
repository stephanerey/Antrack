from collections import deque
from contextlib import contextmanager
import io
from itertools import count
import json
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, get_ident
from time import monotonic, sleep

import pytest

from antrack.core import pointing_server
from antrack.core.pointing_server import PointingServer
from scripts.pointing_client import read_snapshots


_HOST = "127.0.0.1"


def _wait_for(predicate, timeout=5.0):
    deadline = monotonic() + timeout
    while not predicate():
        assert monotonic() < deadline, "Pointing server did not reach the expected state"
        sleep(0.01)


def _sample(sequence=1, **fields):
    return {"version": 1, "type": "pointing", "sequence": sequence, **fields}


@contextmanager
def _running_server(snapshot, *, max_clients=8, interval_s=0.03):
    server = PointingServer(_HOST, 0, snapshot=snapshot, interval_s=interval_s, max_clients=max_clients)
    server.start()
    try:
        _wait_for(lambda: server.status.state != "starting")
        assert server.status.state == "listening", server.status.error
        yield server
    finally:
        server.close()
        assert server.status.state == "stopped"


def test_pointing_server_streams_utf8_off_the_calling_thread_and_client_reconnects():
    gui_thread = get_ident()
    sequences = count(1)

    def snapshot():
        return _sample(next(sequences), origin_thread=get_ident(), target="Étoile\nβ")

    with _running_server(snapshot) as server:
        address = server.status.address
        with socket.create_connection(address, timeout=3) as connection, connection.makefile("rb") as stream:
            line = stream.readline()
            assert b"\xc3\x89toile\\n\xce\xb2" in line
            first = json.loads(line.decode("utf-8"))
            second = next(read_snapshots(stream))
            assert first["origin_thread"] != gui_thread
            assert first["target"] == second["target"] == "Étoile\nβ"
            assert second["sequence"] > first["sequence"]
        _wait_for(lambda: server.status.client_count == 0)

        script = Path(__file__).resolve().parents[1] / "scripts" / "pointing_client.py"
        result = subprocess.run(
            [sys.executable, "-B", str(script), "--host", address[0], "--port", str(address[1]), "--once"],
            check=True, capture_output=True, encoding="utf-8", timeout=5,
        )
        assert json.loads(result.stdout)["sequence"] > second["sequence"]


def test_pointing_server_rejects_extra_clients_and_closes_on_inbound_data():
    with _running_server(_sample, max_clients=1) as server:
        address = server.status.address
        with socket.create_connection(address, timeout=3) as first:
            _wait_for(lambda: server.status.client_count == 1)
            with socket.create_connection(address, timeout=3) as extra:
                try:
                    assert extra.recv(1) == b""
                except ConnectionResetError:
                    pass
            assert server.status.client_count == 1

            first.sendall(b"{}\n")
            _wait_for(lambda: server.status.client_count == 0)
        with socket.create_connection(address, timeout=3) as reconnect, reconnect.makefile("rb") as stream:
            assert next(read_snapshots(stream))["type"] == "pointing"


def test_pointing_server_slow_peer_does_not_block_delivery_or_accumulate_frames(monkeypatch):
    monkeypatch.setattr(pointing_server, "_SEND_DEADLINE_S", 0.25)
    sequences = count(1)
    block = "x" * 32_000

    with _running_server(lambda: _sample(next(sequences), sample=block), interval_s=0.02) as server:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as slow:
            slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            slow.connect(server.status.address)
            _wait_for(lambda: server.status.client_count == 1)
            with socket.create_connection(server.status.address, timeout=3) as fast, fast.makefile("rb") as stream:
                _wait_for(lambda: server.status.client_count == 2)
                last_sequence = 0
                frames = read_snapshots(stream)
                deadline = monotonic() + 5
                while server.status.client_count == 2:
                    sample = next(frames)
                    assert sample["sequence"] > last_sequence
                    assert sample["sample"] == block
                    last_sequence = sample["sequence"]
                    assert monotonic() < deadline
                assert last_sequence > 1
                assert server.status.client_count == 1
                assert next(frames)["sequence"] > last_sequence


def test_pointing_server_recovers_after_a_non_json_snapshot():
    ready = Event()

    def snapshot():
        return _sample(elevation_deg=22.5 if ready.is_set() else float("nan"))

    with _running_server(snapshot) as server:
        with socket.create_connection(server.status.address, timeout=3) as connection, connection.makefile("rb") as stream:
            _wait_for(lambda: server.status.snapshot_error is not None)
            ready.set()
            assert next(read_snapshots(stream))["elevation_deg"] == 22.5
            assert server.status.snapshot_error is None


def test_pointing_server_reports_bind_failure_and_can_restart():
    with socket.create_server((_HOST, 0)) as occupied:
        port = occupied.getsockname()[1]
        server = PointingServer(_HOST, port, interval_s=0.1, snapshot=_sample)
        server.start()
        try:
            _wait_for(lambda: server.status.state != "starting")
            assert server.status.state == "error"
            assert server.status.address is None
            assert server.status.error
        finally:
            server.close()

    server.start()
    try:
        _wait_for(lambda: server.status.state == "listening")
        assert server.status.address == (_HOST, port)
        server.close(timeout=0)
        _wait_for(lambda: server.status.state == "stopped")
    finally:
        server.close()


class _FragmentedInput(io.RawIOBase):
    def __init__(self, chunks):
        self.chunks = deque(chunks)

    def readable(self):
        return True

    def readinto(self, buffer):
        if not self.chunks:
            return 0
        chunk = self.chunks.popleft()
        buffer[: len(chunk)] = chunk
        return len(chunk)


def test_reference_client_assembles_split_and_coalesced_frames():
    frames = [json.dumps(_sample(seq)).encode("utf-8") + b"\n" for seq in (1, 2, 3)]
    with io.BufferedReader(_FragmentedInput([frames[0][:8], frames[0][8:] + frames[1] + frames[2][:5], frames[2][5:]])) as stream:
        assert [sample["sequence"] for sample in read_snapshots(stream)] == [1, 2, 3]


@pytest.mark.parametrize(
    "data, message",
    [
        (b'{"version":1,"type":"pointing"}', "closed during"),
        (b'{"version":2,"type":"pointing"}\n', "Unsupported"),
        (b'{"version":1,"type":"pointing","value":NaN}\n', "Invalid JSON constant"),
        (b" " * pointing_server.MAX_FRAME_BYTES + b"\n", "exceeds"),
    ],
    ids=("no-newline", "unknown-version", "nonfinite", "too-large"),
)
def test_reference_client_rejects_invalid_frames(data, message):
    with pytest.raises(ValueError, match=message):
        list(read_snapshots(io.BytesIO(data)))
