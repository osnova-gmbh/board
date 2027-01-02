"""Why threads reach "needs you", read-only: counts per class now and in the last N days, and the projected count once
board/plugins/core/orchestration/resolution.py settles the routine classes.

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
        from board import status, store
        from board.plugins.core.orchestration import resolution
        from board.db import SqliteBoardStore
        state = SqliteBoardStore(data / "board.db").read_state() or {}
        threads = state.get("threads") or {}
        msgs, perms = state.get("messages") or [], state.get("permissions") or []
        now = time.time()
        with store.lock:
            current = {tid: resolution.classify(tid, t, msgs, perms, now) for tid, t in threads.items()}
            need_tab = {tid for tid, t in threads.items() if isinstance(t, dict) and tid != "ORCH"
                        and t.get("kind") not in ("review", "probe") and status.board_tab(t, msgs, perms, now) == "need"}
        current = {tid: c for tid, c in current.items() if c}
        before = collections.Counter(current.values())
        after = collections.Counter({c: n for c, n in before.items() if c not in resolution.ROUTINE})
        since = now - args.days * 86400
        rows: list[dict[str, Any]] = []
        for f in sorted(data.glob("decisions*.jsonl")):
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
        moved = resolution.transitions(rows, since)
        moved_after = resolution.projected(moved)
        moves = collections.Counter(c for _, c, _ in moved)
        moves_after = collections.Counter(c for _, c, _ in moved_after)
        in_window = [r for r in rows if store.ts(r.get("at")) >= since]
        excluded = collections.Counter(str(r.get("decision") or "?") for r in in_window if not resolution.transition_class(r))
        classified = {tid for tid, c in current.items() if c}
        reconcile = {
            "needs_you_threads_in_snapshot": len(need_tab),
            "classified_threads": len(classified),
            "class_totals_sum": sum(before.values()),
            "reconciles": need_tab == classified and sum(before.values()) == len(need_tab),
            "unclassified": sorted(need_tab - classified),            # on the page's need tab, but no class
            "classified_off_tab": sorted(classified - need_tab),
            "decision_rows_in_window": len(in_window),
            "transition_rows": sum(1 for r in in_window if resolution.transition_class(r)),
            "transitions_after_dedupe": len(moved),
            "rows_not_transitions_by_decision": dict(excluded.most_common()),
        }
        key = f"transitions_last_{args.days:g}_days"
        report: dict[str, Any] = {
            "needs_you_now": {"total": sum(before.values()), "by_class": dict(before.most_common()),
                              "projected_after": sum(after.values()), "projected_by_class": dict(after.most_common())},
            key: {"total": len(moved), "by_class": dict(moves.most_common()),
                  "projected_after": len(moved_after), "projected_by_class": dict(moves_after.most_common()),
                  "threads": len({tid for tid, _, _ in moved})},
            "reconcile": reconcile,
            "paths": {c: {"decider": who, "path": path} for c, (who, path) in resolution.PATHS.items()},
            "threads": {tid: {"class": c, "decider": resolution.PATHS[c][0], "path": resolution.PATHS[c][1],
                              "needs": str((threads.get(tid) or {}).get("needs") or "")[:160]}
                        for tid, c in sorted(current.items())},
        }
        if args.json:
            print(json.dumps(report, indent=1))
            return 0
        print(f"needs you now: {report['needs_you_now']['total']} -> projected {report['needs_you_now']['projected_after']}")
        for c, n in before.most_common():
            who, path = resolution.PATHS[c]
            print(f"  {n:4d} -> {after.get(c, 0):4d}  {c:22s} "
                  f"{'settled by ' + who if who != resolution.USER else 'stays with the owner':32s} {path}")
        t = report[key]
        print(f"transitions into needs you, last {args.days:g} days: {t['total']} ({t['threads']} threads) -> "
              f"projected {t['projected_after']}")
        for c in sorted(set(moves) | set(moves_after), key=lambda c: -moves.get(c, 0)):
            print(f"  {moves.get(c, 0):4d} -> {moves_after.get(c, 0):4d}  {c:22s} {resolution.PATHS[c][1]}")
        r = reconcile
        print(f"reconcile: {r['needs_you_threads_in_snapshot']} needs-you threads in the snapshot, "
              f"{r['classified_threads']} classified, class totals {r['class_totals_sum']}: "
              f"{'OK' if r['reconciles'] else 'MISMATCH'}; unclassified {r['unclassified'] or 'none'}")
        print(f"  decision rows in the window {r['decision_rows_in_window']}, transitions {r['transition_rows']}, "
              f"after the 10-minute dedupe {r['transitions_after_dedupe']}; other rows by decision: "
              f"{r['rows_not_transitions_by_decision']}")
        print("every current needs-you thread:")
        for tid, row in report["threads"].items():
            print(f"  {tid:12s} {row['class']:22s} {row['decider']:16s} {row['needs']}")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
