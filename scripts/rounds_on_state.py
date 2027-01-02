"""What the review round would list now, on a copy of the board's state: the threads it lists, the ones it counts for
the user instead, and the ones the old rule listed (every complete thread, every needs-you thread).

    python -I scripts/rounds_on_state.py <state.json>

Runs the board's own rounds code on a throwaway data folder; gh is never asked (every pull request counts as fine).
Read the live state only with a copy taken in share mode."""
import json
import os
import pathlib
import sys
import tempfile
import time

if len(sys.argv) < 2:
    print(__doc__)
    sys.exit(2)
os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-rounds-state-")
os.environ.setdefault("BOARD_NO_BROWSER", "1")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from board import store, textrules
from board.plugins.core.orchestration import rounds

with open(sys.argv[1], encoding="utf-8") as f:
    state = json.load(f)
store.state.clear()
store.state.update(state)
store.procs.clear()
rounds.PR_CHECK = lambda pr: ""
rounds.CI_OPEN = list
now = time.time()
user: list[str] = []
listed = rounds.attention(now, user)
old = {tid for tid, t in store.state["threads"].items()
       if tid != "ORCH" and rounds.thread_items(tid, t, now) is not None
       and (t.get("complete") or not textrules.is_none(t.get("needs")) or rounds.thread_items(tid, t, now))}
print(f"threads: {len(store.state['threads'])}")
print(f"listed now (ORCH can move): {len(listed)}  {sorted(x['thread'] for x in listed)}")
print(f"counted for the user, not listed: {len(user)}")
print(f"the old rule would list (about): {len(old | {x['thread'] for x in listed})}")
