from contextlib import nullcontext
from datetime import UTC, datetime

import pytest

from antrack.core import windows_time


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(windows_time.sys, "platform", "win32")
    monkeypatch.setattr(windows_time, "_exclusive_clock_update", nullcontext)
    monkeypatch.setattr(windows_time, "_domain_joined", lambda: False)
    monkeypatch.setattr(windows_time, "_policy_managed", lambda: False)
    monkeypatch.setattr(windows_time, "_windows_time_disabled", lambda: True)

    def deny_unmocked_write(_target):
        pytest.fail("The test must replace the clock writer before calling apply.")

    monkeypatch.setattr(windows_time, "_set_system_time", deny_unmocked_write)
    return windows_time.WindowsClock()


@pytest.mark.parametrize(
    ("check", "result", "code"),
    [
        ("_domain_joined", True, "managed_clock"),
        ("_policy_managed", True, "managed_clock"),
        ("_windows_time_disabled", False, "windows_time_enabled"),
    ],
)
def test_managed_clock_or_enabled_service_blocks_correction(clock, monkeypatch, check, result, code):
    monkeypatch.setattr(windows_time, check, lambda: result)
    status = clock.probe()
    assert not status.allowed
    assert status.code == code
    with pytest.raises(windows_time.ClockCorrectionError) as exc:
        clock.apply(0.1)
    assert exc.value.code == code


def test_authority_check_fails_closed_when_state_cannot_be_read(clock, monkeypatch):
    def unreadable():
        raise PermissionError("Access denied")

    monkeypatch.setattr(windows_time, "_windows_time_disabled", unreadable)
    assert clock.probe().code == "authority_unknown"
    with pytest.raises(windows_time.ClockCorrectionError) as exc:
        clock.apply(0.1)
    assert exc.value.code == "authority_unknown"


@pytest.mark.parametrize(
    ("state", "start_type", "available"),
    [
        (windows_time._SERVICE_STOPPED, windows_time._SERVICE_DISABLED, True),
        (windows_time._SERVICE_STOPPED, 3, False),  # On-demand and trigger start remain available.
        (4, windows_time._SERVICE_DISABLED, False),  # Disabling does not stop a running service.
    ],
)
def test_windows_time_must_be_both_stopped_and_disabled(monkeypatch, state, start_type, available):
    def query_status(_service, status):
        status._obj.current_state = state
        return 1

    def query_config(_service, buffer, _buffer_size, size):
        if buffer is None:
            size._obj.value = windows_time.ctypes.sizeof(windows_time._ServiceConfiguration)
            return 0
        cfg = windows_time._ServiceConfiguration.from_buffer(buffer)
        cfg.start_type = start_type
        return 1

    functions = {"QueryServiceStatus": query_status, "QueryServiceConfigW": query_config}
    monkeypatch.setattr(windows_time, "_winapi", lambda _library, name, *_args: functions[name])
    monkeypatch.setattr(windows_time.ctypes, "get_last_error", lambda: windows_time._ERROR_INSUFFICIENT_BUFFER, raising=False)
    assert windows_time._stopped_and_disabled(service=1) is available


@pytest.mark.parametrize(
    ("offset_s", "expected_time", "readback_offset_s"),
    [
        (0.2506, datetime(2026, 12, 10, 0, 0, 0, 51000, tzinfo=UTC), 0.248),
        (-0.3506, datetime(2026, 12, 9, 23, 59, 59, 449000, tzinfo=UTC), -0.354),
    ],
)
def test_applied_offset_is_measured_with_monotonic_elapsed_time(
    clock, monkeypatch, offset_s, expected_time, readback_offset_s,
):
    before = datetime(2026, 12, 9, 23, 59, 59, 800000, tzinfo=UTC)
    before_ns = int(before.timestamp()) * 1_000_000_000 + before.microsecond * 1000
    elapsed_ns = 8_000_000
    after_ns = before_ns + elapsed_ns + round(readback_offset_s * 1_000_000_000)
    pairs = iter(((before_ns, 0), (after_ns, elapsed_ns)))
    times = []
    monkeypatch.setattr(windows_time, "_clock_pair", lambda: next(pairs))
    monkeypatch.setattr(windows_time, "_set_system_time", times.append)
    result = clock.apply(offset_s)
    assert times == [expected_time]
    assert result.requested_offset_s == offset_s
    assert result.applied_offset_s == readback_offset_s
    assert result.measured_at_utc == datetime.fromtimestamp(after_ns / 1_000_000_000, UTC)


def test_privilege_denial_reports_an_actionable_error(clock, monkeypatch):
    def forbidden(_target):
        error = OSError("Access denied")
        error.winerror = 1314
        raise error

    monkeypatch.setattr(windows_time, "_set_system_time", forbidden)
    monkeypatch.setattr(windows_time, "_clock_pair", lambda: (1_790_000_001_000_000_000, 0))
    with pytest.raises(windows_time.ClockCorrectionError, match="Change the system time") as exc:
        clock.apply(0.1)
    assert exc.value.code == "access_denied"


def test_precise_wall_clock_converts_filetime_to_unix_ns(clock, monkeypatch):
    unix_ns = 1_790_000_001_000_000_500
    filetime = windows_time._FILETIME_UNIX_EPOCH + unix_ns // 100

    def read_native(reference):
        reference._obj.dwLowDateTime = filetime & 0xFFFFFFFF
        reference._obj.dwHighDateTime = filetime >> 32

    def winapi(library, function, *_args):
        assert (library, function) == ("kernel32", "GetSystemTimePreciseAsFileTime")
        return read_native

    monkeypatch.setattr(windows_time, "_winapi", winapi)
    assert windows_time.wall_time_ns() == unix_ns


def test_mutex_is_closed_without_releasing_when_another_process_owns_it(monkeypatch):
    operations = []

    def winapi(_library, function, *_args):
        if function == "CreateMutexExW":
            return lambda *_args: 123
        if function == "WaitForSingleObject":
            return lambda handle, timeout: windows_time._WAIT_TIMEOUT
        return lambda handle: operations.append((function, handle))

    monkeypatch.setattr(windows_time, "_winapi", winapi)
    with pytest.raises(windows_time.ClockCorrectionError) as exc:
        with windows_time._exclusive_clock_update():
            pytest.fail("A busy mutex must prevent the update")
    assert exc.value.code == "clock_busy"
    assert operations == [("CloseHandle", 123)]
