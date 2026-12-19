"""Print the ids of threads with a live run, read from the board's SQLite store (BOARD_DATA/board.db).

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


def running_threads(db_path: Path) -> list[str]:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
    try:
        on_card = set()
        for (body,) in con.execute("SELECT body_json FROM permissions WHERE state='waiting'"):
            on_card.add(str(json.loads(body).get("thread") or ""))
        ids = []
        for tid, body in con.execute("SELECT id, body_json FROM threads"):
            t = json.loads(body)
            if t.get("run") != "running" or tid in on_card:
                continue
            pid = t.get("pid")
            try:
                pid = int(pid) if pid else 0
            except (TypeError, ValueError):
                pid = 0
            if not pid or pid_alive(pid):
                ids.append(tid)
        return sorted(ids)
    finally:
        con.close()


def thread_states(db_path: Path, ids: list[str]) -> dict[str, str]:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
    try:
        return {tid: str(json.loads(body).get("run") or "") for tid, body in
                con.execute("SELECT id, body_json FROM threads") if tid in ids}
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
