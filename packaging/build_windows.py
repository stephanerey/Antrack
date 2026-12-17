"""Build the private Windows x64 Antrack payload and its Inno Setup installer."""

from __future__ import annotations

import argparse
import ctypes
from hashlib import file_digest, sha256
from importlib.metadata import distribution
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import tomllib


PACKAGING = Path(__file__).resolve().parent
ROOT = PACKAGING.parent
REQUIREMENTS = PACKAGING / "requirements-windows.txt"
CATALOGUE_REVISION = "c48cdfe5945b1b6c23e0b32ecee89f3fe93c19e5"
USER_MANUAL = "USER_MANUAL.md"
MANUAL_IMAGES = "manual_images"
APPLICATION_ICON = Path("assets/antrack.ico")
CATALOGUES = (
    "radiosources/Calibrators.csv", "radiosources/Pulsars_atnf.csv", "spacecrafts/spacecrafts.txt",
    "stations.txt", "tle/celestrak_active.tle", "tle/celestrak_amateur.tle",
    "tle/celestrak_stations.tle", "tle/celestrak_weather.tle",
)
EPHEMERIS_HASHES = {
    "ephemeris/de440s.bsp": "c1c7feeab882263fc493a9d5a5b2ddd71b54826cdf65d8d17a76126b260a49f2",
    "ephemeris/hip_main.dat": "58ceabb104d647160d9437ce6e513a02a036bb4ad9f8879a5a22fd52943616e0",
}
CRT_DLLS = ("MSVCP140.dll", "MSVCP140_1.dll", "VCRUNTIME140.dll", "VCRUNTIME140_1.dll")


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def git(*arguments: str) -> bytes:
    return subprocess.check_output(["git", *arguments], cwd=ROOT)


def build_environment(work: Path, epoch: int) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("PYTHONHOME", "PYTHONPATH", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "SOAPY_SDR_ROOT",
                "SOAPY_SDR_PLUGIN_PATH"):
        env.pop(key, None)
    system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
    if not system_root:
        buffer = ctypes.create_unicode_buffer(260)
        if not 0 < ctypes.windll.kernel32.GetWindowsDirectoryW(buffer, len(buffer)) < len(buffer):
            raise OSError("Could not locate the Windows system directory.")
        system_root = buffer.value
    windows = Path(system_root)
    env["SYSTEMROOT"] = system_root
    executable_dirs = [Path(sys.executable).parent, Path(sys.base_prefix), windows / "System32", windows]
    if git_exe := shutil.which("git.exe"):
        executable_dirs.append(Path(git_exe).parent)
    env["PATH"] = os.pathsep.join(map(str, executable_dirs))
    env.update(
        PYINSTALLER_CONFIG_DIR=str(work / "pyinstaller-cache"),
        PYTHONHASHSEED="0", PYTHONNOUSERSITE="1", SOURCE_DATE_EPOCH=str(epoch),
    )
    return env


def validate_tools() -> dict[str, str]:
    if sys.platform != "win32" or platform.machine().upper() != "AMD64" or sys.version_info[:3] != (3, 12, 10):
        raise ValueError("The frozen build requires CPython 3.12.10 on Windows x64.")
    pinned = dict(
        line.split("==", 1) for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )
    for name, expected in pinned.items():
        if distribution(name).version != expected:
            raise ValueError(f"Install {name}=={expected} from {REQUIREMENTS}.")
    return pinned


def stage_resources(destination: Path) -> None:
    destination.mkdir()
    config = destination / "config"
    config.mkdir()
    shutil.copyfile(PACKAGING / "settings.default.json", config / "settings.json")
    for name in CATALOGUES:
        path = destination / "data" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(git("cat-file", "blob", f"{CATALOGUE_REVISION}:src/data/{name}"))
    for name, expected in EPHEMERIS_HASHES.items():
        source = ROOT / "src" / "data" / name
        if not source.is_file() or digest(source) != expected:
            raise ValueError(f"Missing or different ephemeris input {source}. The build uses local approved assets.")
        target = destination / "data" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def snapshot_source(destination: Path) -> str:
    source = ROOT / "src" / "antrack"
    fingerprint = sha256()
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        is_manual_image = relative.parent == Path(MANUAL_IMAGES) and path.suffix == ".png"
        if not path.is_file():
            continue
        if not (path.suffix in {".py", ".ui"} or path.name == USER_MANUAL or is_manual_image or relative == APPLICATION_ICON):
            continue
        copied = destination / "antrack" / relative
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copied)
        fingerprint.update(f"{relative.as_posix()} {digest(copied)}\n".encode())
    return fingerprint.hexdigest()


def freeze(work: Path, source: Path, env: dict[str, str]) -> Path:
    ui_dir = source / "antrack" / "gui"
    icon_path = source / "antrack" / APPLICATION_ICON
    args = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--windowed", "--noupx",
        "--name", "Antrack", "--paths", str(source),
        "--workpath", str(work / "pyinstaller"), "--distpath", str(work / "payload"),
        "--specpath", str(work),
        "--icon", str(icon_path),
        "--collect-data", "skyfield", "--collect-data", "tzdata",
        "--collect-binaries", "spiceypy", "--exclude-module", "SoapySDR",
        "--add-data", f"{source / 'antrack' / USER_MANUAL};antrack",
        "--add-data", f"{icon_path};antrack/assets",
    ]
    manual_images = source / "antrack" / MANUAL_IMAGES
    if manual_images.is_dir():
        args.extend(("--add-data", f"{manual_images};antrack/{MANUAL_IMAGES}"))
    for ui_file in sorted(ui_dir.glob("*.ui")):
        args.extend(("--add-data", f"{ui_file};antrack/gui"))
    subprocess.run([*args, str(PACKAGING / "antrack_entry.py")], cwd=work, env=env, check=True)
    return work / "payload" / "Antrack"


