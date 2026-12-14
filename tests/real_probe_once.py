"""One REAL probe (a Claude run, capped by --max-budget-usd) on a throwaway board: a fake parent, a fixed spawn decision,
the real spawn limits, the real probe run and the real hand-back. Nothing touches the live board or any repository.
Permission requests are denied automatically so it can't hang. Usage:  python -I tests\\real_probe_once.py
"""
import shutil
import atexit
import json
import os
import pathlib
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent.parent
tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-probe-real-"))
atexit.register(shutil.rmtree, tmp, True)        # the folder goes when the script ends
os.environ["BOARD_DATA"] = str(tmp)
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, decider, decisions, runs, store, summaries, textrules
assert config.DATA == tmp

parent_sent = []
real_start = runs.start_run
runs.start_run = lambda tid, msg: real_start(tid, msg) if store.state["threads"][tid].get("kind") == "probe" else parent_sent.append(msg)
summaries.summarize = lambda msg: None
decider.ENGINE = lambda prompt, cwd: ("DECISION: spawn\nREASON: needs evidence before choosing how to read config files\n"
                                "SPAWN: json bom | scratch | whether Python's json.loads accepts text that starts with a UTF-8 BOM, "
                                "and whether reading the file with encoding utf-8-sig fixes it | a 3-line Python experiment in your "
                                "scratch folder and its exact output", {"secs": 0})


def deny_cards():
    while True:
        for f in config.PENDING.glob("*.json"):
            req = json.loads(f.read_text(encoding="utf-8"))
            print("denied a permission request:", req.get("tool"), str(req.get("input"))[:120], flush=True)
            (config.DECISIONS / f"{req['id']}.json").write_text(json.dumps({"allow": False, "message": "not in this test"}), encoding="utf-8")
            f.unlink()
        time.sleep(1)


threading.Thread(target=deny_cards, daemon=True).start()
pdir = tmp / "parent"
pdir.mkdir()
store.state["threads"]["T01"] = {"id": "T01", "title": "config reader", "goal": "read config files robustly", "cwd": str(pdir),
                             "driver": "board", "status": "need", "run": "idle", "options": [], "needs": ""}
ans = "Wrote the reader.\nDONE: config reader written\nLEFT: decide BOM handling\nNEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none"
m = {"id": "m1", "thread": "T01", "text": "go", "at": store.now(), "state": "answered", "answer": ans, "answeredAt": store.now()}
store.state["messages"].append(m)
store.state["threads"]["T01"]["deciding"] = True
kind = decisions.decide_next("T01", m, textrules.parse_summary(ans))
probe = store.state["threads"]["T01"].get("waitingProbe")
print("decision:", kind, "probe:", probe, flush=True)
t0 = time.time()
while probe and not store.state["threads"][probe].get("probeDone") and time.time() - t0 < 900:
    time.sleep(3)
p = store.state["threads"].get(probe) or {}
pm = [x for x in store.state["messages"] if x["thread"] == probe]
print(json.dumps({"probe": probe, "folder": p.get("cwd"), "probeDone": p.get("probeDone"), "complete": p.get("complete"),
                  "cost": pm[-1].get("cost") if pm else None, "secs": round(time.time() - t0),
                  "parent_waiting": store.state["threads"]["T01"].get("waitingProbe"),
                  "sent_to_parent": [x["text"] for x in parent_sent],
                  "decisions": store.recent_decisions("T01", n=5)}, indent=1, default=str))
print("throwaway folder:", tmp)
