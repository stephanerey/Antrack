"""Register Antrack for the current user's interactive Windows sign-in."""

from pathlib import Path
from subprocess import list2cmdline
import sys

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_VALUE_NAME = "Antrack.TimeSync"
_MAX_COMMAND_LENGTH = 260


class WindowsStartupError(ValueError):
    """The current user's startup registration could not be saved."""


def _registry():
    import winreg

    return winreg


def _startup_command(config_path: Path | None) -> str:
    executable = Path(sys.executable).absolute()
    if not executable.is_file():
        raise WindowsStartupError("Antrack's launch executable could not be found.")

    if getattr(sys, "frozen", False):
        arguments = [str(executable)]
    else:
        pythonw = executable.with_name("pythonw.exe")
        arguments = [str(pythonw if pythonw.is_file() else executable), "-m", "antrack.main"]
    if config_path is not None:
        arguments.extend(("--settings", str(config_path.expanduser().resolve())))

    command = list2cmdline(arguments)
    if len(command.encode("utf-16-le")) // 2 > _MAX_COMMAND_LENGTH:
        raise WindowsStartupError("The launch command is too long for Windows sign-in registration.")
    return command


def configure_startup(enabled: bool, *, config_path: Path | None = None) -> None:
    """Apply an explicit start-at-sign-in preference to Antrack's HKCU value."""
    if sys.platform != "win32":
        raise WindowsStartupError("Start at sign-in requires Windows.")

    registry = _registry()
    try:
        if enabled:
            command = _startup_command(config_path)
            with registry.CreateKeyEx(registry.HKEY_CURRENT_USER, _RUN_KEY, 0, registry.KEY_SET_VALUE) as key:
                registry.SetValueEx(key, _VALUE_NAME, 0, registry.REG_SZ, command)
        else:
            try:
                with registry.OpenKey(registry.HKEY_CURRENT_USER, _RUN_KEY, 0, registry.KEY_SET_VALUE) as key:
                    registry.DeleteValue(key, _VALUE_NAME)
            except FileNotFoundError:
                return
    except OSError as exc:
        raise WindowsStartupError(f"Unable to update Antrack's Windows sign-in registration: {exc}") from exc