def copy_notices(internal: Path, pinned: dict[str, str]) -> None:
    notices = internal / "licenses"
    notices.mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "LICENSE", notices / "Antrack-LICENSE.txt")
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", notices / "Python-LICENSE.txt")
    shutil.copyfile(PACKAGING / "THIRD_PARTY_NOTICES.md", notices / "THIRD_PARTY_NOTICES.md")
    for name in pinned:
        wheel = distribution(name)
        for member in wheel.files or ():
            if member.is_absolute() or ".." in member.parts:
                continue
            if not any(
                part.lower().startswith(("license", "copying", "copyright", "notice")) for part in member.parts
            ):
                continue
            source = Path(wheel.locate_file(member))
            if source.is_file():
                target = notices / name / member
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)


def prepare_private_soapy(work: Path, bridge_root: Path, env: dict[str, str]) -> Path:
    destination = work / "soapy_runtime"
    subprocess.run([
        sys.executable, str(PACKAGING / "stage_soapy.py"), "--sdrbridge-root", str(bridge_root),
        "--output", str(destination),
    ], cwd=work, env=env, check=True)
    return destination


def attach_private_soapy(internal: Path, runtime: Path) -> None:
    runtime_dir = internal / "soapy_runtime"
    shutil.copytree(runtime, runtime_dir)
    for name in CRT_DLLS:
        source = runtime_dir / "bin" / name
        shutil.copyfile(source, internal / name)
        qt_bin = internal / "PyQt5" / "Qt5" / "bin"
        shutil.copyfile(source, qt_bin / name)
    if not (runtime_dir / "manifest.json").is_file():
        raise ValueError("The staged Soapy runtime must supply a manifest.")


def payload_manifest(payload: Path, pinned: dict, version: str, fingerprint: str,
                     commit: str, epoch: int, with_soapy: bool) -> dict:
    internal = payload / "_internal"
    private_api = [path for path in internal.rglob("*") if path.name.lower() == "sdrplay_api.dll"]
    if private_api:
        raise ValueError("The payload unexpectedly contains the proprietary SDRplay API.")
    return {
        "version": version,
        "architecture": "windows-x64",
        "python": platform.python_version(),
        "packages": pinned,
        "base_commit": commit,
        "source_fingerprint_sha256": fingerprint,
        "source_date_epoch": epoch,
        "seed_catalogue_revision": CATALOGUE_REVISION,
        "private_soapy": with_soapy,
        "packaging_inputs_sha256": {
            path.name: digest(path) for path in sorted(PACKAGING.iterdir()) if path.is_file()
        },
        "files": {
            path.relative_to(payload).as_posix(): {"sha256": digest(path), "bytes": path.stat().st_size}
            for path in sorted(payload.rglob("*")) if path.is_file()
        },
    }


def compile_installer(payload: Path, output: Path, version: str, *, iscc: Path | None, validation: bool,
                      env: dict[str, str]) -> None:
    shell = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
    if not shell:
        raise ValueError("PowerShell is needed to invoke the Inno Setup build.")
    args = [shell, "-NoProfile", "-File", str(PACKAGING / "build_installer.ps1"),
            "-PayloadDir", str(payload), "-OutputDir", str(output), "-Version", version]
    if iscc is not None:
        args.extend(("-Iscc", str(iscc)))
    if validation:
        args.append("-Validation")
    subprocess.run(args, cwd=ROOT, env=env, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New output directory")
    runtime = parser.add_mutually_exclusive_group(required=True)
    runtime.add_argument("--sdrbridge-root", type=Path, help="SDRBridge checkout with the validated private Soapy build")
    runtime.add_argument("--without-soapy", action="store_true", help="Build simulation and UDP support only")
    parser.add_argument("--portable-only", action="store_true", help="Keep the onedir payload without compiling Setup.exe")
    parser.add_argument("--validation", action="store_true", help="Build a validation installer with an isolated AppId")
    parser.add_argument("--iscc", type=Path, help="Override the Inno Setup compiler path")
    args = parser.parse_args()

    pinned = validate_tools()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    commit = git("rev-parse", "HEAD").decode().strip()
    epoch = int(git("show", "-s", "--format=%ct", "HEAD"))
    output = args.output.resolve()
    output.mkdir(parents=True)
    work_root = ROOT / "build" / "windows-x64"
    work_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="freeze-", dir=work_root) as temporary:
        work = Path(temporary)
        env = build_environment(work, epoch)
        source = work / "src"
        fingerprint = snapshot_source(source)
        resources = work / "antrack_resources"
        stage_resources(resources)
        private_soapy = prepare_private_soapy(work, args.sdrbridge_root.resolve(), env) if args.sdrbridge_root else None
        payload = freeze(work, source, env)
        internal = payload / "_internal"
        shutil.move(resources, internal / "antrack_resources")
        if private_soapy is not None:
            attach_private_soapy(internal, private_soapy)
        copy_notices(internal, pinned)
        manifest = payload_manifest(payload, pinned, version, fingerprint, commit, epoch, private_soapy is not None)
        manifest_path = internal / "build-manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        shutil.copyfile(manifest_path, output / manifest_path.name)
        for item in payload.rglob("*"):
            os.utime(item, (epoch, epoch))
        if args.portable_only:
            shutil.move(payload, output / payload.name)
        else:
            compile_installer(payload, output, version, iscc=args.iscc, validation=args.validation, env=env)
            installer = next(output.glob("*.exe"))
            (output / f"{installer.name}.sha256").write_text(f"{digest(installer)}  {installer.name}\n", encoding="ascii")
    print(f"Windows build complete in {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
