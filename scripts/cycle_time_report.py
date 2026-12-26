"""Print the same cycle and burn-rate report as GET /api/stats/cycle-times.

Pass a snapshot directory containing board.db, usage.jsonl and decisions.jsonl
(including rotated decision logs, when available). No inputs are modified.
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="directory containing the snapshot")
    parser.add_argument("--from", dest="since", help="inclusive request timestamp in ISO 8601")
    parser.add_argument("--to", help="exclusive request timestamp in ISO 8601")
    args = parser.parse_args()
    query = {key: [value] for key, value in (("from", args.since), ("to", args.to)) if value is not None}
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        # Board's shared modules initialize their configured data directory on import.
        # Keep that initialization away from both the snapshot and any running Board.
        with tempfile.TemporaryDirectory(prefix="board-cycle-report-") as scratch:
            os.environ.update(BOARD_DATA=scratch, BOARD_CANARY="1", BOARD_DOTENV="0")
            os.environ.pop("BOARD_SESSION_FILE", None)
            from board import measurements

            report = measurements.cycle_times(args.data, query)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
