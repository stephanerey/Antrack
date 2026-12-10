from contextlib import nullcontext
from subprocess import list2cmdline

import pytest

from antrack.core import windows_startup


class StartupRegistry:
    HKEY_CURRENT_USER = 0
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.values = {"Other app": "existing command"}

    def CreateKeyEx(self, hive, path, reserved, rights):
        assert (hive, path, reserved, rights) == (self.HKEY_CURRENT_USER, windows_startup._RUN_KEY, 0, self.KEY_SET_VALUE)
        return nullcontext(self.values)

    OpenKey = CreateKeyEx

    def SetValueEx(self, key, name, reserved, value_type, command):
        assert (reserved, value_type) == (0, self.REG_SZ)
        key[name] = command

    def DeleteValue(self, key, name):
        if name not in key:
            raise FileNotFoundError(name)
        del key[name]


@pytest.fixture
def registry(monkeypatch):
    database = StartupRegistry()
    monkeypatch.setattr(windows_startup, "_registry", lambda: database)
    monkeypatch.setattr(windows_startup.sys, "platform", "win32")
    return database


def test_dev_startup_quotes_pythonw_and_preserves_settings_path(registry, monkeypatch, tmp_path):
    environment = tmp_path / "Antenna venv"
    environment.mkdir()
    python = environment / "python.exe"
    pythonw = environment / "pythonw.exe"
    python.touch()
    pythonw.touch()
    config = tmp_path / "My Antrack settings.txt"
    monkeypatch.setattr(windows_startup.sys, "executable", str(python))
    monkeypatch.setattr(windows_startup.sys, "frozen", False, raising=False)

    windows_startup.configure_startup(True, config_path=config)
    assert registry.values[windows_startup._VALUE_NAME] == list2cmdline(
        [str(pythonw), "-m", "antrack.main", "--settings", str(config.resolve())]
    )
    windows_startup.configure_startup(False)
    windows_startup.configure_startup(False)
    assert registry.values == {"Other app": "existing command"}


def test_frozen_startup_uses_current_application_executable(registry, monkeypatch, tmp_path):
    app = tmp_path / "Antrack Desktop.exe"
    app.touch()
    monkeypatch.setattr(windows_startup.sys, "executable", str(app))
    monkeypatch.setattr(windows_startup.sys, "frozen", True, raising=False)

    windows_startup.configure_startup(True)
    assert registry.values[windows_startup._VALUE_NAME] == f'"{app}"'


def test_startup_preserves_existing_values_on_permission_error(registry, monkeypatch, tmp_path):
    app = tmp_path / "antrack.exe"
    app.touch()
    monkeypatch.setattr(windows_startup.sys, "executable", str(app))

    def deny(*_args):
        raise PermissionError("Access denied")

    monkeypatch.setattr(registry, "CreateKeyEx", deny)
    with pytest.raises(windows_startup.WindowsStartupError, match="Access denied"):
        windows_startup.configure_startup(True)
    assert registry.values == {"Other app": "existing command"}
