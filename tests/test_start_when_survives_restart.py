"""Waiting threads and their chains survive a hard board restart (a VPS reboot): one process writes the state to
board.db and dies without any shutdown; a second process loads it from disk, runs the startup reconcile and the
board's start_when round. An answer that came in just before the crash still meets "answers" waits, a date that
passed while the board was down starts its thread, and waits that can't hold yet keep waiting."""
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
import json, sys
sys.path.insert(0, sys.argv[1])
from board import app, runs, startwhen, store
started = []
runs.start_run = lambda tid, msg: started.append([tid, msg["text"]])   # the agent process itself is not the point
startwhen.PR_BACKGROUND = False
with store.lock:
    app.reconcile_startup_state(store.state, set())
first = startwhen.due()
second = startwhen.due()
threads = store.state["threads"]
print(json.dumps({"first": first, "second": second, "started": started,
                  "waiting": sorted(t for t, v in threads.items() if v.get("startWhen")),
                  "msgs": {m["id"]: {k: m.get(k) for k in ("state", "answeredAt", "startedBecause")}
                           for m in store.state["messages"]}}))
'''


def stamp(delta_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + delta_s))


class WaitingChainsSurviveARestart(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-startwhen-restart-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        self.env.update(BOARD_DATA=str(self.tmp / "data"), BOARD_DOTENV="0", BOARD_POLICY="strict")

    def run_py(self, code, *args):
        out = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT), *args], env=self.env, cwd=self.tmp,
                             capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        return out.stdout

    def test_a_reboot_keeps_every_wait_and_starts_the_ones_that_came_true(self):
        set_at, cwd = stamp(-600), str(self.tmp)
        base = {"engine": "claude", "driver": "board", "cwd": cwd, "title": "step", "updated": set_at}

        def waiter(tid, conds):
            return {**base, "id": tid, "status": "waiting", "run": "idle",
                    "startWhen": {"conds": conds, "by": "orchestrator", "set": set_at}}

        state = {
            "threads": {
                # A's run had written its answer when the power went: the message still said "running"
                "TA": {**base, "id": "TA", "status": "working", "run": "idle"},
                "TB": waiter("TB", [{"thread": "TA", "is": "answered"}]),        # the next step of A's chain
                "TC": waiter("TC", [{"thread": "TB", "is": "answered"}]),        # and the one after it: still waits
                "TD": waiter("TD", [{"at": stamp(-60)}]),                          # its time passed while the board was down
                "TE": waiter("TE", [{"at": stamp(86400)}]),                        # tomorrow: still waits
            },
            "messages": [
                {"id": "ma", "thread": "TA", "text": "do A", "state": "running", "at": set_at, "startedAt": set_at,
                 "answer": "A is finished."},
                *[{"id": f"m{t[1:].lower()}", "thread": t, "text": f"do {t[1:]}", "state": "pending", "at": set_at}
                  for t in ("TB", "TC", "TD", "TE")],
            ],
            "permissions": [],
        }
        self.run_py(BEFORE, json.dumps(state))
        after = json.loads(self.run_py(AFTER).strip().splitlines()[-1])
        self.assertEqual(after["msgs"]["ma"]["state"], "answered")
        self.assertTrue(after["msgs"]["ma"]["answeredAt"], "a recovered answer carries the time it was taken up")
        self.assertEqual(sorted(after["first"]), ["TB", "TD"], after)
        self.assertEqual(after["second"], [], "each waiting thread starts once")
        self.assertEqual(sorted(after["started"]), [["TB", "do B"], ["TD", "do D"]])
        self.assertEqual(after["waiting"], ["TC", "TE"], "waits that can't hold yet survive the reboot untouched")
        self.assertEqual(after["msgs"]["mc"]["state"], "pending")
        self.assertEqual(after["msgs"]["me"]["state"], "pending")
        self.assertIn("TA answers", after["msgs"]["mb"]["startedBecause"])


if __name__ == "__main__":
    unittest.main()
