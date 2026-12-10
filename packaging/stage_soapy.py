"""Stage the qualified SoapySDR and SDRplay plug-in pair for AN-SETUP."""

from __future__ import annotations

import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import platform
from shutil import copyfile
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory


CORE_VERSION = "0.8.1-PothosSDR-2021.07.25-vc16-x64"
CORE_ABI = "0.8"
MSVC_VERSION = "14.51.36231"
PINNED_BINARIES = {
    "bin/SoapySDR.dll": "55bee94962583c168629239a69ab42fc98659f7373b97a880255e759d22bb92f",
    "lib/SoapySDR/modules0.8/sdrPlaySupport.dll":
        "724e0e1fd5f7f56d85756c6a9122479d61dc7a48297dd0ebe2488de80b171b59",
}
PINNED_CRT = {
    "vcruntime140.dll": "d1f4225df2cd877dbf130d5668a021dce3f94118455ff5ec952061c30afc9ce7",
    "vcruntime140_1.dll": "a7146c08f89fe5b04541ab507cdb59ff7b44534d4ba3c668a426c6450a03434e",
    "msvcp140.dll": "7c26614e1d733892c2deac7e245ce115504b1d80592dd0a01b08e3e5a55f89ca",
    "msvcp140_1.dll": "206c931bf90fdad8816de3b5e2ef80b2bcaa9406c89ecc05fe6fddffe251e982",
}


def _file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def _is_x64_pe(path: Path) -> bool:
    with path.open("rb") as handle:
        if handle.read(2) != b"MZ":
            return False
        handle.seek(0x3C)
        header = handle.read(4)
        if len(header) != 4:
            return False
        handle.seek(struct.unpack("<I", header)[0])
        return handle.read(6) == b"PE\x00\x00\x64\x86"


def _copy(source: Path, staged: Path, relative: str, expected: str | None = None) -> dict:
    destination = staged / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    copyfile(source, destination)
    digest = _file_sha256(destination)
    if expected is not None and (digest != expected or not _is_x64_pe(destination)):
        raise ValueError(f"{source.name} does not match the pinned x64 runtime input. Refusing to stage it.")
    return {"sha256": digest, "bytes": destination.stat().st_size}


def _default_msvc() -> tuple[Path, Path | None]:
    tools = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft Visual Studio"
    crt_path = Path(f"VC/Redist/MSVC/{MSVC_VERSION}/x64/Microsoft.VC145.CRT")
    candidates = sorted(path for path in tools.glob("*/*") if (path / crt_path).is_dir())
    if not candidates:
        raise FileNotFoundError(f"Supply the qualified Visual Studio {MSVC_VERSION} x64 CRT using --msvc-crt.")
    selected = candidates[0]
    notices = sorted((selected / "Licenses").glob("*/Redist.txt"))
    return selected / crt_path, notices[0] if notices else None


def _notice_for(crt: Path) -> Path | None:
    for parent in crt.parents:
        notices = sorted((parent / "Licenses").glob("*/Redist.txt"))
        if notices:
            return notices[0]
    return None


def _probe_core(staged: Path) -> None:
    # A child verifies the actual DLL with absolute paths and exits before the
    # stage is promoted, so Windows can release its loaded image handles.
    program = """
import ctypes
from pathlib import Path
import sys

base = Path(sys.argv[1]) / "bin"
crt = tuple(ctypes.CDLL(str(base / name), winmode=0x900) for name in sys.argv[4:])
core = ctypes.CDLL(str(base / "SoapySDR.dll"), winmode=0x900)
core.SoapySDR_getABIVersion.restype = ctypes.c_char_p
core.SoapySDR_getLibVersion.restype = ctypes.c_char_p
assert core.SoapySDR_getABIVersion().decode() == sys.argv[2]
assert core.SoapySDR_getLibVersion().decode() == sys.argv[3]
"""
    result = subprocess.run(
        [sys.executable, "-IB", "-c", program, str(staged), CORE_ABI, CORE_VERSION, *PINNED_CRT],
        capture_output=True, text=True, timeout=20,
    )
    if result.returncode != 0:
        raise RuntimeError(f"The staged Soapy core failed its ABI/version probe. {result.stderr.strip()}")


