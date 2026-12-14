"""One REAL engine call for one finished run of the live board, replayed on a throwaway copy of its state with the
code in this folder: the thread is put back to where it stood when that run ended, the engine decides, and the
decision is carried out in the copy only. Nothing is sent to the thread, and the live state is not touched.
Usage:  python -I tests\\real_engine_replay.py T14 [message id] [--with-note] [--raw] [--drop-reason]
        (default: the thread's last answered run; --with-note also writes the run's note again with the real note
        writer, started together with the decision as at a real run's end, to see the decision wait for it;
        --raw prints each reply as the engine wrote it; --drop-reason takes the REASON line out of the first
        reply, to see the engine asked for it again)"""
import shutil
import atexit
import json
import os
import pathlib
import sys
import tempfile
import threading
import time

args = [a for a in sys.argv[1:] if not a.startswith("--")]
WITH_NOTE = "--with-note" in sys.argv
tid = args[0]
run = args[1] if len(args) > 1 else ""
HERE = pathlib.Path(__file__).resolve().parent.parent
real = json.loads((HERE / "data" / "state.json").read_text(encoding="utf-8"))
mine = [m for m in real["messages"] if m["thread"] == tid]
msg = next(m for m in reversed(mine) if (m.get("id") == run if run else m.get("state") == "answered" and m.get("answer")
                                         and not m.get("review") and not m.get("compact")))
keep = [m for m in mine if m["at"] <= msg["at"]]
tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-engine-replay-"))
atexit.register(shutil.rmtree, tmp, True)        # the folder goes when the script ends
(tmp / "state.json").write_text(json.dumps({"threads": real["threads"], "permissions": [], "messages": keep}), encoding="utf-8")
src = HERE / "data" / "decisions.jsonl"
if src.exists():
    lines = [ln for ln in src.read_text(encoding="utf-8").splitlines()
             if f'"thread": "{tid}"' in ln and (json.loads(ln).get("at") or "") <= (msg.get("answeredAt") or msg["at"])]
    (tmp / "decisions.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
os.environ["BOARD_DATA"] = str(tmp)
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, decider, decisions, reviews, runs, store, summaries, textrules

assert config.DATA == tmp, "the replay must never touch the real data folder"
timing: dict[str, float] = {}
dropped: list[str] = []
_engine, _landed = decider.ENGINE, summaries.summary_landed


def timed_engine(prompt, cwd):
    timing.setdefault("engine asked", time.time())
    text, info = _engine(prompt, cwd)
    if "--raw" in sys.argv:                      # the engine's reply as it wrote it, before the board reads it
        print("---- engine reply ----\n" + (text or "(nothing)") + "\n---- end of reply ----", flush=True)
    if "--drop-reason" in sys.argv and not dropped:      # the first reply reaches the board without its reason
        dropped.append(text or "")
        text = "\n".join(ln for ln in (text or "").splitlines()
                         if not ln.strip().lstrip("*-").strip().upper().startswith("REASON"))
    return text, info


def timed_landed(m):
    timing.setdefault("note landed", time.time())
    return _landed(m)


decider.ENGINE, summaries.summary_landed = timed_engine, timed_landed
sent = []
runs.start_run = lambda _tid, m: sent.append(m["text"])
last = next(m for m in store.state["messages"] if m["id"] == msg["id"])
summ = textrules.parse_summary(last["answer"])
th = store.state["threads"][tid]
# the thread as the board leaves it when a run ends (runs.read_run), before the engine decides
th["done"], th["left"], th["needs"] = summ.get("done", ""), summ.get("left", ""), summ.get("needs", "")
th["asked"] = "" if textrules.is_none(th.get("needs")) else (th.get("needs") or "")
th["options"] = summ["options"] + [reviews.review_option(k) for k in reviews.review_kinds(tid, th, summ)]
th["complete"], th["run"], th["status"] = False, "idle", "need"
for key in ("parked", "lastDecision", "escalated", "deciding", "pendingAsk", "snoozeUntil"):
    th.pop(key, None)
store.procs.clear()
began = time.time()
if WITH_NOTE:
    # as at a real run's end (runs.read_run): the note is being written while the decision starts
    for key in ("title", "subtitle", "summary", "summaryError"):
        last.pop(key, None)
    last["summarizing"] = True
    threading.Thread(target=summaries.summarize_then_settle, args=(last,), daemon=True).start()
kind = decisions.decide_next(tid, last, summ)
check = textrules.not_finished(last.get("answer") or "", last.get("summary") or "")
entry = next(d for d in reversed(store.recent_decisions(tid, n=20)) if (d.get("inputs") or {}).get("run") == last["id"])
print(json.dumps({
    "thread": tid, "run": last["id"], "answered": last.get("answeredAt"),
    "agent_lines": {k: summ.get(k) for k in ("left", "needs", "goal_reached")},
    "board_check": check or "finished: complete is available",
    "note": last.get("summary"),
    "seconds_after_the_run_ended": {k: round(v - began, 1) for k, v in timing.items()},
    "decision": kind, "engine_said": entry.get("proposed") or kind, "reason": entry.get("reason"),
    "waits_for": entry.get("waits_for"), "ask_user": entry.get("ask_user"), "message": entry.get("message"),
    "importance": entry.get("importance"), "engine_secs": entry.get("engine_secs"), "cost_usd": entry.get("cost_usd"),
    "row": {"needs": th.get("needs"), "complete": th.get("complete"), "parked": th.get("parked"),
            "buttons": [(o["label"], bool(o.get("rec"))) for o in th.get("options") or []]},
    "would_send": sent}, indent=1))
print("throwaway folder:", tmp)
