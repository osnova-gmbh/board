"""Why threads reach "needs you", read-only: counts per class now and in the last N days, and the projected count once
board/settle.py settles the routine classes.

    uv run python -I scripts/needs_you_report.py [DATA_FOLDER] [--days 7] [--json]

DATA_FOLDER is the board's data folder (default: the BOARD_DATA of the environment, else ./data). Its board.db and
decisions*.jsonl are COPIED into a temporary folder first, and the board modules are pointed at that copy: the live
board is never opened for writing.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import time
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent.parent


def copy_data(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.mkdir(parents=True)
    db = src / "board.db"
    if not db.is_file():
        raise SystemExit(f"no board.db in {src}")
    with sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True) as live, sqlite3.connect(dst / "board.db") as copy:
        live.backup(copy)                      # a consistent copy even while the board writes (WAL included)
    for f in src.glob("decisions*.jsonl"):
        shutil.copy2(f, dst / f.name)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("data", nargs="?", default=os.environ.get("BOARD_DATA") or str(HERE / "data"))
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="needs-you-report-"))
    try:
        data = tmp / "data"
        copy_data(pathlib.Path(args.data).resolve(), data)
        os.environ["BOARD_DATA"] = str(data)
        os.environ["BOARD_SELF_UPDATE"] = "0"
        os.environ["BOARD_CLEANUP"] = "0"
        sys.path.insert(0, str(HERE))
        from board import settle, store
        from board.db import SqliteBoardStore
        state = SqliteBoardStore(data / "board.db").read_state() or {}
        threads = state.get("threads") or {}
        msgs, perms = state.get("messages") or [], state.get("permissions") or []
        now = time.time()
        with store.lock:
            current = {tid: settle.classify(tid, t, msgs, perms, now) for tid, t in threads.items()}
        current = {tid: c for tid, c in current.items() if c}
        before = collections.Counter(current.values())
        after = collections.Counter({c: n for c, n in before.items() if c not in settle.ROUTINE})
        since = now - args.days * 86400
        moves: collections.Counter[str] = collections.Counter()
        for f in sorted(data.glob("decisions*.jsonl")):
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and store.ts(row.get("at")) >= since:
                    c = settle.transition_class(row)
                    if c:
                        moves[c] += 1
        moves_after = collections.Counter({c: n for c, n in moves.items() if c not in settle.ROUTINE})
        report: dict[str, Any] = {
            "needs_you_now": {"total": sum(before.values()), "by_class": dict(before.most_common()),
                              "projected_after": sum(after.values()), "projected_by_class": dict(after.most_common())},
            f"transitions_last_{args.days:g}_days": {"total": sum(moves.values()), "by_class": dict(moves.most_common()),
                                                     "projected_after": sum(moves_after.values())},
            "paths": {c: {"decider": who, "path": path} for c, (who, path) in settle.PATHS.items()},
            "threads": current,
        }
        if args.json:
            print(json.dumps(report, indent=1))
            return 0
        print(f"needs you now: {report['needs_you_now']['total']} -> projected {report['needs_you_now']['projected_after']}")
        for c, n in before.most_common():
            who, path = settle.PATHS[c]
            print(f"  {n:4d}  {c:22s} {'settled by ' + who if who != settle.USER else 'stays with the owner':32s} {path}")
        t = report[f"transitions_last_{args.days:g}_days"]
        print(f"transitions into needs you, last {args.days:g} days: {t['total']} -> projected {t['projected_after']}")
        for c, n in moves.most_common():
            print(f"  {n:4d}  {c}")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
