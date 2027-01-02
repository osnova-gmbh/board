"""A cloud run cut off by a hard board restart (a VPS reboot) comes back by itself. One process writes the state to
board.db and dies without any shutdown; a second process loads it from disk and runs what the board runs at start and
in its first rounds: the startup reconcile, the handoff scan, the restart continuation and the start_when round.
The cut-off cloud thread is reattached to its saved session, not left as a "stale handoff" for the user, and a thread
waiting for a prerequisite that is already done starts at once."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

BEFORE = r'''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from board import store
store.state.clear()
store.state.update(json.loads(sys.argv[2]))
store.flush()
os._exit(0)                      # power cut: no atexit, no shutdown flush, no stop of anything
'''

AFTER = r'''
import json, sys, time
sys.path.insert(0, sys.argv[1])
from board import app, rounds, runs, startwhen, store
started = []
runs.start_run = lambda tid, msg: started.append([tid, msg["text"], msg.get("attachSince")])
startwhen.PR_BACKGROUND = False
with store.lock:
    app.reconcile_startup_state(store.state, set())
continues = []
for _ in range(4):               # four review rounds pass before the continuation gets its slot
    with store.lock:
        rounds.reconcile_handoffs(time.time(), available_cloud=frozenset(), continues=continues)
continued = app.continue_cut_off()
due = startwhen.due()
ts = store.state["threads"]
print(json.dumps({"continues": [c["thread"] for c in continues], "continued": continued, "due": due,
                  "started": started,
                  "threads": {t: {k: v.get(k) for k in ("status", "needs", "cloudSid", "cutOff", "handoff", "startWhen")}
                              for t, v in ts.items()},
                  "queued": [{k: m.get(k) for k in ("thread", "state", "attachSince", "resumed")}
                             for m in store.state["messages"] if m.get("state") == "queued"]}))
'''


def stamp(delta_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + delta_s))


class CloudRunSurvivesARestart(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-restart-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        self.env.update(BOARD_DATA=str(self.tmp / "data"), BOARD_DOTENV="0", BOARD_POLICY="strict",
                        BOARD_RELAUNCH_GAP_S="0")

    def run_py(self, code, *args):
        out = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT), *args], env=self.env, cwd=self.tmp,
                             capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        return out.stdout

    def test_a_reboot_reattaches_the_cloud_run_and_starts_the_done_chain(self):
        began, long_ago = stamp(-7200), stamp(-3 * 3600)     # the server was down for two hours
        base = {"engine": "claude", "driver": "board", "cwd": str(self.tmp), "title": "step", "updated": long_ago}
        state = {
            "threads": {
                # a cloud run handed over by the orchestrator was going when the power went
                "TC": {**base, "id": "TC", "status": "working", "run": "running", "runId": "r1", "pid": 2 ** 30 + 7,
                       "cloud": True, "cloudProvider": "claude", "cloudSid": "session_saved01",
                       "handoff": {"item": "open the pull request"}},
                "TP": {**base, "id": "TP", "status": "done", "run": "idle"},           # a prerequisite, done
                "TW": {**base, "id": "TW", "status": "waiting", "run": "idle",
                       "startWhen": {"conds": [{"thread": "TP", "is": "done"}], "by": "orchestrator",
                                     "set": long_ago}},
            },
            "messages": [
                {"id": "mc", "thread": "TC", "text": "build it", "state": "running", "at": began, "startedAt": began},
                {"id": "mw", "thread": "TW", "text": "go on after TP", "state": "pending", "at": long_ago},
            ],
            "permissions": [],
        }
        self.run_py(BEFORE, json.dumps(state))
        after = json.loads(self.run_py(AFTER).strip().splitlines()[-1])
        tc = after["threads"]["TC"]
        self.assertNotIn("stale handoff", str(tc["needs"]), tc)
        self.assertEqual(after["continues"], [], "the handoff scan leaves a run the restart recovery brings back")
        self.assertEqual(after["continued"], ["TC"], after)
        self.assertEqual(tc["cloudSid"], "session_saved01", "the saved session is kept for the reattach")
        self.assertIsNone(tc["cutOff"], "the continuation took the restart marker")
        resumed = [q for q in after["queued"] if q["thread"] == "TC"] or [s for s in after["started"] if s[0] == "TC"]
        self.assertTrue(resumed, after)
        attach = resumed[0]["attachSince"] if isinstance(resumed[0], dict) else resumed[0][2]
        self.assertEqual(attach, began, "the runner looks at the session from the first run on")
        self.assertEqual(after["due"], ["TW"], "a wait whose prerequisite is already done starts at once")
        self.assertIsNone(after["threads"]["TW"]["startWhen"])


if __name__ == "__main__":
    unittest.main()
