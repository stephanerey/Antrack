import ctypes
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import numpy as np
import pytest

from antrack.core.instruments import soapy_runtime
from antrack.core.instruments._soapy_c import SoapyCApi


def test_client_opens_reads_and_closes_a_bundled_soapy_stream(monkeypatch):
    """Exercise the packaged adapter and the real client, replacing only the DLL and discovery."""
    from antrack.core.instruments import sdr_client

    library = Mock()
    api = SoapyCApi(library)
    monkeypatch.setattr(sdr_client, "SoapySDR", api)
    monkeypatch.setattr(sdr_client, "SOAPY_SDR_RX", api.SOAPY_SDR_RX)
    monkeypatch.setattr(sdr_client, "SOAPY_SDR_CF32", api.SOAPY_SDR_CF32)
    monkeypatch.setattr(api, "Device_enumerate", lambda: [{"driver": "sdrplay"}])
    library.SoapySDRDevice_make.return_value = 11
    library.SoapySDRDevice_setupStream.return_value = 12
    for name in ("listAntennas", "listSampleRates", "listGains", "getSettingInfo"):
        getattr(library, f"SoapySDRDevice_{name}").return_value = None
    for name in (
        "setSampleRate", "setFrequency", "setGainMode", "setGain", "setAntenna",
        "setFrequencyCorrection", "activateStream", "deactivateStream", "closeStream", "unmake",
    ):
        getattr(library, f"SoapySDRDevice_{name}").return_value = 0

    iq = np.array([0.25 + 0.5j, -0.5 - 0.25j], dtype=np.complex64)

    def read_samples(device, stream, buffers, count, flags, time_ns, timeout):
        assert (device, stream) == (11, 12)
        assert count >= iq.size and timeout > 0
        ctypes.memmove(buffers[0], iq.ctypes.data, iq.nbytes)
        ctypes.cast(flags, ctypes.POINTER(ctypes.c_int))[0] = sdr_client.SOAPY_SDR_HAS_TIME
        ctypes.cast(time_ns, ctypes.POINTER(ctypes.c_longlong))[0] = 0
        return iq.size

    library.SoapySDRDevice_readStream.side_effect = read_samples
    client = sdr_client.SdrClient(settings={"SDR": {"source_mode": "soapy"}})
    try:
        assert client.mode == "hardware"
        client._open_stream()
        library.SoapySDRDevice_setupStream.assert_called_once_with(11, api.SOAPY_SDR_RX, b"CF32", None, 0, None)
        library.SoapySDRDevice_activateStream.assert_called_once_with(11, 12, 0, 0, 0)
        block = client._read_next_block()
        np.testing.assert_array_equal(block.samples, iq)
        assert block.driver_flags == sdr_client.SOAPY_SDR_HAS_TIME
        assert block.driver_timestamp_ns == 0
        assert block.received_monotonic is not None
    finally:
        client.close()
    library.SoapySDRDevice_deactivateStream.assert_called_once_with(11, 12, 0, 0)
    library.SoapySDRDevice_closeStream.assert_called_once_with(11, 12)


def test_bundled_soapy_preserves_stream_flags_timing_and_errors():
    library = Mock()
    api = SoapyCApi(library)
    library.SoapySDRDevice_make.return_value = 11
    library.SoapySDRDevice_activateStream.return_value = 0
    library.SoapySDRDevice_deactivateStream.return_value = 0
    device = api.Device({})
    device.activateStream(12, flags=4, timeNs=5_000_000_000, numElems=256)
    library.SoapySDRDevice_activateStream.assert_called_once_with(11, 12, 4, 5_000_000_000, 256)
    device.deactivateStream(12, 4, 6_000_000_000)
    library.SoapySDRDevice_deactivateStream.assert_called_once_with(11, 12, 4, 6_000_000_000)

    library.SoapySDRDevice_activateStream.return_value = -2
    library.SoapySDRDevice_lastError.return_value = b"Driver unavailable"
    with pytest.raises(RuntimeError, match="Driver unavailable"):
        device.activateStream(12)
    library.SoapySDRDevice_activateStream.assert_called_with(11, 12, 0, 0, 0)


