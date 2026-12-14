"""REAL note-writer calls (the small model) for answers of the live board: the card each answer got then, and the card
it gets with this folder's prompt and button rules. The live state is only read; the notes are written on a
throwaway copy, and nothing is sent to any thread.
Usage:  python -I tests\\real_cards_replay.py <path to the live state.json> T162@Review T155 T264 ...
        (a thread's last answer of its own, or the one whose old title contains the text after @)
Prints a markdown table, and the model cost of the run."""
import shutil
import atexit
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
real = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
FIXED = re.compile(r"(?i)^the goal looks reached\b")
BOARD = re.compile(r"(?i)^(check (quality|security|the architecture)|step back: right approach\??|compare with the batch|"
                   r"continue( with left)?|where (are you|did you stop)\??)$")


def latest_with_answer(tid):
    return next((m for m in reversed(real["messages"]) if m["thread"] == tid and m.get("answer")), None)


picked = []
for arg in sys.argv[2:]:
    tid, _, words = arg.partition("@")
    mine = [m for m in real["messages"] if m["thread"] == tid and m.get("state") == "answered" and m.get("answer")
            and not m.get("review") and not m.get("compact") and (not words or words in (m.get("title") or ""))]
    if not mine:
        sys.exit(f"no answer for {arg}")
    picked.append(mine[-1])


def old_card(m):
    """The card as the page drew it: the latest message with an answer (a review placeholder too), the board's
    needs line as subtitle, the DONE line as body, the row's buttons and "open the chat"."""
    t = real["threads"][m["thread"]]
    shown = latest_with_answer(m["thread"]) or m
    needs = (t.get("needs") or "").strip()
    acts = (["accept as done"] if t.get("complete") else []) + [o.get("label", "") for o in t.get("options") or []
                                                                if not re.match(r"(?i)^accept as done$", o.get("label", ""))]
    return {"head": shown.get("title") or t.get("title") or m["thread"], "sub": needs or shown.get("subtitle") or "",
            "body": t.get("done") or shown.get("summary") or "", "buttons": [*acts[:4], "open the chat"]}


tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-cards-replay-"))
atexit.register(shutil.rmtree, tmp, True)        # the folder goes when the script ends
threads = {m["thread"]: dict(real["threads"][m["thread"]]) for m in picked}
(tmp / "state.json").write_text(json.dumps({"threads": threads, "permissions": [], "messages": [dict(m) for m in picked]}),
                                encoding="utf-8")
before = {m["id"]: old_card(m) for m in picked}
os.environ["BOARD_DATA"] = str(tmp)
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import buttons, config, status, store, summaries, textrules

assert config.DATA == tmp, "the replay must never touch the real data folder"
buttons.match_decision_buttons = lambda tid: None       # git checks of the live folders don't matter here
summaries.uncomplete_if_open = lambda msg, at_start=False: None
costs: list[float] = []
_run = subprocess.run


def run_and_count(*args, **kw):
    r = _run(*args, **kw)
    try:
        costs.append(float(json.loads(r.stdout or "{}").get("total_cost_usd") or 0))
    except ValueError:
        pass
    return r


summaries.subprocess.run = run_and_count


def cell(x: object) -> str:
    return " ".join(str(x).split()).replace("|", "/")


print("| thread | before | after |\n|---|---|---|")
for msg in list(store.state["messages"]):
    tid = msg["thread"]
    t = store.state["threads"][tid]
    summ = textrules.parse_summary(msg.get("answer") or "")
    # the row as the run left it under the new rules: the agent's own buttons, no review or batch button next to a
    # reached goal, no plain fallbacks
    t["options"] = [o for o in status.without_close(t.get("options") or []) if not BOARD.match(o.get("label", ""))]
    t.update(run="idle", deciding=False, status="need")
    for key in ("title", "subtitle", "summary", "summaryError", "buttons"):
        msg.pop(key, None)
    summaries.summarize(msg)
    needs = (t.get("needs") or "").strip()
    labels = [o["label"] for o in t.get("options") or []]
    after = {"head": msg.get("title") or "(no note: " + str(msg.get("summaryError")) + ")",
             "sub": "" if FIXED.match(needs) or textrules.is_none(needs) else needs,
             "body": msg.get("summary") or "", "buttons": (["accept as done"] if t.get("complete") else []) + labels}
    after["sub"] = after["sub"] or msg.get("subtitle") or ""
    if not after["buttons"]:
        after["buttons"] = ["open the chat"]
    b = before[msg["id"]]
    fmt = lambda c: (f"**{cell(c['head'])}**<br>{cell(c['sub'])}<br>{cell(c['body'])}<br>buttons: "
                     + " · ".join(cell(x) for x in c["buttons"]))
    print(f"| {tid} | {fmt(b)} | {fmt(after)} |")
print(f"\nmodel cost of this replay: ${sum(costs):.4f} for {len(costs)} notes")
