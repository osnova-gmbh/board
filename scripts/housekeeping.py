"""The board's housekeeping jobs by hand (board/housekeeping.py):

    python -I scripts/housekeeping.py list
    python -I scripts/housekeeping.py dry-run <job>     # lists what the job would do, changes nothing
    python -I scripts/housekeeping.py run <job>

BOARD_DATA names the board's data folder (default: this checkout's data). The board's threads are read from it
read-only; a real run writes one line per action to its housekeeping.jsonl."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from board import housekeeping

if __name__ == "__main__":
    sys.exit(housekeeping.main())