def stage(sdrbridge_root: Path, output: Path, msvc_crt: Path | None, msvc_notice: Path | None) -> None:
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12) or platform.machine().casefold() not in {"amd64", "x86_64"}:
        raise RuntimeError("Use 64-bit Windows Python 3.12 to stage the private runtime.")
    if msvc_crt is None:
        msvc_crt, default_notice = _default_msvc()
        msvc_notice = msvc_notice or default_notice
    else:
        msvc_notice = msvc_notice or _notice_for(msvc_crt)
    if msvc_notice is None:
        raise FileNotFoundError("Supply the Visual Studio redistributable notice with --msvc-notice.")

    dependencies = sdrbridge_root / "build-final/dependencies"
    source = dependencies / "soapy-runtime"
    output = output.absolute()
    if output.exists():
        raise FileExistsError(f"The stage path already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".soapy-", dir=output.parent) as temporary:
        staged = Path(temporary) / "runtime"
        files = {relative: _copy(source / relative, staged, relative, digest)
                 for relative, digest in PINNED_BINARIES.items()}
        files.update({
            f"bin/{name}": _copy(msvc_crt / name, staged, f"bin/{name}", digest)
            for name, digest in PINNED_CRT.items()
        })
        notices = {
            "licenses/SoapySDR-BSL-1.0.txt": dependencies / "src/SoapySDR/LICENSE_1_0.txt",
            "licenses/SoapySDRPlay3-MIT.txt": dependencies / "src/SoapySDRPlay3/LICENSE.txt",
            "licenses/Microsoft-Visual-CPP-Redist.txt": msvc_notice,
        }
        for relative, source_notice in notices.items():
            files[relative] = _copy(source_notice, staged, relative)
        manifest = {
            "version": 1,
            "architecture": "x64",
            "abi": CORE_ABI,
            "core_version": CORE_VERSION,
            "plugin_version": "0.5.2",
            "sdrplay_hardware_api": {"version": "3.15", "bundled": False, "url": "https://sdrplay.com/hardware-api/"},
            "visual_cpp_redistributable": MSVC_VERSION,
            "provenance": {
                "core": "PothosSDR VC16 x64 runtime used by SDRBridge. https://github.com/pothosware/PothosSDR",
                "headers": "https://github.com/pothosware/SoapySDR/tree/1cf5a539a21414ff509ff7d0eedfc5fa8edb90c6",
                "plugin": "https://github.com/pothosware/SoapySDRPlay3/tree/48bd8b41072534018de1d74deb3dea5874d9e0e0",
                "plugin_build": "SDRBridge packaging/build_soapy_runtime.ps1 with its SoapySDRPlay3-msvc.patch",
                "visual_cpp": "https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files",
            },
            "files": files,
        }
        (staged / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        _probe_core(staged)
        staged.rename(output)

    displayed_path = str(output).encode("ascii", errors="backslashreplace").decode("ascii")
    print(f"Private SoapySDR {CORE_VERSION}, ABI {CORE_ABI}. Stage: {displayed_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdrbridge-root", type=Path, required=True, help="SDRBridge checkout with the built runtime")
    parser.add_argument("--output", type=Path, required=True, help="New private Soapy runtime directory")
    parser.add_argument("--msvc-crt", type=Path, help="Qualified Visual Studio Redist x64 CRT directory")
    parser.add_argument("--msvc-notice", type=Path, help="Visual Studio Redist.txt used for the qualified CRT")
    args = parser.parse_args()
    try:
        stage(args.sdrbridge_root, args.output, args.msvc_crt, args.msvc_notice)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
