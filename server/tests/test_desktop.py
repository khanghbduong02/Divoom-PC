"""Start-with-Windows registry handling, with a fake winreg module."""

from __future__ import annotations

import sys

from gate_studio import desktop


class _FakeKey:
    def __init__(self, values: dict[str, object]) -> None:
        self.values = values

    def __enter__(self) -> "_FakeKey":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


class _FakeRegistry:
    HKEY_CURRENT_USER = 0
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1
    REG_BINARY = 3

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, object]] = {}

    def OpenKey(
        self, _root: int, path: str, _reserved: int = 0, _access: int = 0
    ) -> _FakeKey:
        if path not in self.keys:
            raise FileNotFoundError(path)
        return _FakeKey(self.keys[path])

    def CreateKeyEx(
        self, _root: int, path: str, _reserved: int = 0, _access: int = 0
    ) -> _FakeKey:
        return _FakeKey(self.keys.setdefault(path, {}))

    def QueryValueEx(self, key: _FakeKey, name: str) -> tuple[object, int]:
        if name not in key.values:
            raise FileNotFoundError(name)
        return key.values[name], 1

    def SetValueEx(
        self,
        key: _FakeKey,
        name: str,
        _reserved: int,
        _kind: int,
        value: object,
    ) -> None:
        key.values[name] = value

    def DeleteValue(self, key: _FakeKey, name: str) -> None:
        if name not in key.values:
            raise FileNotFoundError(name)
        del key.values[name]


def test_autostart_creates_a_missing_run_key(monkeypatch) -> None:
    """A fresh Windows profile has no Run key; enabling must create it."""
    fake = _FakeRegistry()
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(desktop, "autostart_supported", lambda: True)

    assert desktop.set_autostart(True) is True
    assert desktop.APP_NAME in fake.keys[desktop.RUN_KEY]
    assert desktop.autostart_enabled() is True

    assert desktop.set_autostart(False) is False
    assert desktop.APP_NAME not in fake.keys[desktop.RUN_KEY]


def test_autostart_tracks_windows_startup_approval(monkeypatch) -> None:
    """A Task Manager-disabled entry must read as off, and turning it on in the
    app must re-enable it instead of leaving a checked box that never starts."""
    fake = _FakeRegistry()
    fake.keys[desktop.RUN_KEY] = {
        desktop.APP_NAME: '"C:\\Apps\\GateThemeStudio.exe" --silent'
    }
    fake.keys[desktop.APPROVAL_KEY] = {
        desktop.APP_NAME: b"\x03" + b"\x00" * 11
    }
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(desktop, "autostart_supported", lambda: True)

    assert desktop.autostart_enabled() is False

    assert desktop.set_autostart(True) is True
    assert fake.keys[desktop.APPROVAL_KEY][desktop.APP_NAME][0] == 2
    assert desktop.autostart_enabled() is True

    assert desktop.set_autostart(False) is False
    assert desktop.APP_NAME not in fake.keys[desktop.RUN_KEY]
