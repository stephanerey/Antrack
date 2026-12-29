from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import io
import socket
from threading import Event
from unittest.mock import MagicMock

import pytest

from antrack.tracking import custom_ephemeris as csv_ephem
from antrack.tracking.custom_ephemeris import CsvEphemerisCache, read_ephemeris
from antrack.tracking.custom_objects import CustomObject


START = datetime(2026, 12, 29, 12, tzinfo=UTC)
HEADER = b"UTC,RA_hms,DEC_dms\n"
FIRST = b"2026-12-29T12:00:00Z,23:59:00.0,-00:30:00\n"
LAST = b"2026-12-29T12:02:00+00:00,00:01:00.0,+00:30:00\n"
TABLE = HEADER + FIRST + LAST
URL = "https://example.org/tables/objects.csv"


def test_utc_interpolation_wraps_at_midnight_and_stops_at_bounds(tmp_path):
    path = tmp_path / "observer.csv"
    path.write_bytes(b"\xef\xbb\xbf" + TABLE)
    table = read_ephemeris(path)
    assert table.epochs == (START, START + timedelta(minutes=2))
    assert table.at(table.start) == pytest.approx((23 + 59 / 60, -0.5))
    assert table.at(table.end) == pytest.approx((1 / 60, 0.5))
    assert table.at(START + timedelta(minutes=1)) == pytest.approx((0, 0), abs=1e-10)
    assert table.at(table.end + timedelta(microseconds=1)) is None
    assert table.at(table.start - timedelta(microseconds=1)) is None
    with pytest.raises(ValueError, match="UTC"):
        table.at(START.replace(tzinfo=None))


def test_sky_direction_interpolation_uses_short_arc_near_pole(tmp_path):
    path = tmp_path / "near-pole.csv"
    path.write_bytes(HEADER + b"2026-12-29T12:00:00Z,0,80\n2026-12-29T12:02:00Z,12,80\n")
    table = read_ephemeris(path)
    assert table.at(START + timedelta(seconds=30)) == pytest.approx((0, 85))
    assert table.at(START + timedelta(seconds=90)) == pytest.approx((12, 85))


@pytest.mark.parametrize("data", [
    b"UTC,RA,Dec\n" + FIRST + LAST,
    HEADER + FIRST,
    HEADER + FIRST + FIRST,
    HEADER + LAST + FIRST,
    TABLE.replace(b"12:00:00Z", b"12:00:00"),
    TABLE.replace(b"+00:00", b"+01:00", 1),
    TABLE.replace(b"23:59", b"24:00"),
    TABLE.replace(b"-00:30", b"-90:30"),
    TABLE.replace(b"23:59", b"NaN"),
    TABLE.replace(b"23:59", b"12:01"),
    TABLE + b"2026-12-29T12:04:00Z,01:00:00\n",
    TABLE + b"\xff",
])
def test_rejects_malformed_or_ambiguous_tables(tmp_path, data):
    path = tmp_path / "invalid.csv"
    path.write_bytes(data)
    with pytest.raises(ValueError):
        read_ephemeris(path)


def test_local_source_is_bounded_and_can_be_reloaded(tmp_path, monkeypatch):
    path = tmp_path / "source.csv"
    path.write_bytes(TABLE)
    obj = CustomObject("asteroid", "Solar System", "csv", csv_path=str(path))
    cache = CsvEphemerisCache(tmp_path / "cache")
    original = cache.get(obj)
    assert original is not None and not cache.due(obj)
    assert cache.get(obj) is original
    path.write_bytes(TABLE.replace(b"23:59", b"23:58"))
    assert cache.refresh(obj, force=True).samples != original.samples
    monkeypatch.setattr(csv_ephem, "_MAX_SAMPLES", 1)
    with pytest.raises(ValueError, match="samples"):
        read_ephemeris(path)
    monkeypatch.setattr(csv_ephem, "_MAX_BYTES", 10)
    with pytest.raises(ValueError, match="MiB"):
        read_ephemeris(path)
    assert not (tmp_path / "cache").exists()


def test_cache_persists_only_valid_downloads_and_backs_off(tmp_path, monkeypatch):
    clock = [0]
    monkeypatch.setattr(csv_ephem, "monotonic", lambda: clock[0])
    cache = CsvEphemerisCache(tmp_path)
    obj = CustomObject("asteroid", "Solar System", "csv", url=URL)
    assert cache.get(obj) is None and cache.due(obj)
    monkeypatch.setattr(csv_ephem, "_download", lambda url: TABLE)
    original = cache.refresh(obj)
    assert not cache.due(obj) and cache.get(obj) is original
    assert cache.get(replace(obj, url=URL + "?table=2")) is None
    clock[0] += 3601
    assert cache.due(obj)
    monkeypatch.setattr(csv_ephem, "_download", lambda url: b"<html>not an ephemeris</html>")
    with pytest.raises(ValueError, match="CSV"):
        cache.refresh(obj)
    assert cache.error(obj) and not cache.due(obj)
    assert cache.get(obj) is original
    assert CsvEphemerisCache(tmp_path).get(obj) == original
    clock[0] += 301
    assert cache.due(obj)


def test_reads_continue_during_a_worker_refresh(tmp_path, monkeypatch):
    cache = CsvEphemerisCache(tmp_path)
    obj = CustomObject("asteroid", "Solar System", "csv", url=URL)
    monkeypatch.setattr(csv_ephem, "_download", lambda url: TABLE)
    old = cache.refresh(obj)
    requested, release = Event(), Event()

    def download(url):
        requested.set()
        assert release.wait(5)
        return TABLE.replace(b"23:59", b"23:58")

    monkeypatch.setattr(csv_ephem, "_download", download)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(cache.refresh, obj, True)
        try:
            assert requested.wait(5)
            assert cache.get(obj) is old and not cache.due(obj)
        finally:
            release.set()
        assert future.result() != old
    assert CsvEphemerisCache(tmp_path).get(obj) == cache.get(obj)


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.3.2", "::1", "169.254.169.254", "224.0.0.1"])
def test_download_rejects_mixed_public_and_private_answers(monkeypatch, address):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 443)),
    ])
    with pytest.raises(ValueError, match="public"):
        csv_ephem._download(URL)


def test_tls_uses_original_hostname_and_vetted_ip_without_reresolving(monkeypatch):
    resolve = MagicMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 443))])
    sock = MagicMock()
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "socket", sock)
    connection = csv_ephem._PublicHTTPSConnection("example.org")
    connection._context = MagicMock()
    connection.connect()
    resolve.assert_called_once_with("example.org", 443, type=socket.SOCK_STREAM)
    raw = sock.return_value.__enter__.return_value
    raw.connect.assert_called_once_with(("8.8.8.8", 443))
    connection._context.wrap_socket.assert_called_once_with(raw, server_hostname="example.org")


def test_download_rejects_redirects_and_incomplete_responses(monkeypatch):
    monkeypatch.setattr(csv_ephem._PublicHTTPSConnection, "request", lambda *a, **k: None)
    response = io.BytesIO(TABLE)
    response.status = 302
    monkeypatch.setattr(csv_ephem._PublicHTTPSConnection, "getresponse", lambda self: response)
    with pytest.raises(ValueError, match="HTTP 302"):
        csv_ephem._download(URL)
    response = io.BytesIO(TABLE)
    response.status = 200
    response.length = len(TABLE) + 10
    with pytest.raises(ValueError, match="Incomplete"):
        csv_ephem._download(URL)
