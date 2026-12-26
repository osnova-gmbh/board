"""Print the same cycle and burn-rate report as GET /api/stats/cycle-times.

Pass a snapshot directory containing board.db, usage.jsonl and decisions.jsonl
(including rotated decision logs, when available). Optional inputs from the same
directory: runs/<thread>-<run>/run.json fills a launch's requested tier when its
usage row has none, and quality.jsonl feeds --reconcile. No inputs are modified:
board.db (and its board.db-wal, if present) is read from a private temporary copy,
so a read-only snapshot works and no SQLite side files appear beside it. Take the
snapshot with SQLite's backup command rather than copying a database in use.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path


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
            for name in ("board.db", "board.db-wal"):
                if (args.data / name).is_file():
                    shutil.copyfile(args.data / name, private / name)
            report = measurements.cycle_times(args.data, query, database=private / "board.db")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
