from hashlib import sha256
import json
import os
from pathlib import Path
import sys

import pytest

from antrack.core.instruments import soapy_runtime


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
