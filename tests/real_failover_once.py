"""REAL failover check: a thread's Claude run ends at the usage limit (the notice comes from a fixture, so no Claude
account is spent), the board moves the thread to Codex by the user's order, and a real Codex run continues the same
message in the same folder and finishes the task. A test copy of the board (its own BOARD_DATA, a scratch git repo);
the live board is never touched. Costs one small Codex run.
Run:  python -I tests\\real_failover_once.py
"""
import shutil
import atexit
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-real-failover-"))
atexit.register(shutil.rmtree, TMP, True)        # the folder goes when the script ends
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from board import config, continuity, decider, runs, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

# no commit: Codex's sandbox keeps .git read-only (11 Dec: "cannot write .git/index.lock")
TASK = "Create a file named answer.txt in the current folder containing exactly the text 42, then report in one line."
FIXTURE = json.loads((HERE / "tests" / "fixtures" / "continuity" / "claude-limit.json").read_text(encoding="utf-8"))


def main() -> int:
    work = TMP / "work"
    work.mkdir()
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "test@example.invalid"],
                ["git", "config", "user.name", "test"], ["git", "commit", "-q", "--allow-empty", "-m", "start"]):
        subprocess.run(cmd, cwd=work, check=True)
    real_setting = config.setting
    cfg = {"enabled": True, "order": {"work": ["claude", "codex"]}, "wait_minutes": 0}
    # the board's own default Codex model (config.CODEX_MODEL) unless the check names another
    over = {"continuity": cfg, "codex_model": os.environ.get("BOARD_SPIKE_CODEX_MODEL", config.CODEX_MODEL)}
    config.setting = lambda name, default=None: over[name] if name in over else real_setting(name, default)
    # the decision after the answer: a fixed one that starts nothing more, so the check costs one Codex run
    decider.ENGINE = lambda prompt, cwd: ("DECISION: park\nREASON: the check ends here", {})
    decider.ENGINE_FALLBACK = None

    store.state.update({"threads": {}, "messages": [], "permissions": []})
    t = {"title": "answer file", "goal": TASK, "cwd": str(work), "engine": "claude", "ccid": "", "status": "working",
         "run": "running", "options": [], "mode": "auto", "effort": "low", "created": store.now(), "updated": store.now()}
    msg = {"id": "m1", "thread": "T1", "text": TASK, "at": store.now(), "state": "running", "startedAt": store.now()}
    store.state["threads"]["T1"] = t
    store.state["messages"].append(msg)

    # the Claude run: its result line is the fixture's notice; every later run is real
    real_tail, first = runs.tail, [True]

    def tail(path, pid):
        if first[0]:
            first[0] = False
            return iter([json.dumps({"type": "result", "result": FIXTURE["text"], "is_error": True})])
        return real_tail(path, pid)
    runs.tail = tail
    store.procs["T1"] = object()
    runs.read_run("T1", msg, 0, TMP / "claude.jsonl")
    print("after the limit:", t["engine"], "|", continuity.row_note(t), "|", msg["state"])
    if t["engine"] != "codex":
        print("FAIL: the thread did not move to codex")
        return 1
    end = time.time() + 900
    while time.time() < end and (msg.get("state") not in ("answered", "failed") or "T1" in store.procs):
        time.sleep(2)
    while time.time() < end and msg.get("summarizing"):
        time.sleep(1)
    answer = (msg.get("answer") or "").strip()
    print("codex state:", msg.get("state"), "| answer:", answer[:300].replace("\n", " / "))
    f = work / "answer.txt"
    try:             # the work folder is Python's own (OWNER RIGHTS only): agents.owner_access must have opened it
        text = f.read_text().strip() if f.is_file() else "(missing)"
    except PermissionError:
        text = "(unreadable to the board)"
    ok = msg.get("state") == "answered" and text == "42" and bool(t.get("codex_sid")) and t["engine"] == "codex"
    print("answer.txt:", text, "| codex session:", t.get("codex_sid"))
    print("failovers counted:", continuity.count(store.state))
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
