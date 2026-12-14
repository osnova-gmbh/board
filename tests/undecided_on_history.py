"""Replay the board's pick-up of finished answers that never got a decision (decisions.undecided_answers) on a copy of
the board's real state:

    python -I tests/undecided_on_history.py --data <folder with state.json and decisions.jsonl> [--only T224,T116]

The two files are copied into a fresh temporary folder first, and the board runs on that copy: nothing is written
where they came from. Which threads does the board pick up now, and where does each end? The decision engine is not
called: every engine decision is "complete" (the board's own checks and its review gate still decide what that
becomes). The gate measures the threads' work for real (git and gh, read-only). A review the gate starts does not
run: its verdict comes back ok, and the thread is decided again on it, as the board does when a review ends.
Prints one line per thread picked; exit code 1 when one of --only does not end complete.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, help="folder with copies of state.json and decisions.jsonl")
    ap.add_argument("--only", default="", help="threads that must end complete, comma separated")
    a = ap.parse_args()
    src = pathlib.Path(a.data).resolve()
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-undecided-replay-"))
    for name in ("state.json", "decisions.jsonl"):
        shutil.copyfile(src / name, tmp / name)
    os.environ["BOARD_DATA"] = str(tmp)
    sys.path.insert(0, str(HERE))
    from board import config, decider, decisions, reviews, runs, store, summaries
    assert config.DATA.resolve() == tmp.resolve(), "the replay must run on its own copy"
    decider.ENGINE = lambda prompt, cwd: ("DECISION: complete\nREASON: replay: the engine finds the goal reached", {"secs": 0})
    decider.ENGINE_FALLBACK = None
    started: list = []
    runs.start_run = lambda tid, msg: started.append((tid, msg))
    summaries.summarize = lambda msg: None
    store.SYNC_SAVE = True

    def settle(tid: str) -> None:
        end = time.time() + 600
        while time.time() < end:
            t = store.state["threads"][tid]
            if not (t.get("deciding") or tid in decisions._engine_busy or tid in decisions._again):
                return
            time.sleep(0.2)

    picked = decisions.undecided_answers()
    print("picked:", ", ".join(picked) or "none")
    for tid in picked:
        settle(tid)
        for _ in range(3):                  # a review the gate starts: its verdict comes back ok
            rv = next((m for x, m in started if x == tid and m.get("review") and not m.get("reviewThread")), None)
            if not rv:
                break
            rtid = reviews.spawn_review(tid, rv, rv["review"])
            started[:] = [(x, m) for x, m in started if m is not rv and x != rtid]
            reviews.deliver_review(tid, rtid, rv["review"], {"verdict": "ok", "must_fix": "nothing"}, "VERDICT: ok", False)
            time.sleep(0.5)
            settle(tid)
    bad = []
    for tid in picked:
        t = store.state["threads"][tid]
        last = [d for d in store.recent_decisions(tid, n=20) if d.get("decision") not in decisions.NOT_SETTLING]
        trail = " -> ".join(f"{d['decision']}({(d.get('inputs') or {}).get('run', '')})" for d in last[-3:])
        print(f"{tid}: complete={bool(t.get('complete'))} status={t.get('status')} needs={t.get('needs')!r} | {trail}")
    for tid in [x for x in a.only.split(",") if x]:
        if tid not in picked or not store.state["threads"][tid].get("complete"):
            bad.append(tid)
    if bad:
        print("not complete:", ", ".join(bad))
    for th in [x for x in threading.enumerate() if x is not threading.current_thread() and x.daemon]:
        th.join(timeout=120)                  # a decision still finishing (its buttons): before its folder goes
        if th.is_alive():
            print("still running:", th.name)
    shutil.rmtree(tmp, ignore_errors=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
