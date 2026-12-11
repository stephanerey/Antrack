"""Antrack's binding for the SoapySDR 0.8 C API used by the Windows bundle.

Types and function signatures follow the SoapySDR 0.8 public headers
(Boost Software License 1.0). See the bundle's SoapySDR notice.
"""

from __future__ import annotations

import ctypes as c
from dataclasses import dataclass
from pathlib import Path

import numpy as np


_StringArray = c.POINTER(c.c_char_p)


class _Kwargs(c.Structure):
    _fields_ = [("size", c.c_size_t), ("keys", _StringArray), ("values", _StringArray)]


class _Range(c.Structure):
    _fields_ = [("minimum", c.c_double), ("maximum", c.c_double), ("step", c.c_double)]


class _ArgInfo(c.Structure):
    _fields_ = [
        ("key", c.c_char_p),
        ("value", c.c_char_p),
        ("name", c.c_char_p),
        ("description", c.c_char_p),
        ("units", c.c_char_p),
        ("type", c.c_int),
        ("range", _Range),
        ("option_count", c.c_size_t),
        ("options", _StringArray),
        ("option_names", _StringArray),
    ]


def _text(value: bytes | None) -> str:
    return value.decode("utf-8", errors="replace") if value else ""


def _kwargs(values: dict[str, str] | None) -> _Kwargs:
    pairs = values or {}
    return _Kwargs(
        len(pairs),
        (c.c_char_p * len(pairs))(*(str(key).encode("utf-8") for key in pairs)),
        (c.c_char_p * len(pairs))(*(str(value).encode("utf-8") for value in pairs.values())),
    )


@dataclass(frozen=True, slots=True)
class _Setting:
    key: str


@dataclass(frozen=True, slots=True)
class _StreamResult:
    ret: int
    flags: int
    timeNs: int


class SoapyCApi:
    """Expose the subset of the Python Soapy API needed by SdrClient."""

    SOAPY_SDR_RX = 1
    SOAPY_SDR_CF32 = "CF32"
    SOAPY_SDR_TIMEOUT = -1
    SOAPY_SDR_OVERFLOW = -4

    def __init__(self, library: c.CDLL) -> None:
        self._library = library
        self._plugin_path: Path | None = None
        self._retained_libraries: tuple[c.CDLL, ...] = ()
        device = (c.c_void_p,)
        channel = (*device, c.c_int, c.c_size_t)
        stream = (*device, c.c_void_p)
        size_pointer = c.POINTER(c.c_size_t)
        kwargs_pointer = c.POINTER(_Kwargs)
        signatures = {
            "getLibVersion": (c.c_char_p,),
            "getABIVersion": (c.c_char_p,),
            "listSearchPaths": (_StringArray, size_pointer),
            "free": (None, c.c_void_p),
            "Strings_clear": (None, c.POINTER(_StringArray), c.c_size_t),
            "KwargsList_clear": (None, kwargs_pointer, c.c_size_t),
            "ArgInfoList_clear": (None, c.POINTER(_ArgInfo), c.c_size_t),
            "Device_lastError": (c.c_char_p,),
            "Device_enumerate": (kwargs_pointer, kwargs_pointer, size_pointer),
            "Device_make": (c.c_void_p, kwargs_pointer),
            "Device_unmake": (c.c_int, *device),
            "Device_listAntennas": (_StringArray, *channel, size_pointer),
            "Device_listGains": (_StringArray, *channel, size_pointer),
            "Device_listSampleRates": (c.POINTER(c.c_double), *channel, size_pointer),
            "Device_getSettingInfo": (c.POINTER(_ArgInfo), *device, size_pointer),
            "Device_writeSetting": (c.c_int, *device, c.c_char_p, c.c_char_p),
            "Device_setGain": (c.c_int, *channel, c.c_double),
            "Device_setGainElement": (c.c_int, *channel, c.c_char_p, c.c_double),
            "Device_setGainMode": (c.c_int, *channel, c.c_bool),
            "Device_setFrequencyCorrection": (c.c_int, *channel, c.c_double),
            "Device_setSampleRate": (c.c_int, *channel, c.c_double),
            "Device_setFrequency": (c.c_int, *channel, c.c_double, kwargs_pointer),
            "Device_setAntenna": (c.c_int, *channel, c.c_char_p),
            "Device_setupStream": (
                c.c_void_p, *device, c.c_int, c.c_char_p, size_pointer, c.c_size_t, kwargs_pointer,
            ),
            "Device_activateStream": (c.c_int, *stream, c.c_int, c.c_longlong, c.c_size_t),
            "Device_deactivateStream": (c.c_int, *stream, c.c_int, c.c_longlong),
            "Device_closeStream": (c.c_int, *stream),
            "Device_readStream": (
                c.c_int, *stream, c.POINTER(c.c_void_p), c.c_size_t,
                c.POINTER(c.c_int), c.POINTER(c.c_longlong), c.c_long,
            ),
        }
        for symbol, (result, *arguments) in signatures.items():
            prefix = "SoapySDR" if symbol.startswith(("Device_", "Strings_", "KwargsList_", "ArgInfoList_")) else "SoapySDR_"
            function = getattr(library, f"{prefix}{symbol}")
            function.restype = result
            function.argtypes = arguments
            setattr(self, f"_{symbol}", function)

    def _check(self, result: int) -> None:
        if result != 0:
            raise RuntimeError(_text(self._Device_lastError()) or f"SoapySDR error {result}")

    def _strings(self, function, *arguments) -> list[str]:
        length = c.c_size_t()
        values = function(*arguments, c.byref(length))
        try:
            return [_text(values[index]) for index in range(length.value)] if values else []
        finally:
            if values:
                self._Strings_clear(c.byref(values), length.value)

    def getLibVersion(self) -> str:
        return _text(self._getLibVersion())

    def getABIVersion(self) -> str:
        return _text(self._getABIVersion())

    def listSearchPaths(self) -> list[str]:
        length = c.c_size_t()
        values = self._listSearchPaths(c.byref(length))
        try:
            return [values[index].decode("mbcs") for index in range(length.value)] if values else []
        finally:
            if values:
                self._Strings_clear(c.byref(values), length.value)

    def listModules(self) -> list[str]:
        return [str(self._plugin_path)] if self._plugin_path is not None else []

    def retain_plugin(self, path: Path, libraries: tuple[c.CDLL, ...]) -> None:
        self._plugin_path = path
        self._retained_libraries = libraries

    def Device_enumerate(self, args: dict[str, str] | None = None) -> list[dict[str, str]]:
        options = _kwargs(args)
        count = c.c_size_t()
        values = self._Device_enumerate(c.byref(options), c.byref(count))
        try:
            return [
                {_text(entry.keys[index]): _text(entry.values[index]) for index in range(entry.size)}
                for entry in (values[index] for index in range(count.value))
            ] if values else []
        finally:
            if values:
                self._KwargsList_clear(values, count.value)

    def Device(self, args: dict[str, str]) -> _Device:
        options = _kwargs(args)
        handle = self._Device_make(c.byref(options))
        if not handle:
            raise RuntimeError(_text(self._Device_lastError()) or "Could not open SoapySDR device.")
        return _Device(self, handle)


