"""Print the same cycle and burn-rate report as GET /api/stats/cycle-times.

Pass a snapshot directory containing board.db, usage.jsonl and decisions.jsonl
(including rotated decision logs, when available). Optional inputs from the same
directory: runs/<thread>-<run>/run.json fills a launch's requested tier when its
usage row has none, and quality.jsonl feeds --reconcile. No inputs are modified:
board.db is read from a private temporary copy made with SQLite's backup API (WAL included, never torn),
so a read-only snapshot works and no SQLite side files appear beside it. Take the
snapshot with SQLite's backup command rather than copying a database in use.

--by-engine regroups the same evidence by engine x service tier x complexity: per
cell the thread end-to-end median and p90, tokens, active minutes, pooled tokens per
minute and minutes per 1M tokens, plus per-run median and p90. A cell or engine with
no launches reads "not measured"; one with launches but no usable tokens or end time
reads "unreported". It is printed as a table, or as JSON with --json (JSON is also the
default for the plain report). Every engine figure is checked against the unsplit
report; a mismatch is printed to stderr and exits with status 3. Bad input exits 2.
"""

import argparse
import contextlib
import json
import math
import os
import sqlite3
import sys
import tempfile
from pathlib import Path


EXIT_RECONCILE = 3
_ENGINE_STATS = ("tokensPerMinute", "minutesPerMillionTokens")


def _status(starts: float, measured: float) -> str:
    return "not measured" if not starts else "measured" if measured else "unreported"


def _cell(group: dict) -> dict:
    """One engine x tier x complexity cell from a report group filtered to that engine."""
    burn, end = group["burn"], group["stages"].get("endToEnd", {})
    runs = {name: {k: burn[name].get(k) for k in ("n", "unreported", "median", "p90")} for name in _ENGINE_STATS}
    return {
        "serviceTier": group["serviceTier"], "complexity": group["complexity"], "kind": group["kind"],
        "reopened": group["reopened"], "threads": group["threads"], "episodes": group["episodes"],
        "endToEndMinutes": {"n": end.get("n", 0), "unreported": end.get("unreported", group["episodes"]),
                            "median": end.get("median"), "p90": end.get("p90"),
                            "status": "measured" if end.get("n") else "not measured" if not group["episodes"] else "unreported"},
        "starts": burn["starts"], "measuredRuns": burn["measuredRuns"], "tokens": burn["tokens"],
        "activeMinutes": burn["activeMinutes"], "exclusions": burn["exclusions"],
        "pooledTokensPerMinute": burn["pooledTokensPerMinute"],
        "pooledMinutesPerMillionTokens": burn["pooledMinutesPerMillionTokens"],
        "perRun": runs, "status": _status(burn["starts"], burn["measuredRuns"]),
    }


def by_engine(measurements, engine_names: tuple[str, ...], folder: Path, query: dict, database: Path) -> dict:
    """Engine x tier x complexity table. Every cell is the engine-filtered report of measurements.cycle_times."""
    whole = measurements.cycle_times(folder, query, database=database)
    wanted = query.get("engine")
    seen = {s["engine"] for g in whole["groups"] for s in g["strata"]}
    names = list(dict.fromkeys([*(wanted or engine_names), *sorted(seen if not wanted else seen & set(wanted)),
                               *([] if wanted else ["unreported"])]))
    engines_out: list[dict] = []
    sums: dict[tuple, list[float]] = {}
    threads = 0
    for name in names:
        part = measurements.cycle_times(folder, {**query, "engine": [name]}, database=database)
        cells = [_cell(g) for g in part["groups"] if g["burn"]["starts"] or g["episodes"]]
        if name == "unreported" and not cells:
            continue
        starts = sum(c["starts"] for c in cells)
        measured = sum(c["measuredRuns"] for c in cells)
        tokens = sum(c["tokens"] or 0 for c in cells)
        active = sum(c["activeMinutes"] or 0 for c in cells)
        threads += sum(c["episodes"] for c in cells)
        for c in cells:
            acc = sums.setdefault((c["serviceTier"], c["complexity"], c["kind"], c["reopened"]), [0, 0, 0.0, 0.0])
            for i, v in enumerate((c["starts"], c["measuredRuns"], c["tokens"] or 0, c["activeMinutes"] or 0)):
                acc[i] += v
        engines_out.append({
            "engine": name, "status": _status(starts, measured), "starts": starts, "measuredRuns": measured,
            "episodes": sum(c["episodes"] for c in cells), "tokens": tokens if measured else None,
            "activeMinutes": active if measured else None,
            "pooledTokensPerMinute": tokens / active if measured and active else None,
            "pooledMinutesPerMillionTokens": active * 1_000_000 / tokens if measured and tokens else None,
            "cells": cells})
    problems = []
    for g in whole["groups"]:
        key = (g["serviceTier"], g["complexity"], g["kind"], g["reopened"])
        b = g["burn"]
        got = sums.get(key, [0, 0, 0, 0.0])
        want = [b["starts"], b["measuredRuns"], b["tokens"] or 0, b["activeMinutes"] or 0]
        for label, a, w in zip(("starts", "measuredRuns", "tokens", "activeMinutes"), got, want, strict=True):
            if not math.isclose(a, w, rel_tol=1e-9, abs_tol=1e-9):
                problems.append(f"{key}: {label} by engine {a} != report {w}")
    mixed = whole["episodes"] - threads
    if mixed < 0:
        problems.append(f"engine cells hold {threads} episodes, more than the report's {whole['episodes']}")
    return {"version": 1, "view": "by-engine", "durationUnit": "minutes", "tokenBasis": whole["tokenBasis"],
            "tierSource": whole["tierSource"], "filters": whole["filters"], "coverage": whole["coverage"],
            "episodes": whole["episodes"], "mixedEngineEpisodes": max(mixed, 0), "engines": engines_out,
            "reconciliation": {"ok": not problems, "problems": problems, "cellsChecked": len(whole["groups"])}}


