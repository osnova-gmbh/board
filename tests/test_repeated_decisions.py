"""A decision whose inputs have not changed is not made (logged) again; a changed one is.

Real store in a throwaway BOARD_DATA: the board keeps a thread's question for the user many times over (every auto
message, every finished run), and logs it once until the thread asks something new.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

ROOT = Path(__file__).resolve().parents[1]


def _run(data: Path, code: str) -> dict:
    cfg = data / "settings.json"
    cfg.write_text(json.dumps({"local_runs_max": 1}), encoding="utf-8")
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_SETTINGS=str(cfg), BOARD_CANARY="0")
    out = subprocess.run(
        [sys.executable, "-I", "-c",
         "import json, sys; sys.path.insert(0, '.')\n"
         "from board import decisions, status, store, threads\n" + textwrap.dedent(code)],
        cwd=ROOT, env=env, check=True, capture_output=True, text=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


ASKING = """
store.state.setdefault("threads", {})
store.state.setdefault("messages", [])
m1 = {"id": "m1", "thread": "T1", "state": "done", "text": "go", "at": "2026-12-22T10:00:00Z",
      "answeredAt": "2026-12-22T10:05:00Z", "answer": "Which one?"}
store.state["messages"].append(m1)
store.state["threads"]["T1"] = {"id": "T1", "engine": "codex", "status": "need", "run": "idle", "driver": "board",
    "cwd": ".", "needs": "Which one?", "asked": "Which one?",
    "lastDecision": {"kind": "ask-user", "run": "m1", "at": "2026-12-22T10:06:00Z"}}

def kept():
    return [d for d in store.recent_decisions("T1", n=400) if d["decision"] == "ask-kept"]
"""


def test_a_kept_question_is_logged_once_however_often_it_is_kept(tmp_path: Path) -> None:
    got = _run(tmp_path, ASKING + """
assert status.asks_user("T1")
for i in range(60):
    assert threads.enqueue("T1", f"nudge {i}", auto=True) is None
first = len(kept())
# a changed state: the thread asks something new
store.state["threads"]["T1"]["lastDecision"] = {"kind": "ask-user", "run": "m1", "at": "2026-12-22T11:00:00Z"}
for i in range(60):
    threads.enqueue("T1", f"nudge again {i}", auto=True)
print(json.dumps({"first": first, "after": len(kept()),
                  "on_disk": sum(1 for ln in store.DECISIONS_LOG.read_text().splitlines() if '"ask-kept"' in ln)}))
""")
    assert got == {"first": 1, "after": 2, "on_disk": 2}


def test_a_finished_run_answered_by_a_kept_question_is_logged_once(tmp_path: Path) -> None:
    got = _run(tmp_path, ASKING + """
msg = store.state["messages"][0]
rets = {decisions.decide_next("T1", msg, {}) for _ in range(40)}
print(json.dumps({"rets": sorted(r or "" for r in rets), "kept": len(kept())}))
""")
    assert got == {"rets": ["asked"], "kept": 1}


def test_log_decision_once_logs_again_when_the_key_changes_or_the_quiet_time_is_over(tmp_path: Path) -> None:
    got = _run(tmp_path, """
def e(): return {"thread": "BOARD", "decision": "agent-refused", "source": "board", "message": "x"}
a = [store.log_decision_once(e(), "k1", quiet_s=3600.0) for _ in range(5)]
b = store.log_decision_once(e(), "k2", quiet_s=3600.0)
c = store.log_decision_once(e(), "k2", quiet_s=3600.0)
last = store.recent_decisions("BOARD", n=1)[0]
last["at"] = "2026-12-22T00:00:00Z"            # an hour and more ago
d = store.log_decision_once(e(), "k2", quiet_s=3600.0)
print(json.dumps({"a": a, "b": b, "c": c, "d": d, "n": len(store.recent_decisions("BOARD", n=400))}))
""")
    assert got == {"a": [True, False, False, False, False], "b": True, "c": False, "d": True, "n": 3}


def test_a_pr_recovery_sweep_that_did_the_same_again_is_logged_once(tmp_path: Path) -> None:
    got = _run(tmp_path, """
from board import watchdog
def report(queued): return {"checked": 3, "seeded": 0, "reconciled": 0, "pruned": 0, "trunkReconciled": 0,
                            "prReconciled": 0, "prQueued": queued}
same = [watchdog.log_pr_recovery(report(1), [], [], ["queued osnova-gmbh/x#7@aaaaaaaaaaaa"]) for _ in range(50)]
newhead = watchdog.log_pr_recovery(report(1), [], [], ["queued osnova-gmbh/x#7@bbbbbbbbbbbb"])
other = watchdog.log_pr_recovery(report(1), [], [], ["queued osnova-gmbh/x#8@aaaaaaaaaaaa"])
idle = watchdog.log_pr_recovery(report(0), [], [], [])
n = sum(1 for ln in store.DECISIONS_LOG.read_text().splitlines() if '"watchdog-pr-recovery"' in ln)
print(json.dumps({"same": same.count(True), "newhead": newhead, "other": other, "idle": idle, "logged": n}))
""")
    assert got == {"same": 1, "newhead": True, "other": True, "idle": False, "logged": 3}
