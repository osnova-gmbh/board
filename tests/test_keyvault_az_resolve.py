"""KeyVaultSource resolves the bare `az` on Windows (az.cmd first); runs on every platform."""
import pathlib
import shutil
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from board import fleet_secrets as fs


def _which(found):
    return lambda name: found.get(name)


def test_windows_prefers_az_cmd_over_extensionless(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    found = {"az.cmd": r"C:\cli\wbin\az.cmd", "az": r"C:\cli\wbin\az"}
    monkeypatch.setattr(shutil, "which", _which(found))
    assert fs.KeyVaultSource("kv-board-staging").az == [r"C:\cli\wbin\az.cmd"]


@pytest.mark.parametrize("found,want", [
    ({"az.bat": "b", "az.exe": "e", "az": "x"}, "b"),
    ({"az.exe": "e", "az": "x"}, "e"),
    ({"az": "x"}, "x"),
    ({}, "az"),
])
def test_windows_falls_back(monkeypatch, found, want):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", _which(found))
    assert fs.KeyVaultSource("kv-test").az == [want]


@pytest.mark.parametrize("az", [
    ["/custom/az"], [sys.executable, "-I", "fake_az.py"], ["az", "--debug"], ["az.cmd"], [],
])
def test_custom_az_never_rewritten(monkeypatch, az):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", _which({"az.cmd": "SHOULD-NOT-USE"}))
    assert fs.KeyVaultSource("kv-test", az=az).az == az


def test_linux_default_stays_bare_az(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", _which({"az.cmd": "SHOULD-NOT-USE"}))
    assert fs.KeyVaultSource("kv-test").az == ["az"]
