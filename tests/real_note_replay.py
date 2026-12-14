"""REAL note-writer calls (the small model) for finished runs of the live board, with the prompt and code in this
folder: each answer's note is written again on a throwaway copy of the state, and the board's check judges the answer
with the new note. Nothing is stored in the live state, and nothing is sent to any thread.
Usage:  python -I tests\\real_note_replay.py T65 T16@12-04T14:01 ...
        (a thread's last answered run, or the run answered at that UTC time, as month-dayThour:minute)"""
import shutil
import atexit
import json
import os
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
real = json.loads((HERE / "data" / "state.json").read_text(encoding="utf-8"))
picked = []
for arg in sys.argv[1:]:
    tid, _, at = arg.partition("@")
    mine = [m for m in real["messages"] if m["thread"] == tid and m.get("state") == "answered" and m.get("answer")
            and not m.get("review") and not m.get("compact") and (not at or (m.get("answeredAt") or "")[5:16] == at)]
    if not mine:
        sys.exit(f"no answered run for {arg}")
    picked.append(mine[-1])
tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-note-replay-"))
atexit.register(shutil.rmtree, tmp, True)        # the folder goes when the script ends
(tmp / "state.json").write_text(json.dumps({"threads": real["threads"], "permissions": [], "messages": picked}), encoding="utf-8")
os.environ["BOARD_DATA"] = str(tmp)
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import buttons, config, store, summaries, textrules

assert config.DATA == tmp, "the replay must never touch the real data folder"
buttons.match_decision_buttons = lambda tid: None       # only the note and the check matter here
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


def plain(x: object) -> str:
    return str(x).encode("ascii", "replace").decode()


for msg in list(store.state["messages"]):
    old = msg.get("summary") or ""
    for key in ("title", "subtitle", "summary", "summaryError"):
        msg.pop(key, None)
    summaries.summarize(msg)
    answer, note = msg.get("answer") or "", msg.get("summary") or ""
    summ = textrules.parse_summary(answer)
    print(f"=== {msg['thread']} answered {msg.get('answeredAt')}  LEFT: {plain(textrules.short(summ.get('left'), 60))}"
          f" | NEEDS YOU: {plain(textrules.short(summ.get('needs'), 50))} | GOAL REACHED: {plain(summ.get('goal_reached'))}")
    if msg.get("summaryError"):
        print("    the note writer failed:", msg["summaryError"])
        continue
    print(f"    title: {plain(msg.get('title'))} | {plain(msg.get('subtitle'))}")
    for line in note.splitlines():
        print("    | " + plain(line))
    print("    check with the old note:", plain(textrules.not_finished(answer, old)) or "finished")
    print("    check with the new note:", plain(textrules.not_finished(answer, note)) or "finished")
print(f"\n{len(costs)} note-writer call(s), ${sum(costs):.4f} in total | throwaway folder: {tmp}")
