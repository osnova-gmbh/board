"""Read-only: run the current user-only guard over every live 'continue' instruction the engine already sent, to see
what the wider guard would now hold back (and whether those are real user-only actions or false alarms).
Usage:  python -I tests\\guard_on_history.py"""
import shutil
import atexit
import json
import os
import pathlib
import re
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-guard-")
atexit.register(shutil.rmtree, os.environ["BOARD_DATA"], True)        # the folder goes when the script ends
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import useronly
decs = [json.loads(ln) for ln in (HERE / "data" / "decisions.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
cont = [d for d in decs if d.get("decision") == "continue" and d.get("message")]
held = []
for d in cont:
    for s in re.split(r"(?<=[.;!?])\s+|\n", d["message"]):
        for m in useronly.USER_ONLY.finditer(s):
            if not useronly._action_deferred(s, m):
                part = next(k for k, p in useronly.USER_ONLY_PARTS.items() if re.fullmatch(p, m.group(0), re.I))
                held.append((d["thread"], d["at"], part, m.group(0), s.strip()[:150]))
print(f"{len(cont)} continue instructions; {len({(h[0], h[1]) for h in held})} would now be held for the user")
for h in held:
    print(" | ".join(h))