@pytest.fixture
def frozen_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setenv("SOAPY_SDR_ROOT", "foreign-root")
    monkeypatch.setenv("SOAPY_SDR_PLUGIN_PATH", "foreign-plugin")
    monkeypatch.setattr(soapy_runtime, "_require_unique_library", lambda _path: None)
    root = tmp_path / "soapy_runtime"
    resources = (
        soapy_runtime.CORE_PATH,
        soapy_runtime.PLUGIN_PATH,
        *(Path("bin") / name for name in soapy_runtime.CRT_FILES),
    )
    checksums = {}
    for relative in resources:
        resource = root / relative
        resource.parent.mkdir(parents=True, exist_ok=True)
        content = relative.name.encode("ascii")
        resource.write_bytes(content)
        checksums[relative.as_posix()] = {"sha256": sha256(content).hexdigest()}
    (root / "manifest.json").write_text(json.dumps({
        "version": 1, "architecture": "x64", "abi": "0.8", "core_version": "fixture",
        "files": checksums,
    }), encoding="utf-8")
    soapy_runtime._private_binding.cache_clear()
    soapy_runtime.load_soapy.cache_clear()
    yield root
    soapy_runtime.load_soapy.cache_clear()
    soapy_runtime._private_binding.cache_clear()


def test_missing_sdrplay_api_preserves_other_sources(frozen_runtime, monkeypatch):
    loaded = []

    class FakeBinding:
        def __init__(self, _library):
            pass

        def getLibVersion(self):
            return "fixture"

        def getABIVersion(self):
            return "0.8"

        def listSearchPaths(self):
            return [str(Path(os.environ["SOAPY_SDR_ROOT"]) / "lib/SoapySDR/modules0.8")]

    previous_path = os.environ["PATH"]
    monkeypatch.setattr(soapy_runtime, "_dll", lambda path: loaded.append(path) or path)
    monkeypatch.setattr(soapy_runtime, "SoapyCApi", FakeBinding)
    monkeypatch.setattr(soapy_runtime, "_official_sdrplay_api", lambda: None)
    monkeypatch.setattr(soapy_runtime, "import_module", lambda _: pytest.fail("No installed fallback"))
    assert soapy_runtime.load_soapy() is None
    status = soapy_runtime.runtime_status()
    assert status["bundle_verified"] and status["core_loaded"]
    assert not status["available"]
    assert "https://sdrplay.com/hardware-api/" in status["error"]
    assert loaded == [
        *(frozen_runtime / "bin" / name for name in soapy_runtime.CRT_FILES),
        frozen_runtime / soapy_runtime.CORE_PATH,
    ]
    assert os.environ["PATH"] == previous_path
    assert "SOAPY_SDR_PLUGIN_PATH" not in os.environ


def test_frozen_loader_rejects_a_changed_dll_without_loading_anything(frozen_runtime, monkeypatch):
    (frozen_runtime / soapy_runtime.PLUGIN_PATH).write_bytes(b"incompatible")
    monkeypatch.setattr(soapy_runtime, "_dll", lambda _: pytest.fail("Invalid package must not load DLLs"))
    monkeypatch.setattr(soapy_runtime, "import_module", lambda _: pytest.fail("No installed fallback"))
    status = soapy_runtime.runtime_status()
    assert soapy_runtime.load_soapy() is None
    assert not status["available"]
    assert "failed verification" in status["error"]


def test_frozen_loader_refuses_a_core_already_loaded_from_elsewhere(frozen_runtime, monkeypatch):
    def foreign(path):
        assert path == frozen_runtime / soapy_runtime.CORE_PATH
        raise OSError("Another SoapySDR.dll is already loaded in this process.")

    monkeypatch.setattr(soapy_runtime, "_require_unique_library", foreign)
    monkeypatch.setattr(soapy_runtime, "_dll", lambda _: pytest.fail("Do not mix copies of SoapySDR"))
    status = soapy_runtime.runtime_status()
    assert status["bundle_verified"]
    assert not status["available"]
    assert "already loaded" in status["error"]