class _Device:
    def __init__(self, api: SoapyCApi, handle: int) -> None:
        self._api = api
        self._handle = handle

    def __del__(self) -> None:
        self._api._Device_unmake(self._handle)

    def listAntennas(self, direction: int, channel: int) -> list[str]:
        return self._api._strings(self._api._Device_listAntennas, self._handle, direction, channel)

    def listGains(self, direction: int, channel: int) -> list[str]:
        return self._api._strings(self._api._Device_listGains, self._handle, direction, channel)

    def listSampleRates(self, direction: int, channel: int) -> list[float]:
        count = c.c_size_t()
        values = self._api._Device_listSampleRates(self._handle, direction, channel, c.byref(count))
        try:
            return list(values[:count.value]) if values else []
        finally:
            self._api._free(values)

    def getSettingInfo(self) -> list[_Setting]:
        count = c.c_size_t()
        values = self._api._Device_getSettingInfo(self._handle, c.byref(count))
        try:
            return [_Setting(_text(values[index].key)) for index in range(count.value)] if values else []
        finally:
            if values:
                self._api._ArgInfoList_clear(values, count.value)

    def writeSetting(self, key: str, value: str) -> None:
        self._api._check(self._api._Device_writeSetting(self._handle, key.encode("utf-8"), value.encode("utf-8")))

    def setGain(self, direction: int, channel: int, gain_or_name: float | str, gain: float | None = None) -> None:
        if gain is None:
            result = self._api._Device_setGain(self._handle, direction, channel, float(gain_or_name))
        else:
            result = self._api._Device_setGainElement(
                self._handle, direction, channel, str(gain_or_name).encode("utf-8"), gain,
            )
        self._api._check(result)

    def setGainMode(self, direction: int, channel: int, automatic: bool) -> None:
        self._api._check(self._api._Device_setGainMode(self._handle, direction, channel, automatic))

    def setFrequencyCorrection(self, direction: int, channel: int, ppm: float) -> None:
        self._api._check(self._api._Device_setFrequencyCorrection(self._handle, direction, channel, ppm))

    def setSampleRate(self, direction: int, channel: int, rate: float) -> None:
        self._api._check(self._api._Device_setSampleRate(self._handle, direction, channel, rate))

    def setFrequency(self, direction: int, channel: int, frequency: float) -> None:
        self._api._check(self._api._Device_setFrequency(self._handle, direction, channel, frequency, None))

    def setAntenna(self, direction: int, channel: int, name: str) -> None:
        self._api._check(self._api._Device_setAntenna(self._handle, direction, channel, name.encode("utf-8")))

    def setupStream(self, direction: int, format_name: str) -> int:
        handle = self._api._Device_setupStream(self._handle, direction, format_name.encode("ascii"), None, 0, None)
        if not handle:
            raise RuntimeError(_text(self._api._Device_lastError()) or "Could not initialize the SDR stream.")
        return handle

    def activateStream(self, stream: int, flags: int = 0, timeNs: int = 0, numElems: int = 0) -> None:
        self._api._check(self._api._Device_activateStream(self._handle, stream, flags, timeNs, numElems))

    def deactivateStream(self, stream: int, flags: int = 0, timeNs: int = 0) -> None:
        self._api._check(self._api._Device_deactivateStream(self._handle, stream, flags, timeNs))

    def closeStream(self, stream: int) -> None:
        self._api._check(self._api._Device_closeStream(self._handle, stream))

    def readStream(
        self, stream: int, buffers: list[np.ndarray], numElems: int, timeoutUs: int = 100000,
    ) -> _StreamResult:
        if numElems <= 0 or len(buffers) != 1:
            raise ValueError("The receiver expects a single CF32 stream.")
        buffer = buffers[0]
        if (buffer.dtype != np.complex64 or not buffer.flags.c_contiguous
                or not buffer.flags.writeable or buffer.size < numElems):
            raise ValueError("The CF32 input buffer must be contiguous, writable and large enough.")
        data = (c.c_void_p * 1)(buffer.ctypes.data)
        flags, time_ns = c.c_int(), c.c_longlong()
        status = self._api._Device_readStream(
            self._handle, stream, data, numElems, c.byref(flags), c.byref(time_ns), timeoutUs,
        )
        return _StreamResult(status, flags.value, time_ns.value)
