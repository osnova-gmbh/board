"""CI check: a test run leaves no board-* folder in the temp folder and no board (server.py) process running.

    python scripts/check_test_leftovers.py snapshot FILE    before the tests: what is there already
    python scripts/check_test_leftovers.py check FILE       after them: anything new fails (exit 1)

Standalone (stdlib only, imports nothing of the board's)."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile


def folders() -> list[str]:
    root = pathlib.Path(tempfile.gettempdir())
    return sorted(p.name for p in root.glob("board-*"))


def boards() -> list[str]:
    """pid: command line of every process running a server.py, this one left out."""
    out: dict[int, str] = {}
    if sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process -Filter \"CommandLine like '%server.py%'\" | "
              "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True)
        rows = json.loads(r.stdout) if (r.stdout or "").strip() else []
        for row in rows if isinstance(rows, list) else [rows]:
            out[int(row["ProcessId"])] = str(row.get("CommandLine") or "")
    else:
        r = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True)
        for line in r.stdout.splitlines():
            pid, _, args = line.strip().partition(" ")
            if pid.isdigit():
                out[int(pid)] = args
    me = os.getpid()
    return sorted(f"{pid}: {c}" for pid, c in out.items()
                  if pid != me and "server.py" in c and "check_test_leftovers" not in c and "powershell" not in c.lower())


def main() -> int:
    what, file = sys.argv[1], pathlib.Path(sys.argv[2])
    now = {"folders": folders(), "boards": boards()}
    if what == "snapshot":
        file.write_text(json.dumps(now), encoding="utf-8")
        print(f"before the tests: {len(now['folders'])} board-* folder(s), {len(now['boards'])} board process(es)")
        return 0
    before = json.loads(file.read_text(encoding="utf-8"))
    pid = lambda s: s.split(":", 1)[0]
    new_f = [f for f in now["folders"] if f not in before["folders"]]
    new_b = [b for b in now["boards"] if pid(b) not in {pid(x) for x in before["boards"]}]
    for f in new_f:
        print(f"left behind in {tempfile.gettempdir()}: {f}")
    for b in new_b:
        print(f"left running: {b}")
    if new_f or new_b:
        print(f"the test run left {len(new_f)} board-* folder(s) and {len(new_b)} board process(es) behind")
        return 1
    print("the test run left nothing behind")
    return 0


if __name__ == "__main__":
    sys.exit(main())
