"""One REAL engine call (read-only Codex) for one idle thread, on a throwaway copy of the board's state.
Nothing is sent to the thread: start_run is replaced, and the decision is logged in the throwaway folder.
Usage:  python -I tests\\real_engine_once.py T02
"""
import shutil
import atexit
import json
import os
import pathlib
import sys
import tempfile

tid = sys.argv[1]
HERE = pathlib.Path(__file__).resolve().parent.parent
real = json.loads((HERE / "data" / "state.json").read_text(encoding="utf-8"))
t = real["threads"][tid]
assert t.get("run") != "running", "pick an idle thread"
tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-engine-real-"))
atexit.register(shutil.rmtree, tmp, True)        # the folder goes when the script ends
(tmp / "state.json").write_text(json.dumps({"threads": real["threads"], "permissions": [],
                                            "messages": [m for m in real["messages"] if m["thread"] == tid]}), encoding="utf-8")
src = HERE / "data" / "decisions.jsonl"
if src.exists():
    lines = [ln for ln in src.read_text(encoding="utf-8").splitlines() if f'"thread": "{tid}"' in ln]
    (tmp / "decisions.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
os.environ["BOARD_DATA"] = str(tmp)
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import decisions, runs, store, textrules
sent = []
runs.start_run = lambda _tid, msg: sent.append(msg["text"])
store.save_and_push = lambda: None
last = next(m for m in reversed(store.state["messages"]) if m.get("state") == "answered" and m.get("answer"))
summ = textrules.parse_summary(last["answer"])
th = store.state["threads"][tid]
th["asked"] = "" if textrules.is_none(th.get("needs")) else th.get("needs", "")
kind = decisions.decide_next(tid, last, summ)
entry = store.recent_decisions(tid, n=1)[-1]
print(json.dumps({"kind": kind, "entry": entry, "would_send": sent, "row": th.get("lastDecision"),
                  "options": [o["label"] for o in th.get("options") or []]}, indent=1))
print("throwaway folder:", tmp)
