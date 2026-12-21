"""Print the codes (T123, ORCH) of threads with a live run, read from the board's SQLite store (BOARD_DATA/board.db).

Used by update-board.sh, update-board.ps1 and restart-when-idle.ps1. Read-only: opens the database with mode=ro.
A thread counts as running while its run is "running" and its agent pid (if recorded) is alive; a run waiting on a
permission card stands still until the user answers, so it does not count. Exit codes: 0 = printed (maybe none),
2 = no readable database (callers treat that as busy). Options: --data DIR, --json.
"""
import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pid(t: dict) -> int:
    try:
        return int(t.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _code(row_id: str, display_id, body: dict) -> str:
    """The code people see (T123, ORCH): display_id, else the body's own id, else the row id."""
    return str(display_id or body.get("id") or row_id)


def running_threads(db_path: Path) -> list[str]:
    """Display codes of threads with a live run. Rows are keyed by a UUID; cards name a thread by UUID (the
    permissions.thread_id column) or by code (the card body), so a card matches on either."""
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
    try:
        on_card = set()
        for thread_id, body in con.execute("SELECT thread_id, body_json FROM permissions WHERE state='waiting'"):
            on_card.add(str(thread_id or ""))
            on_card.add(str(json.loads(body).get("thread") or ""))
        on_card.discard("")
        ids = []
        for row_id, display_id, body_json in con.execute("SELECT id, display_id, body_json FROM threads"):
            t = json.loads(body_json)
            code = _code(row_id, display_id, t)
            if t.get("run") != "running" or {str(row_id), code} & on_card:
                continue
            pid = _pid(t)
            if not pid or pid_alive(pid):
                ids.append(code)
        return sorted(ids)
    finally:
        con.close()


def thread_states(db_path: Path, codes: list[str]) -> dict[str, str]:
    """code -> run state for the given thread codes (or row ids); a thread that is gone is left out."""
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
    try:
        out = {}
        for row_id, display_id, body_json in con.execute("SELECT id, display_id, body_json FROM threads"):
            t = json.loads(body_json)
            code = _code(row_id, display_id, t)
            if code in codes or str(row_id) in codes:
                run = str(t.get("run") or "")
                if run == "running" and _pid(t) and not pid_alive(_pid(t)):
                    run = "running-dead"      # says running, but its agent process is gone: not resumed
                out[code] = run
        return out
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.environ.get("BOARD_DATA") or str(Path(__file__).resolve().parents[1] / "data"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--states", help="comma-separated thread ids: print id=run for each instead")
    args = ap.parse_args()
    db = Path(args.data) / "board.db"
    if not db.is_file():
        print(f"no database at {db}", file=sys.stderr)
        return 2
    try:
        if args.states is not None:
            states = thread_states(db, [i for i in args.states.split(",") if i])
            print(json.dumps(states) if args.json else "\n".join(f"{k}={v}" for k, v in states.items()))
            return 0
        ids = running_threads(db)
    except (sqlite3.Error, ValueError) as exc:
        print(f"cannot read {db}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(ids) if args.json else "\n".join(ids))
    return 0


if __name__ == "__main__":
    sys.exit(main())
