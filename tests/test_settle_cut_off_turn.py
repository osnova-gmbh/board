"""A run the start cut off is not continued twice (board/settle.py, board/runs.py).

Replays the real case: the board starts, marks a cloud thread's open run "the run ended while the board was down"
(store.CUT_OFF_ANSWER, thread cutOff), the decider's sweep looks at the thread, and seconds later the cloud answer of
that same run is collected (store.preserve_finished keeps the stopped record and answers a copy). The decider must not
classify the cut-off run as an ordinary stop, and a continue queued before the answer came in must not start.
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
         "from board import runs, settle, store\n" + textwrap.dedent(code)],
        cwd=ROOT, env=env, check=True, capture_output=True, text=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


SEED = """
store.state.setdefault("threads", {})
store.state.setdefault("messages", [])
store.state.setdefault("permissions", [])
t = {"id": "T1", "engine": "codex", "cloud": True, "status": "working", "run": "idle", "driver": "board",
     "cwd": ".", "cutOff": "m1"}
store.state["threads"]["T1"] = t
m1 = {"id": "m1", "thread": "T1", "state": "stopped", "text": "verify", "at": "2026-12-21T00:17:20Z",
      "startedAt": "2026-12-21T00:17:20Z", "answer": store.CUT_OFF_ANSWER, "answeredAt": "2026-12-22T00:59:46Z"}
store.state["messages"].append(m1)
"""


def test_the_decider_leaves_a_run_the_start_cut_off(tmp_path: Path) -> None:
    got = _run(tmp_path, SEED + """
cut = settle.classify("T1", t, store.state["messages"], store.state["permissions"])
t.pop("cutOff")                      # once the restart path or the observer let go of it, it is an ordinary stop
plain = settle.classify("T1", t, store.state["messages"], store.state["permissions"])
print(json.dumps({"cut": cut, "plain": plain}))
""")
    assert got["cut"] != "continue-stopped"
    assert got["plain"] == "continue-stopped"


def test_a_continue_queued_before_the_answer_came_in_does_not_start(tmp_path: Path) -> None:
    got = _run(tmp_path, SEED + """
t.pop("cutOff")
cont = {"id": "c1", "thread": "T1", "state": "queued", "text": "Continue where this thread stopped", "continues": "m1",
        "by_orch": True, "orch_kind": "continue", "settled": "continue-stopped"}
store.state["messages"].append(cont)
before = runs.stale_continue("T1", cont)
store.preserve_finished(m1)          # the cloud answer of the same run is collected into a copy, as on 22 Dec
m1.update(state="answered", answer="Decision: verified, all checks pass", answeredAt="2026-12-22T01:00:06Z")
after = runs.stale_continue("T1", cont)
runs._start_run("T1", cont)
print(json.dumps({"before": before, "after": after, "state": cont["state"]}))
""")
    assert got["before"] is False
    assert got["after"] is True
    assert got["state"] == "deleted"


def test_a_continue_with_no_answer_after_its_stop_still_starts_as_before(tmp_path: Path) -> None:
    got = _run(tmp_path, SEED + """
t.pop("cutOff")
cont = {"id": "c1", "thread": "T1", "state": "queued", "text": "Continue", "continues": "m1"}
plain = {"id": "c2", "thread": "T1", "state": "queued", "text": "user words"}
store.state["messages"] += [cont, plain]
print(json.dumps({"cont": runs.stale_continue("T1", cont), "plain": runs.stale_continue("T1", plain)}))
""")
    assert got == {"cont": False, "plain": False}
