"""Locate complete Windows Codex installations without changing the user's PATH or settings."""
import os
import pathlib

WINDOWS_HELPERS = ("codex-windows-sandbox-setup.exe", "codex-command-runner.exe")
WINDOWS_MAX_PATH = 260


def resolve_executable(path: str) -> str:
    """Follow a standalone install's bin junction so Codex finds its own matching resources."""
    if not path:
        return ""
    try:
        exe = pathlib.Path(path).resolve(strict=True)
        return str(exe) if exe.is_file() else ""
    except (OSError, RuntimeError):
        return ""


def standalone_exe() -> str:
    """Find the Windows standalone install even when the board inherited an older PATH."""
    local = os.environ.get("LOCALAPPDATA")
    return resolve_executable(str(pathlib.Path(local) / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe")) if local else ""


def helpers_launchable(exe: str) -> bool:
    """Windows Codex must ship both helpers at paths shorter than MAX_PATH; Unix needs neither."""
    program = pathlib.Path(exe)
    if program.suffix.lower() != ".exe":
        return True
    roots = (program.parent, program.parent / "codex-resources", program.parent.parent / "codex-resources")
    try:
        for name in WINDOWS_HELPERS:
            helper = next((root / name for root in roots if (root / name).is_file()), None)
            if helper is None or len(str(helper)) >= WINDOWS_MAX_PATH:
                return False
    except OSError:
        return False
    return True
