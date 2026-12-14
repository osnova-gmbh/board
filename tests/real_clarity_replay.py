"""REAL note-writer calls (the small model) for the 20 worst questions of the button research, with the prompts in this
folder: for each, the report the user saw (found in the live board's state and its archives by the words they typed
next, tests/fixtures/clarity_worst20.json) gets its note written again on a throwaway copy of the state, and is run
through the board's own clarity check. Nothing is stored in the live state and nothing is sent to any thread.
Prints the old title and subtitle against the new ones, so the rules can be judged by eye; costs a few cents.
Usage:  python -I tests\real_clarity_replay.py [n n ...]      (the numbers of the worst 20; none = all that are found)
BOARD_REPLAY_FROM=<data folder> reads another board's state (a worktree has none of its own)."""
import shutil
import atexit
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
items = json.loads((HERE / "tests" / "fixtures" / "clarity_worst20.json").read_text(encoding="utf-8"))["items"]
want = {int(a) for a in sys.argv[1:]}
DATA = pathlib.Path(os.environ.get("BOARD_REPLAY_FROM") or HERE / "data")      # the board whose state is read (read only)
real = json.loads((DATA / "state.json").read_text(encoding="utf-8"))
msgs = list(real["messages"])
for f in sorted((DATA / "archive").glob("*.json")):
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        continue
    msgs += [m for m in (data.get("messages") if isinstance(data, dict) else data) or [] if isinstance(m, dict)]


def card_of(find: str):
    """The answer whose note title or first line starts with the card's title as the user saw it (the oldest one)."""
    f = " ".join(find.lower().split())
    for m in msgs:
        if not m.get("answer") or m.get("review"):
            continue
        first = next((ln for ln in str(m["answer"]).splitlines() if ln.strip()), "")
        if any(" ".join(str(x or "").lower().split()).startswith(f) or f in " ".join(str(x or "").lower().split())[:120]
               for x in (m.get("title"), first)):
            return m
    return None


def seen_before(quote: str):
    """The answer the user was looking at when they typed words holding the quote: the thread's answer before it."""
    q = " ".join(quote.lower().split())[:60]
    for i, m in enumerate(msgs):
        if q and q in " ".join(str(m.get("text") or "").lower().split()) and not m.get("from_agent") and not m.get("by_orch"):
            prior = [x for x in msgs[:i] if x.get("thread") == m.get("thread") and x.get("answer") and not x.get("review")]
            if prior:
                return prior[-1]
    return None


picked = []
for it in items:
    if want and it["n"] not in want:
        continue
    m = (card_of(it["find"]) if it.get("find") else None) or seen_before(it["quote"])
    if m:
        picked.append((it, dict(m)))
    else:
        # the board no longer holds the card: the report as the research reconstructed it (the fixture's "saw") is
        # replayed on a thread of its own, with no earlier task to read, and marked so
        tid = f"FX{it['n']}"
        picked.append((it, {"id": f"fx{it['n']}", "thread": tid, "text": "continue", "at": "2026-12-11T12:00:00Z",
                            "answeredAt": "2026-12-11T12:05:00Z", "state": "answered", "answer": it["saw"],
                            "reconstructed": True}))
        real["threads"].setdefault(tid, {"id": tid, "title": it["quote"][:40], "cwd": "", "driver": "board"})
        print(f"#{it['n']}: not in this board's state any more; replaying the research's reconstruction of the report")
# each thread's first message goes along: the note writer is told the thread's task from it
firsts = [next(m for m in msgs if m.get("thread") == tid) for tid in dict.fromkeys(m["thread"] for _, m in picked)
          if not tid.startswith("FX")]
firsts = [dict(m) for m in firsts if m["id"] not in {x["id"] for _, x in picked}]
tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-clarity-replay-"))
atexit.register(shutil.rmtree, tmp, True)        # the folder goes when the script ends
(tmp / "state.json").write_text(json.dumps({"threads": real["threads"], "permissions": [], "messages": firsts + [m for _, m in picked]}),
                                encoding="utf-8")
os.environ["BOARD_DATA"] = str(tmp)
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import buttons, clearcheck, config, store, summaries, textrules

assert config.DATA == tmp, "the replay must never touch the real data folder"
buttons.match_decision_buttons = lambda tid: None


def plain(x: object) -> str:
    return str(x).encode("ascii", "replace").decode()


for it, _ in picked:
    msg = next(m for m in store.state["messages"] if m["id"] == _["id"])
    old = (plain(msg.get("title")), plain(msg.get("subtitle")))
    for key in ("title", "subtitle", "summary", "summaryError"):
        msg.pop(key, None)
    summaries.summarize(msg)
    summ = textrules.parse_summary(msg.get("answer") or "")
    print(f"=== #{it['n']} {plain(it['quote'][:60])}" + ("  [reconstructed report]" if msg.get("reconstructed") else ""))
    print("    the report's own lines:", plain("; ".join(clearcheck.problems(summ, msg.get("answer") or "")) or "no problem for the check"))
    print(f"    was: {old[0]} | {old[1]}")
    if msg.get("summaryError"):
        print("    the note writer failed:", msg["summaryError"])
        continue
    print(f"    now: {plain(msg.get('title'))} | {plain(msg.get('subtitle'))}")
    for line in (msg.get("summary") or "").splitlines():
        print("    | " + plain(line))
print(f"\nthrowaway folder: {tmp}")
