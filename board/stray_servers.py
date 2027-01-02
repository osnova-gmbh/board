"""One startup snapshot, with opt-in cleanup of those exact Windows processes."""
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import PureWindowsPath
from typing import Any

from .core import config

_servers: dict[int, int] = {}
_action = threading.Lock()

# Only return command lines for possible servers, but check parentage against
# the whole snapshot. Use creation time to distinguish recycled process IDs.
_SCAN = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$all = Get-CimInstance Win32_Process -ErrorAction Stop
$rows = foreach ($p in $all) {
    $born = if ($p.CreationDate) { $p.CreationDate.ToFileTimeUtc() }
    if ($p.CommandLine -like '*server.py*' -and $p.CreationDate) {
        [pscustomobject]@{pid=$p.ProcessId; parent=$p.ParentProcessId; name=$p.Name;
            cmd=$p.CommandLine; born=$born}
    } else {
        [pscustomobject]@{pid=$p.ProcessId; born=$born}
    }
}
ConvertTo-Json -InputObject @($rows) -Compress
"""


def _powershell(script: str) -> str:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, encoding="utf-8-sig", check=True, timeout=20,
                          creationflags=config.NO_WINDOW).stdout


def _snapshot() -> list[dict[str, Any]]:
    return json.loads(_powershell(_SCAN))


def candidates(rows: list[dict[str, Any]]) -> dict[int, int]:
    starts = {row["pid"]: row.get("born") for row in rows}
    found = {}
    for row in rows:
        pid, parent, born = row["pid"], row.get("parent"), row.get("born")
        if not parent or pid == os.getpid() or not isinstance(born, int) or born <= 0:
            continue
        # Windows can recycle the launcher PID before the snapshot. Only an
        # older process (or one of unknown age) can still be the parent.
        parent_start = starts.get(parent)
        if parent in starts and (not parent_start or parent_start <= born):
            continue
        if not re.fullmatch(r"(?:pythonw?(?:3(?:\.\d+)?)?|node)\.exe", row["name"], re.I):
            continue
        # The script must be the entry point, never a later argument to
        # another program, -c, -m, --eval or an unrelated script.
        args = re.findall(r'"([^"]*)"|([^\s"]+)', row.get("cmd") or "")
        words = [a or b for a, b in args][1:]
        while words and words[0] in ("-I", "-u", "-B", "-E", "-s", "-O", "--"):
            words.pop(0)
        if not words:
            continue
        script = PureWindowsPath(words[0])
        if (script.is_absolute() and script.name.lower() == "server.py"
                and script.parent.name not in ("", "..") and script.parent.parent == PureWindowsPath(config.HERE) / ".worktrees"):
            found[pid] = born
    return found


def scan() -> None:
    global _servers
    if sys.platform == "win32":
        with _action:
            try:
                _servers = candidates(_snapshot())
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                print(f"Stray server scan unavailable ({type(exc).__name__})", flush=True)


def listed() -> list[int]:
    return sorted(_servers)


def _terminate(pid: int, born: int) -> None:
    # Pin a handle before checking identity. CIM timestamps have microsecond
    # precision, while .NET reports 100-nanosecond intervals.
    _powershell(f"""
    $ErrorActionPreference = 'Stop'
    $p = Get-Process -Id {int(pid)}
    $null = $p.Handle
    if ([Math]::Abs($p.StartTime.ToFileTimeUtc() - {int(born)}) -ge 10) {{ throw 'Process changed' }}
    $p.Kill()
    if (!$p.WaitForExit(3000)) {{ throw 'Still running' }}
    """)


def stop() -> list[int]:
    global _servers
    with _action:
        if _servers:
            current = candidates(_snapshot())
            remaining = {}
            for pid, born in _servers.items():
                if current.get(pid) == born:
                    try:
                        _terminate(pid, born)
                    except (OSError, subprocess.SubprocessError):
                        remaining[pid] = born
            _servers = remaining
        return listed()
