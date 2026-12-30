"""Subscription quota at a glance, read-only: per subscription its live level, usage, next reset and what the board
does with them (board/quota.py; GET /api/quota says the same).

    uv run python -I scripts/quota_report.py [DATA_FOLDER] [--settings board-settings.json] [--json]

DATA_FOLDER is the board's data folder (default: the BOARD_DATA of the environment, else ./data). Its board.db is opened
with mode=ro and COPIED into a temporary folder; the board modules are pointed at that copy and at the settings file,
which is only read. The live board is never opened for writing. A reading nobody took is shown as `unreported`; no number
is ever filled in.
"""
from __future__ import annotations

import argparse
from contextlib import closing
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
SUBSCRIPTIONS = ("antigravity", "claude", "codex", "pi")
UNREPORTED = "unreported"
COLUMNS = ("subscription", "level", "used", "next reset", "source", "hours", "burnSoon", "reserve")


def copy_db(src: pathlib.Path, dst: pathlib.Path) -> None:
    """A consistent copy of board.db (WAL included), read through a read-only connection."""
    db = src / "board.db"
    if not db.is_file():
        raise SystemExit(f"no board.db in {src}")
    dst.mkdir(parents=True)
    with closing(sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)) as live, closing(sqlite3.connect(dst / "board.db")) as copy:
        live.backup(copy)


def collect(data: pathlib.Path, settings_file: pathlib.Path | None) -> dict[str, Any]:
    """The report as plain data. Imports the board modules, so it runs once per process."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="quota-report-"))
    try:
        copy_db(data, tmp / "data")
        os.environ.update(BOARD_DATA=str(tmp / "data"), BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0", BOARD_CANARY="1")
        if settings_file is not None:
            os.environ["BOARD_SETTINGS"] = str(settings_file)
        sys.path.insert(0, str(HERE))
        from board import agents, continuity, quota, store
        from board.db import SqliteBoardStore
        saved = SqliteBoardStore(tmp / "data" / "board.db").read_state() or {}
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []}, **saved)
        now = time.time()
        view = quota.view()
        settings = continuity.settings()
        sup = quota.supervisor(settings)
        sup_account = continuity.account(sup) if sup else ""
        accounts = view["accounts"]
        rows = []
        names = list(SUBSCRIPTIONS) + sorted(a for a in accounts if a not in SUBSCRIPTIONS)
        for name in names:
            info = accounts.get(continuity.account(name) if name in agents.ENGINES else name)
            rows.append(row(name, info, now, quota.used_pct(name, now, settings) if info else None,
                            sup_account == continuity.account(name) if sup else False))
        return {"enforce": view["enforce"], "yellow": view["yellow"], "red": view["red"],
                "supervisor_reserve_pct": quota.reserve_pct(settings), "supervisor_engine": sup or None,
                "parkedWorkCount": view["parkedWorkCount"], "subscriptions": rows}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def row(name: str, info: dict[str, Any] | None, now: float, used: float | None, supervisor: bool) -> dict[str, Any]:
    """One subscription. `info` is its entry of quota.view()["accounts"] (None: the board knows nothing of it)."""
    if not info:
        return {"subscription": name, "level": UNREPORTED, "usedPct": UNREPORTED, "nextExpectedReset": UNREPORTED,
                "resetSource": UNREPORTED, "hoursToReset": UNREPORTED, "burnSoon": UNREPORTED, "supervisor": supervisor}
    windows = info.get("windows") or {}
    measured = any(isinstance(w.get("used"), (int, float)) for w in windows.values())
    level = info["level"]
    if level != "out" and not measured:
        level = UNREPORTED                # a level without a single number behind it is a default, not a reading
    stale = bool(windows) and all(w.get("stale") for w in windows.values())
    return {"subscription": name, "level": level,
            "usedPct": round(used, 1) if used is not None else UNREPORTED,
            "stale": stale, "nextExpectedReset": info.get("nextExpectedReset") or UNREPORTED,
            "resetSource": info.get("resetSource") or UNREPORTED,
            "hoursToReset": info["hoursToReset"] if info.get("hoursToReset") is not None else UNREPORTED,
            "burnSoon": bool(info.get("burnSoon")) if measured else UNREPORTED, "supervisor": supervisor}


def table(report: dict[str, Any]) -> str:
    reserve = report["supervisor_reserve_pct"]
    lines = [[*COLUMNS]]
    for r in report["subscriptions"]:
        used = r["usedPct"]
        used = f"{used:g}%" + (" (stale)" if r.get("stale") else "") if used != UNREPORTED else UNREPORTED
        hours = r["hoursToReset"]
        lines.append([r["subscription"], r["level"], used, str(r["nextExpectedReset"]), str(r["resetSource"]),
                      f"{hours:g}" if hours != UNREPORTED else UNREPORTED, str(r["burnSoon"]).lower() if r["burnSoon"] != UNREPORTED
                      else UNREPORTED, f"{reserve:g}%" if r["supervisor"] and reserve else "-"])
    widths = [max(len(line[i]) for line in lines) for i in range(len(COLUMNS))]
    out = ["  ".join(c.ljust(w) for c, w in zip(line, widths, strict=True)).rstrip() for line in lines]
    sup = f"{reserve:g}% on {report['supervisor_engine']}" if reserve else "off"
    yellow, red, parked = report["yellow"], report["red"], report["parkedWorkCount"]
    routing = "on" if report["enforce"] else "off"
    out.append(f"parked on quota-reset: {parked} | yellow {yellow:g}% red {red:g}% | supervisor reserve: {sup}"
               f" | routing {routing}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("data", nargs="?", default=os.environ.get("BOARD_DATA") or str(HERE / "data"))
    ap.add_argument("--settings", default=None, help="board-settings.json (default: BOARD_SETTINGS, else the board's own)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report = collect(pathlib.Path(args.data).resolve(), pathlib.Path(args.settings).resolve() if args.settings else None)
    print(json.dumps(report, indent=2) if args.json else table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
