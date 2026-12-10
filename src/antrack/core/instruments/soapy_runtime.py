"""Load the private Windows Soapy stack without global plug-in discovery."""

from __future__ import annotations

import ctypes
from functools import cache
from hashlib import file_digest
from importlib import import_module
import json
import os
from pathlib import Path
import sys
from typing import Any

from antrack.core.instruments._soapy_c import SoapyCApi


PRIVATE_ABI = "0.8"
CORE_PATH = Path("bin/SoapySDR.dll")
PLUGIN_PATH = Path("lib/SoapySDR/modules0.8/sdrPlaySupport.dll")
CRT_FILES = ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll")
_LOAD_LOCAL_AND_SYSTEM = 0x00000100 | 0x00000800  # DLL_LOAD_DIR | SYSTEM32
_SDRPLAY_URL = "https://sdrplay.com/hardware-api/"


def _official_sdrplay_api() -> Path | None:
    """Resolve the vendor DLL under the registered 64-bit Program Files folder."""
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion",
            access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            program_files, _ = winreg.QueryValueEx(key, "ProgramFilesDir")
    except OSError:
        return None
    candidate = Path(program_files) / "SDRplay" / "API" / "x64" / "sdrplay_api.dll"
    return candidate if candidate.is_absolute() and candidate.is_file() else None


def _verify_bundle(root: Path) -> dict:
    with (root / "manifest.json").open(encoding="utf-8") as source:
        manifest = json.load(source)
    if (
        manifest.get("version") != 1
        or manifest.get("architecture") != "x64"
        or manifest.get("abi") != PRIVATE_ABI
    ):
        raise ValueError("The private Soapy runtime has an incompatible manifest.")
    for relative in (CORE_PATH, PLUGIN_PATH, *(Path("bin") / name for name in CRT_FILES)):
        path = root / relative
        if not path.resolve().is_relative_to(root):
            raise ValueError(f"Private Soapy file points outside the bundle: {relative}")
        expected = manifest["files"][relative.as_posix()]["sha256"]
        with path.open("rb") as handle:
            if file_digest(handle, "sha256").hexdigest() != expected:
                raise ValueError(f"Private Soapy file failed verification: {relative}")
    return manifest


def _dll(path: Path) -> ctypes.CDLL:
    return ctypes.CDLL(str(path), winmode=_LOAD_LOCAL_AND_SYSTEM)


def _require_unique_library(path: Path) -> None:
    """Reject a process that has already loaded another copy by the same name."""
    kernel = ctypes.WinDLL("kernel32", winmode=0x00000800)
    kernel.GetModuleHandleW.restype = ctypes.c_void_p
    kernel.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    handle = kernel.GetModuleHandleW(path.name)
    if handle is None:
        return
    kernel.GetModuleFileNameW.restype = ctypes.c_uint
    kernel.GetModuleFileNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint]
    filename = ctypes.create_unicode_buffer(32768)
    size = kernel.GetModuleFileNameW(handle, filename, len(filename))
    if not 0 < size < len(filename) or Path(filename.value).resolve() != path.resolve():
        raise OSError(f"Another {path.name} is already loaded in this process.")


@cache
def _private_binding() -> tuple[SoapyCApi | None, dict[str, Any]]:
    status: dict[str, Any] = {"mode": "private", "available": False}
    try:
        root = (Path(sys._MEIPASS) / "soapy_runtime").resolve()
        manifest = _verify_bundle(root)
        status.update(abi=manifest["abi"], core_version=manifest["core_version"], bundle_verified=True)
        core_path = root / CORE_PATH
        _require_unique_library(core_path)

        # Soapy initializes its automatic discovery on first use. Point it at an
        # empty scope and load only the explicitly allowed plug-in by wide path.
        # Process environment changes stay local to this instance of Antrack.
        # A device namespace path has no module directory and stays representable
        # in the legacy ANSI core even when the installation path does not.
        no_discovery = Path(r"\\.\NUL")
        os.environ["SOAPY_SDR_ROOT"] = str(no_discovery)
        os.environ.pop("SOAPY_SDR_PLUGIN_PATH", None)
        crt = tuple(_dll(root / "bin" / name) for name in CRT_FILES)
        api = SoapyCApi(_dll(core_path))
        if api.getABIVersion() != PRIVATE_ABI or api.getLibVersion() != manifest["core_version"]:
            raise OSError("The private Soapy library does not match its manifest.")
        expected = no_discovery / "lib" / "SoapySDR" / f"modules{PRIVATE_ABI}"
        if [Path(path) for path in api.listSearchPaths()] != [expected]:
            raise OSError("The native Soapy loader did not accept its private discovery scope.")
        status["core_loaded"] = True

        vendor_api = _official_sdrplay_api()
        if vendor_api is None:
            status["error"] = f"Install the official SDRplay Hardware API 3.15 (x64) for direct RSP input. {_SDRPLAY_URL}"
            return None, status
        # The plug-in resolves the already loaded official API and private Soapy
        # core by name. All explicit loads use absolute Windows paths.
        _require_unique_library(vendor_api)
        vendor = _dll(vendor_api)
        plugin_path = root / PLUGIN_PATH
        plugin = _dll(plugin_path)
        api.retain_plugin(plugin_path, (*crt, vendor, plugin))
        status.update(available=True, sdrplay_plugin_loaded=True)
        return api, status
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        status["error"] = f"Private SoapySDR runtime unavailable: {error}"
        return None, status


@cache
def load_soapy():
    """Use the platform binding in development and only the private stack when frozen."""
    if getattr(sys, "frozen", False):
        return _private_binding()[0]
    try:
        binding = import_module("SoapySDR")
        if all(hasattr(binding, name) for name in ("SOAPY_SDR_RX", "SOAPY_SDR_CF32", "Device", "Device_enumerate")):
            return binding
    except Exception:  # optional development dependency
        pass
    return None


def runtime_status() -> dict[str, Any]:
    """Report loader results without enumerating or opening hardware."""
    if getattr(sys, "frozen", False):
        return dict(_private_binding()[1])
    return {"mode": "development", "available": load_soapy() is not None}
