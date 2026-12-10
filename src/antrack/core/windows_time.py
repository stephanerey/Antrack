"""Read Windows UTC and apply an authorized correction under a single authority."""

from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import POINTER, Structure, byref, cast, create_string_buffer, wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from math import isfinite
import ctypes
import sys
import time

_FILETIME_UNIX_EPOCH = 116_444_736_000_000_000
_DOMAIN_JOINED = 3
_WORKGROUP_JOIN_STATES = frozenset((1, 2))
_WINDOWS_TIME_POLICY = r"SOFTWARE\Policies\Microsoft\W32Time"
_SC_MANAGER_CONNECT = 0x0001
_SERVICE_QUERY_CONFIG = 0x0001
_SERVICE_QUERY_STATUS = 0x0004
_SERVICE_STOPPED = 0x0001
_SERVICE_DISABLED = 0x0004
_ERROR_ACCESS_DENIED = 5
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_SERVICE_DOES_NOT_EXIST = 1060
_ERROR_PRIVILEGE_NOT_HELD = 1314
_SYNCHRONIZE = 0x0010_0000
_MUTEX_MODIFY_STATE = 0x0001
_WAIT_OBJECT_0 = 0
_WAIT_ABANDONED = 0x80
_WAIT_TIMEOUT = 0x102


@dataclass(frozen=True, slots=True)
class ClockAuthority:
    allowed: bool
    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class ClockCorrection:
    requested_offset_s: float
    applied_offset_s: float
    measured_at_utc: datetime


class ClockCorrectionError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


class _SystemTime(Structure):
    _fields_ = [
        ("year", wintypes.WORD),
        ("month", wintypes.WORD),
        ("day_of_week", wintypes.WORD),
        ("day", wintypes.WORD),
        ("hour", wintypes.WORD),
        ("minute", wintypes.WORD),
        ("second", wintypes.WORD),
        ("millisecond", wintypes.WORD),
    ]


class _ServiceStatus(Structure):
    _fields_ = [
        ("service_type", wintypes.DWORD),
        ("current_state", wintypes.DWORD),
        ("controls_accepted", wintypes.DWORD),
        ("win32_exit_code", wintypes.DWORD),
        ("service_exit_code", wintypes.DWORD),
        ("checkpoint", wintypes.DWORD),
        ("wait_hint", wintypes.DWORD),
    ]


class _ServiceConfiguration(Structure):
    _fields_ = [
        ("service_type", wintypes.DWORD),
        ("start_type", wintypes.DWORD),
        ("error_control", wintypes.DWORD),
        ("binary_path", wintypes.LPWSTR),
        ("load_order_group", wintypes.LPWSTR),
        ("tag_id", wintypes.DWORD),
        ("dependencies", wintypes.LPWSTR),
        ("service_start_name", wintypes.LPWSTR),
        ("display_name", wintypes.LPWSTR),
    ]


@cache
def _library(name: str):
    return ctypes.WinDLL(name, use_last_error=True, winmode=0x0000_0800)  # LOAD_LIBRARY_SEARCH_SYSTEM32


@cache
def _winapi(library: str, name: str, restype, *argtypes):
    function = getattr(_library(library), name)
    function.restype = restype
    function.argtypes = argtypes
    return function


def wall_time_ns() -> int:
    """Return Unix UTC nanoseconds from the high-resolution Windows wall clock."""
    if sys.platform != "win32":
        return time.time_ns()

    data = wintypes.FILETIME()
    read = _winapi("kernel32", "GetSystemTimePreciseAsFileTime", None, POINTER(wintypes.FILETIME))
    read(byref(data))
    ticks = data.dwHighDateTime << 32 | data.dwLowDateTime
    return (ticks - _FILETIME_UNIX_EPOCH) * 100


def _domain_joined() -> bool:
    get_join = _winapi(
        "netapi32", "NetGetJoinInformation", wintypes.DWORD,
        wintypes.LPCWSTR, POINTER(wintypes.LPVOID), POINTER(wintypes.DWORD),
    )
    free = _winapi("netapi32", "NetApiBufferFree", wintypes.DWORD, wintypes.LPVOID)
    name = wintypes.LPVOID()
    state = wintypes.DWORD()
    try:
        status = get_join(None, byref(name), byref(state))
        if status:
            raise ctypes.WinError(status)
        if state.value == _DOMAIN_JOINED:
            return True
        if state.value in _WORKGROUP_JOIN_STATES:
            return False
        raise OSError("The Windows domain join status is unknown.")
    finally:
        if name:
            free(name)


def _policy_managed() -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WINDOWS_TIME_POLICY, access=winreg.KEY_READ) as key:
            subkey_count, value_count, _ = winreg.QueryInfoKey(key)
            return bool(subkey_count or value_count)
    except FileNotFoundError:
        return False


