"""Read-only: run the current "is it really done" check over every answer the board already called complete, and over
every thread that carries the mark now, to see what the check would say today: still complete, a question for the user,
or parked. Nothing is written; the engine is not called.
Usage:  python -I tests\\done_check_on_history.py [-v]"""
import shutil
import atexit
import collections
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-done-check-")
atexit.register(shutil.rmtree, os.environ["BOARD_DATA"], True)        # the folder goes when the script ends
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import textrules

VERBOSE = "-v" in sys.argv
data = HERE / "data"
state = json.loads((data / "state.json").read_text(encoding="utf-8"))
decs = [json.loads(ln) for ln in (data / "decisions.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
by_id = {m.get("id"): m for m in state["messages"]}


def verdict(msg: dict) -> tuple[str, str]:
    """What the check says about one answer: ("complete", ""), ("ask-user", the question) or ("park", why)."""
    answer, note = msg.get("answer") or "", msg.get("summary") or ""
    why = textrules.not_finished(answer, note)
    if not why:
        return "complete", ""
    ask = textrules.asks_user(answer)
    return ("ask-user", ask) if ask else ("park", textrules.waits_note(answer, why))


def show(tid: str, at: str, kind: str, why: str, msg: dict) -> None:
    summ = textrules.parse_summary(msg.get("answer") or "")
    print(f"  {tid:5} {at[:16]:16} -> {kind:8} {textrules.short(why, 110)}")
    if VERBOSE:
        print(f"        LEFT: {textrules.short(summ.get('left'), 110)} | NEEDS YOU: {textrules.short(summ.get('needs'), 60)}"
              f" | GOAL REACHED: {textrules.short(summ.get('goal_reached'), 20)}")


print("1. Every answer the board called complete (decisions.jsonl):")
count: collections.Counter[str] = collections.Counter()
for d in decs:
    if d.get("decision") != "complete":
        continue
    msg = by_id.get((d.get("inputs") or {}).get("run"))
    if not msg or not msg.get("answer"):
        count["answer no longer in state.json"] += 1
        continue
    kind, why = verdict(msg)
    count[kind] += 1
    show(d.get("thread", "?"), d.get("at") or "", kind, why, msg)
print("  " + "; ".join(f"{n} {k}" for k, n in count.most_common()))

print("\n2. Threads that carry the complete mark now (state.json), not closed:")
count = collections.Counter()
for tid, t in state["threads"].items():
    if not t.get("complete") or t.get("status") == "done":
        continue
    last = next((m for m in reversed(state["messages"])
                 if m["thread"] == tid and m.get("answer") and not m.get("review") and not m.get("compact")), None)
    if not last:
        continue
    kind, why = verdict(last)
    count[kind] += 1
    show(tid, last.get("answeredAt") or last.get("at") or "", kind, why, last)
print("  " + ("; ".join(f"{n} {k}" for k, n in count.most_common()) or "none"))

print("\n3. Every answer that says GOAL REACHED: yes, by what its LEFT line says:")
count = collections.Counter()
for m in state["messages"]:
    if m.get("thread") == "ORCH" or m.get("review") or m.get("state") != "answered" or not m.get("answer"):
        continue
    if not (textrules.parse_summary(m["answer"]).get("goal_reached") or "").strip().lower().startswith("yes"):
        continue
    count[verdict(m)[0]] += 1
print("  " + "; ".join(f"{n} {k}" for k, n in count.most_common()))
