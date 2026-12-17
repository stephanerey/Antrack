"""Development, bundled resources, and per-user runtime paths."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
import configparser
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import sys
import tempfile


_BUNDLED_DATA_FILES = (
    "ephemeris/de440s.bsp",
    "ephemeris/hip_main.dat",
    "tle/celestrak_active.tle",
    "tle/celestrak_amateur.tle",
    "tle/celestrak_stations.tle",
    "tle/celestrak_weather.tle",
    "radiosources/Calibrators.csv",
    "radiosources/Pulsars_atnf.csv",
    "spacecrafts/spacecrafts.txt",
    "stations.txt",
)
_LEGACY_DATA_DIRS = ("ephemeris", "tle", "radiosources", "spacecrafts")
_SETTINGS_SECTIONS = {"antenna", "antenna_connection", "axis_server", "axis_driver", "observer", "sdr"}


@dataclass(frozen=True)
class ProfileCopyResult:
    profile: Path
    copied: int
    preserved: int


@dataclass(frozen=True, slots=True)
class SettingsProfilePath:
    active: Path
    legacy: Path | None
    seed: Path | None
    default_profile: bool


def get_user_data_dir() -> Path:
    """Locate the installed application profile independently of the working directory."""
    override = os.getenv("ANTRACK_USER_DATA_DIR")
    if override:
        profile = Path(override).expanduser()
        if not profile.is_absolute():
            raise ValueError("ANTRACK_USER_DATA_DIR must be an absolute path.")
    else:
        local_app_data = os.getenv("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        if not base.is_absolute():
            raise ValueError("LOCALAPPDATA must be an absolute path.")
        profile = base / "Antrack"

    profile = profile.resolve()
    if getattr(sys, "frozen", False):
        install_dir = Path(sys.executable).resolve().parent
        if profile.is_relative_to(install_dir):
            raise ValueError("The Antrack profile must be outside its installation directory.")
    return profile


def get_repo_root() -> Path:
    """Return the repository root (dev mode only)."""
    return Path(__file__).resolve().parents[3]


def get_src_root() -> Path:
    """Return the repo-local src/ directory."""
    return get_repo_root() / "src"


def get_data_dir() -> Path:
    """Return the writable data directory for catalogs, kernels, and caches."""
    if getattr(sys, "frozen", False):
        return get_user_data_dir() / "data"
    return get_src_root() / "data"


def get_logs_dir() -> Path:
    """Return the log and session directory for the active runtime."""
    if getattr(sys, "frozen", False):
        return get_user_data_dir() / "logs"
    return get_src_root() / "logs"


def get_log_file() -> Path:
    """Return the canonical log file path (src/logs/antrack.log)."""
    return get_logs_dir() / "antrack.log"


def get_ephemeris_dir() -> Path:
    """Return the ephemeris directory (src/data/ephemeris)."""
    return get_data_dir() / "ephemeris"


def get_tle_dir() -> Path:
    """Return the TLE directory (src/data/tle)."""
    return get_data_dir() / "tle"


def get_radiosources_dir() -> Path:
    """Return the radio sources directory (src/data/radiosources)."""
    return get_data_dir() / "radiosources"


def get_spacecrafts_dir() -> Path:
    """Return the spacecrafts directory (src/data/spacecrafts)."""
    return get_data_dir() / "spacecrafts"


def _bundled_resources() -> Path:
    install_dir = Path(sys.executable).resolve().parent
    return Path(getattr(sys, "_MEIPASS", install_dir)) / "antrack_resources"


def _settings_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if getattr(sys, "frozen", False) and resolved.is_relative_to(Path(sys.executable).resolve().parent):
        raise ValueError("The active settings must be outside the Antrack installation directory.")
    return resolved


def get_settings_profile(explicit: str | Path | None = None) -> SettingsProfilePath:
    """Resolve the active JSON and its possible migration source without writing files."""
    if getattr(sys, "frozen", False):
        root = get_user_data_dir()
        historical = (root / "settings.txt",)
        bundle = _bundled_resources()
        seeds = (bundle / "config/settings.json", bundle / "settings.txt")
    else:
        root = get_repo_root()
        historical = (root / "settings.txt", get_src_root() / "antrack/settings.cfg")
        seeds = (root / "packaging/settings.default.json", root / "packaging/settings.default.txt")
    default = _settings_path(root / "config/settings.json")
    seed = next((path for path in seeds if path.is_file()), None)
    requested = explicit or os.getenv("ANTRACK_CONFIG_PATH")
    legacy = next((path.resolve() for path in historical if path.is_file()), None)
    if not requested:
        return SettingsProfilePath(default, legacy, seed, True)
    path = _settings_path(Path(requested))
    if path == default:
        return SettingsProfilePath(default, legacy, seed, True)
    if path.suffix.casefold() == ".json":
        return SettingsProfilePath(path, None, None, False)
    if path in (candidate.resolve() for candidate in historical):
        return SettingsProfilePath(default, path, seed, True)
    target = _settings_path(path.parent / "config" / f"{path.stem}.json")
    if target == default:
        target = _settings_path(path.parent / "config" / f"{path.name}.json")
    return SettingsProfilePath(target, path, None, False)


def get_config_path() -> Path:
    """Return the resolved active settings path."""
    return get_settings_profile().active


def _plain_path(root: Path, relative: Path) -> Path | None:
    candidate = root
    for part in relative.parts:
        candidate /= part
        if candidate.is_symlink() or candidate.is_junction():
            return None
    return candidate


def _copy_missing(source: Path, destination: Path) -> bool:
    if destination.exists():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".antrack-", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            with source.open("rb") as handle:
                shutil.copyfileobj(handle, temporary, length=1024 * 1024)
        source_stat = source.stat()
        os.utime(temporary_path, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
        try:
            if os.name == "nt":
                temporary_path.rename(destination)
            else:
                os.link(temporary_path, destination)
        except FileExistsError:
            return False
        return True
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _copy_profile_files(profile: Path, files: Iterable[tuple[Path, Path]]) -> ProfileCopyResult:
    copied = preserved = 0
    for source, relative in files:
        destination = _plain_path(profile, relative)
        if destination is None:
            raise ValueError(f"The Antrack profile path contains a symbolic link or junction: {relative}")
        if _copy_missing(source, destination):
            copied += 1
        else:
            preserved += 1
    return ProfileCopyResult(profile, copied, preserved)


def initialize_user_profile() -> ProfileCopyResult | None:
    """Seed missing resources in a frozen profile without replacing any user files."""
    if not getattr(sys, "frozen", False):
        return None
    bundle = _bundled_resources()
    seed_files = tuple(Path("data") / name for name in _BUNDLED_DATA_FILES)
    mandatory = {Path("data/ephemeris/de440s.bsp")}
    files = []
    for relative in seed_files:
        source = _plain_path(bundle, relative)
        if source is not None and source.is_file():
            files.append((source, relative))
        elif relative in mandatory:
            raise FileNotFoundError(f"Required Antrack installation resource is missing: {bundle / relative}")
    return _copy_profile_files(get_user_data_dir(), files)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _walk_legacy_files(source: Path) -> Iterator[Path]:
    for directory, directories, filenames in source.walk(on_error=_raise_walk_error):
        directories[:] = sorted(
            name for name in directories if _plain_path(directory, Path(name)) is not None
        )
        for name in sorted(filenames):
            path = _plain_path(directory, Path(name))
            if path is not None and path.is_file():
                yield path


def _legacy_files(root: Path, settings: Path) -> Iterator[tuple[Path, Path]]:
    yield settings, Path("settings.txt")
    for base in (Path("src/data"), Path("data")):
        for name in _LEGACY_DATA_DIRS:
            directory = _plain_path(root, base / name)
            if directory is not None and directory.is_dir():
                for path in _walk_legacy_files(directory):
                    yield path, Path("data") / name / path.relative_to(directory)
        stations = _plain_path(root, base / "stations.txt")
        if stations is not None and stations.is_file():
            yield stations, Path("data/stations.txt")
    for name in ("src/logs", "logs"):
        directory = _plain_path(root, Path(name))
        if directory is not None and directory.is_dir():
            for path in _walk_legacy_files(directory):
                yield path, Path("logs") / path.relative_to(directory)


def migrate_legacy_installation(source: Path) -> ProfileCopyResult:
    """Import from an explicitly selected 2.1.1 copy without altering it or existing user data."""
    root = source.expanduser().resolve(strict=True)
    profile = get_user_data_dir()
    if not root.is_dir() or root.is_relative_to(profile) or profile.is_relative_to(root):
        raise ValueError("Choose a legacy Antrack directory separate from the destination profile.")

    for relative in (Path("settings.txt"), Path("src/antrack/settings.cfg")):
        settings = _plain_path(root, relative)
        if settings is not None and settings.is_file():
            break
    else:
        raise ValueError("The selected legacy directory does not contain an Antrack settings file.")

    config = configparser.ConfigParser(interpolation=None)
    with settings.open(encoding="utf-8-sig") as handle:
        config.read_file(handle, source=str(settings))
    if not _SETTINGS_SECTIONS.intersection(section.casefold() for section in config.sections()):
        raise ValueError("The selected settings file does not contain Antrack settings sections.")
    return _copy_profile_files(profile, _legacy_files(root, settings))
