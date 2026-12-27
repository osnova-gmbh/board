"""Windows launcher and updater checks on isolated projects."""
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


@unittest.skipUnless(POWERSHELL, "requires PowerShell")
def test_updater_parses_in_powershell():
    code = (
        "$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile("
        "(Resolve-Path update-board.ps1),[ref]$null,[ref]$e); "
        "$e | ForEach-Object { $_.Message }; exit $e.Count"
    )
    subprocess.run([POWERSHELL, "-NoProfile", "-Command", code], cwd=ROOT, timeout=30, check=True)


@unittest.skipUnless(sys.platform == "win32" and shutil.which("uv"), "requires Windows and uv")
def test_existing_environment_does_not_bypass_locked_sync(tmp_path):
    project = tmp_path / "test checkout"
    project.mkdir()
    shutil.copy2(ROOT / "start-board.cmd", project)
    manifest = project / "pyproject.toml"
    manifest.write_text('[project]\nname = "example"\nversion = "1.0"\nrequires-python = ">=3.11"\n', encoding="utf-8")
    (project / "server.py").write_text(
        "from pathlib import Path\nimport sys\nPath('launch').write_text(sys.executable, encoding='utf-8')\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BOARD_", "UV_", "VIRTUAL_ENV"))}
    # The test runner can be a uv overlay. Build the new environment from the underlying interpreter.
    env.update(UV_OFFLINE="1", UV_PYTHON=sys._base_executable)
    subprocess.run(["uv", "lock"], cwd=project, env=env, check=True, timeout=60)
    start = [os.environ["COMSPEC"], "/d", "/c", "start-board.cmd"]
    subprocess.run(start, cwd=project, env=env, check=True, timeout=60)
    marker = project / "launch"
    assert Path(marker.read_text(encoding="utf-8")).samefile(project / ".venv" / "Scripts" / "python.exe")
    marker.unlink()
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("1.0", "2.0"), encoding="utf-8")
    lock = (project / "uv.lock").read_bytes()
    stale = subprocess.run(start, cwd=project, env=env, capture_output=True, text=True, timeout=60)
    assert stale.returncode != 0
    assert "lockfile" in stale.stderr and "--locked" in stale.stderr, stale.stderr
    assert not marker.exists()
    assert (project / "uv.lock").read_bytes() == lock