def _num(value, digits: int = 1) -> str:
    return "-" if value is None else f"{value:,.{digits}f}"


def render(report: dict) -> str:
    head = ("engine", "tier", "complexity", "threads", "e2e med", "e2e p90", "tokens", "min/1M tok", "tok/min", "status")
    rows = [head]
    for e in report["engines"]:
        if not e["cells"]:
            rows.append((e["engine"], "-", "-", "0", "-", "-", "-", "-", "-", e["status"]))
        for c in e["cells"]:
            end = c["endToEndMinutes"]
            rows.append((e["engine"], c["serviceTier"], c["complexity"], str(c["episodes"]), _num(end["median"]),
                         _num(end["p90"]), _num(c["tokens"], 0), _num(c["pooledMinutesPerMillionTokens"]),
                         _num(c["pooledTokensPerMinute"], 0), c["status"]))
    width = [max(len(r[i]) for r in rows) for i in range(len(head))]
    lines = ["  ".join(v.ljust(w) for v, w in zip(r, width, strict=True)).rstrip() for r in rows]
    lines.append(f"episodes {report['episodes']}, mixed-engine episodes {report['mixedEngineEpisodes']}, "
                 f"reconciliation {'ok' if report['reconciliation']['ok'] else 'FAILED'}")
    return "\n".join(lines)


def snapshot_db(live_db: Path, copy_db: Path) -> None:
    """Copy board.db through SQLite's backup API, so a database in use is never read torn (WAL included). A reader of
    a WAL database may create its -wal and -shm: remove the ones this run made. A folder that cannot be written has no
    writer; with no WAL to miss it is read immutable instead."""
    if not live_db.is_file():
        return
    sides = [live_db.with_name("board.db-wal"), live_db.with_name("board.db-shm")]
    made = [side for side in sides if not side.exists()]
    try:
        for flags in ("mode=ro", "immutable=1"):
            if flags == "immutable=1" and sides[0].exists() and sides[0].stat().st_size:
                break
            try:
                with (contextlib.closing(sqlite3.connect(f"file:{live_db.as_posix()}?{flags}", uri=True)) as live,
                      contextlib.closing(sqlite3.connect(copy_db)) as copy):
                    live.backup(copy)
                return
            except sqlite3.Error as exc:
                error = exc
                copy_db.unlink(missing_ok=True)
        raise OSError("board.db unavailable") from error
    finally:
        for side in made:
            side.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="directory containing the snapshot")
    parser.add_argument("--from", dest="since", help="inclusive request timestamp in ISO 8601")
    parser.add_argument("--to", help="exclusive request timestamp in ISO 8601")
    parser.add_argument("--as-of", help="last occurrence included, in ISO 8601")
    parser.add_argument("--endpoint", help="cycle stage to include")
    parser.add_argument("--tier-source", choices=("requested", "served"))
    for field in ("tier", "size", "engine", "model", "effort", "where", "kind", "outcome"):
        parser.add_argument(f"--{field}", action="append", help=f"filter by {field} (repeatable)")
    parser.add_argument("--by-engine", action="store_true", help="group by engine x service tier x complexity")
    parser.add_argument("--json", action="store_true", help="print JSON (the default unless --by-engine is given)")
    parser.add_argument("--reconcile", action="store_true", help="report evidence coverage and timestamp conflicts")
    args = parser.parse_args()
    query = {key: [value] for key, value in (("from", args.since), ("to", args.to), ("asOf", args.as_of),
                                            ("endpoint", args.endpoint), ("tierSource", args.tier_source),
                                            ("reconcile", "true" if args.reconcile else None)) if value is not None}
    for field in ("tier", "size", "engine", "model", "effort", "where", "kind", "outcome"):
        if values := getattr(args, field):
            query[field] = values
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        # Board's shared modules initialize their configured data directory on import.
        # Keep that initialization away from both the snapshot and any running Board.
        with tempfile.TemporaryDirectory(prefix="board-cycle-report-") as scratch:
            os.environ.update(BOARD_DATA=scratch, BOARD_CANARY="1", BOARD_DOTENV="0")
            os.environ.pop("BOARD_SESSION_FILE", None)
            from board import measurements

            private = Path(scratch) / "snapshot"
            private.mkdir()
            snapshot_db(args.data / "board.db", private / "board.db")
            if args.by_engine:
                from board import engines

                report = by_engine(measurements, (engines.CLAUDE, engines.CODEX, engines.ANTIGRAVITY), args.data,
                                   query, private / "board.db")
            else:
                report = measurements.cycle_times(args.data, query, database=private / "board.db")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.by_engine and not args.json:
        print(render(report))
    else:
        print(json.dumps(report, indent=2, allow_nan=False))
    if args.by_engine and not report["reconciliation"]["ok"]:
        print("reconciliation failed: " + "; ".join(report["reconciliation"]["problems"]), file=sys.stderr)
        sys.exit(EXIT_RECONCILE)


if __name__ == "__main__":
    main()