def _windows_time_disabled() -> bool:
    open_manager = _winapi(
        "advapi32", "OpenSCManagerW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    )
    open_service = _winapi(
        "advapi32", "OpenServiceW", wintypes.HANDLE, wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD,
    )
    close = _winapi("advapi32", "CloseServiceHandle", wintypes.BOOL, wintypes.HANDLE)
    manager = open_manager(None, None, _SC_MANAGER_CONNECT)
    if not manager:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        service = open_service(manager, "W32Time", _SERVICE_QUERY_STATUS | _SERVICE_QUERY_CONFIG)
        if not service:
            error = ctypes.get_last_error()
            if error == _ERROR_SERVICE_DOES_NOT_EXIST:
                return True
            raise ctypes.WinError(error)
        try:
            return _stopped_and_disabled(service)
        finally:
            close(service)
    finally:
        close(manager)


def _stopped_and_disabled(service) -> bool:
    query_status = _winapi(
        "advapi32", "QueryServiceStatus", wintypes.BOOL, wintypes.HANDLE, POINTER(_ServiceStatus),
    )
    status = _ServiceStatus()
    if not query_status(service, byref(status)):
        raise ctypes.WinError(ctypes.get_last_error())
    if status.current_state != _SERVICE_STOPPED:
        return False

    query_config = _winapi(
        "advapi32", "QueryServiceConfigW", wintypes.BOOL,
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, POINTER(wintypes.DWORD),
    )
    size = wintypes.DWORD()
    query_config(service, None, 0, byref(size))
    error = ctypes.get_last_error()
    if error != _ERROR_INSUFFICIENT_BUFFER:
        raise ctypes.WinError(error)
    if not ctypes.sizeof(_ServiceConfiguration) <= size.value <= 8192:
        raise OSError("Unexpected Windows Time service configuration size.")
    storage = create_string_buffer(size.value)
    if not query_config(service, storage, size.value, byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    config = cast(storage, POINTER(_ServiceConfiguration)).contents
    return config.start_type == _SERVICE_DISABLED


@contextmanager
def _exclusive_clock_update() -> Iterator[None]:
    create_mutex = _winapi(
        "kernel32", "CreateMutexExW", wintypes.HANDLE,
        wintypes.LPVOID, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
    )
    wait = _winapi("kernel32", "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
    release = _winapi("kernel32", "ReleaseMutex", wintypes.BOOL, wintypes.HANDLE)
    close = _winapi("kernel32", "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    handle = create_mutex(None, r"Global\Antrack.ClockCorrection", 0, _SYNCHRONIZE | _MUTEX_MODIFY_STATE)
    if not handle:
        error = ctypes.WinError(ctypes.get_last_error())
        raise ClockCorrectionError("authority_unknown", f"Could not open the Windows clock update lock: {error}")
    try:
        state = wait(handle, 0)
        if state == _WAIT_TIMEOUT:
            raise ClockCorrectionError("clock_busy", "Another Antrack instance is correcting the clock.")
        if state not in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            error = ctypes.WinError(ctypes.get_last_error())
            raise ClockCorrectionError("authority_unknown", f"Could not acquire the Windows clock update lock: {error}")
        try:
            yield
        finally:
            release(handle)
    finally:
        close(handle)


def _clock_pair() -> tuple[int, int]:
    before = time.monotonic_ns()
    wall = wall_time_ns()
    return wall, (before + time.monotonic_ns()) // 2


def _set_system_time(target_utc: datetime) -> None:
    reading = _SystemTime(
        target_utc.year, target_utc.month, 0, target_utc.day,
        target_utc.hour, target_utc.minute, target_utc.second, target_utc.microsecond // 1000,
    )
    set_time = _winapi("kernel32", "SetSystemTime", wintypes.BOOL, POINTER(_SystemTime))
    if not set_time(byref(reading)):
        raise ctypes.WinError(ctypes.get_last_error())


class WindowsClock:
    """Check correction authority independently of measurement and update only on request."""

    def probe(self) -> ClockAuthority:
        if sys.platform != "win32":
            return ClockAuthority(False, "unsupported_platform", "Clock correction requires Windows.")
        try:
            if _domain_joined() or _policy_managed():
                return ClockAuthority(False, "managed_clock", "Windows time is managed by a domain or policy.")
            if not _windows_time_disabled():
                return ClockAuthority(False, "windows_time_enabled", "Windows Time is configured as a clock authority.")
        except OSError as exc:
            return ClockAuthority(False, "authority_unknown", f"Could not verify Windows clock authority: {exc}")
        return ClockAuthority(True, "available", "Windows clock correction is available with the required permission.")

    def apply(self, offset_s: float) -> ClockCorrection:
        if sys.platform != "win32":
            authority = self.probe()
            raise ClockCorrectionError(authority.code, authority.detail)
        if not isfinite(offset_s):
            raise ClockCorrectionError("invalid_offset", "The clock offset must be finite.")

        try:
            with _exclusive_clock_update():
                authority = self.probe()
                if not authority.allowed:
                    raise ClockCorrectionError(authority.code, authority.detail)
                before_wall, before_monotonic = _clock_pair()
                target_ns = before_wall + round(offset_s * 1_000_000_000)
                rounded_ms = (target_ns + 500_000) // 1_000_000
                seconds, milliseconds = divmod(rounded_ms, 1000)
                target_utc = datetime.fromtimestamp(seconds, UTC).replace(microsecond=milliseconds * 1000)
                _set_system_time(target_utc)
                after_wall, after_monotonic = _clock_pair()
        except (OverflowError, ValueError) as exc:
            raise ClockCorrectionError("invalid_offset", "The correction is outside the supported date range.") from exc
        except OSError as exc:
            if getattr(exc, "winerror", None) in (_ERROR_ACCESS_DENIED, _ERROR_PRIVILEGE_NOT_HELD):
                raise ClockCorrectionError("access_denied", "Windows requires the Change the system time user right.") from exc
            raise ClockCorrectionError("correction_failed", f"Windows clock correction failed: {exc}") from exc

        applied_ns = (after_wall - before_wall) - (after_monotonic - before_monotonic)
        seconds, nanoseconds = divmod(after_wall, 1_000_000_000)
        measured_at_utc = datetime.fromtimestamp(seconds, UTC).replace(microsecond=nanoseconds // 1000)
        return ClockCorrection(offset_s, applied_ns / 1_000_000_000, measured_at_utc)
