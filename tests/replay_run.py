"""Replay the engine for one finished live run on a throwaway copy, with a FAKE engine reply (nothing is spent or sent).
Shows any exception the live engine thread would have hit. Usage:  python -I tests\\replay_run.py T10 00ad11bccc
"""
import shutil
import atexit
import json
import os
import pathlib
import sys
import tempfile
import traceback

tid, run = sys.argv[1], sys.argv[2]
HERE = pathlib.Path(__file__).resolve().parent.parent
real = json.loads((HERE / "data" / "state.json").read_text(encoding="utf-8"))
tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-replay-"))
atexit.register(shutil.rmtree, tmp, True)        # the folder goes when the script ends
(tmp / "state.json").write_text(json.dumps(real), encoding="utf-8")
os.environ["BOARD_DATA"] = str(tmp)
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import decider, decisions, runs, store, textrules
runs.start_run = lambda t, m: print("would start:", t, m["text"][:100])
decider.ENGINE = lambda prompt, cwd: ("DECISION: complete\nREASON: replay: the fake engine reply for this check\nIMPORTANCE: digest", {})
msg = next(m for m in store.state["messages"] if m["id"] == run)
store.state["messages"] = [m for m in store.state["messages"] if not (m["thread"] == tid and m["at"] > msg["at"])]
store.procs.clear()
try:
    print("prompt chars:", len(decisions.engine_prompt(tid, store.state["threads"][tid], msg, textrules.parse_summary(msg["answer"]), store.state["messages"], [])))
    print("decision:", decisions.decide_next(tid, msg, textrules.parse_summary(msg["answer"])))
except Exception:
    traceback.print_exc()
print("answer tail:", repr((msg.get("answer") or "")[-300:]))
