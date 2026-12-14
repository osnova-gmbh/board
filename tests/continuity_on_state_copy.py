"""Continuity on a copy of a real board state: every open work thread in turn ends its run at Claude's usage limit
(the fixture's notice), with continuity on, and the board must move it to the next engine of the order without
error; the page's state, the stats and the return watch must work on the result. Nothing is started: runs are
recorded, not run. The live board's files are only read.
Run:  python -I tests\\continuity_on_state_copy.py [path to state.json]   (default: the board's data/state.json)
"""
import atexit
import json
import os
import pathlib
import shutil
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
SRC = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent.parent / "data" / "state.json")
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-continuity-copy-"))
atexit.register(shutil.rmtree, TMP, True)        # the folder goes when the script ends
shutil.copy(SRC, TMP / "state.json")
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(HERE))
from board import agents, config, continuity, ownbranches, payload, runs, stats, store
assert config.DATA == TMP, "the copy only"

NOTICE = json.loads((HERE / "tests" / "fixtures" / "continuity" / "claude-limit.json").read_text(encoding="utf-8"))["text"]


def main() -> int:
    store.state.clear()
    store.state.update(json.loads((TMP / "state.json").read_text(encoding="utf-8")))
    cfg = {"enabled": True, "order": {"work": ["claude", "codex", "pi"], "orch": ["claude", "codex"],
                                      "review": ["claude", "codex"], "probe": ["claude", "codex"]},
           "wait_minutes": 45, "return": "return"}
    real = config.setting
    config.setting = lambda name, default=None: cfg if name == "continuity" else real(name, default)
    started = []
    runs.start_run = lambda tid, msg: started.append(tid)
    agents.engine_missing = lambda e: ""
    ownbranches.of = lambda tid: frozenset()          # no commits in the user's folders from this check
    store.save_and_push = lambda *a, **k: None
    picked = [tid for tid, t in store.state["threads"].items()
              if t.get("status") != "done" and (t.get("engine") or "claude") == "claude"][:25]
    moved, errors = 0, []
    for tid in picked:
        t = store.state["threads"][tid]
        store.state.pop("accounts", None)             # each thread on its own: Claude just ran out
        t["run"] = "running"
        msg = {"id": f"copy-{tid}", "thread": tid, "text": "continue", "at": store.now(), "state": "running",
               "startedAt": store.now(), "by_orch": True}
        store.state["messages"].append(msg)
        runs.tail = lambda path, pid: iter([json.dumps({"type": "result", "result": NOTICE, "is_error": True})])
        store.procs[tid] = object()
        try:
            runs.read_run(tid, msg, 0, TMP / f"{tid}-copy.jsonl")
        except Exception as e:
            errors.append(f"{tid}: {type(e).__name__}: {e}")
            continue
        if t.get("engine") != "claude":
            moved += 1
        elif "limit" not in t and not t.get("hold"):
            errors.append(f"{tid}: neither moved nor waiting")
    with store.lock:
        page = payload.page_state(store.state)
    rows = sum(1 for t in page["threads"].values() if t.get("movedFrom"))
    data = stats.gather({"threads": store.state["threads"], "messages": store.state["messages"],
                         "permissions": store.state.get("permissions") or []})
    back = continuity.return_due("2999-01-01T00:00:00Z")
    print(f"threads tried: {len(picked)} | moved: {moved} | started: {len(started)} | rows with the move: {rows}")
    print(f"failovers counted: {continuity.count(store.state)} | in the decision log: {len(data['failovers'])}")
    print(f"went back after the reset: {len(back)}")
    for e in errors:
        print("ERROR", e)
    local = sum(n for k, n in continuity.count(store.state).items() if not k.startswith("cloud>"))
    # a thread that came from the cloud stays on this PC (its cloud session is gone); the others go back
    ok = not errors and moved == len(picked) == rows == len(data["failovers"]) and len(back) == local
    print("PASS" if ok else "FAIL")
    shutil.rmtree(TMP, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
