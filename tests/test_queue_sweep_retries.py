"""The queue sweep never re-starts the same blocked thread forever.

18-19 Dec: four Codex cloud threads whose remote request was unresolved (needs = cloudturns.WAIT) got a
"queue-unstuck" decision about every 10 seconds each, ~1,400 lines an hour, without one run starting: the sweep
picked them, start_run was refused by the cloud guard, and nothing changed, so the next sweep picked them again.

Covered here, on a real board under its own BOARD_DATA, with the real start_run (no fake start):
- a cloud-blocked thread (a real guard in board.db) is not picked by the sweep at all, over many ticks;
- a start the board keeps refusing is tried SWEEP_TRIES times with a growing pause, then the message fails, the
  thread asks the user with one card, and only the first refusal and the give-up are logged;
- after a restart (a new process on the same data folder) nothing starts it again by itself.
Run:  python -I -m pytest tests/test_queue_sweep_retries.py -q
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-queue-sweep-retries-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import cloudturns, config, runs, status, store
assert config.DATA == TMP, "tests must never touch the real data folder"

OLD = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))


def decisions(tid: str) -> list[dict]:
    path = store.DECISIONS_LOG
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [r for r in rows if r.get("thread") == tid]


class QueueSweepRetries(unittest.TestCase):
    def setUp(self):
        self.saved = runs.SWEEP_AFTER
        runs.SWEEP_AFTER = 0.05
        store.state = {"threads": {}, "messages": [], "permissions": []}
        store.flush()
        store.procs.clear()
        config.LOGS.mkdir(parents=True, exist_ok=True)
        store.DECISIONS_LOG.unlink(missing_ok=True)

    def tearDown(self):
        runs.SWEEP_AFTER = self.saved
        store.procs.clear()

    def thread(self, tid: str, **kw) -> dict:
        store.state["threads"][tid] = {"id": tid, "title": "t", "cwd": str(TMP), "driver": "board", "engine": "codex",
                                       "status": "need", "needs": "", "run": "idle", "options": [], "updated": OLD, **kw}
        return store.state["threads"][tid]

    def message(self, tid: str, mid: str, **kw) -> dict:
        m = {"id": mid, "thread": tid, "text": f"message {mid}", "at": OLD, "state": "queued", **kw}
        store.state["messages"].append(m)
        return m

    def tick(self, n: int) -> None:
        for _ in range(n):
            runs.sweep_queue()
            time.sleep(0.06)

    def test_a_cloud_blocked_thread_is_never_picked_and_never_logged(self):
        tid = "T659"
        t = self.thread(tid, cloud=True, cloudProvider="codex")
        m = self.message(tid, "q1")
        path = cloudturns.guard(tid)
        cloudturns.claim({"thread": tid, "run": "r1", "message": "earlier", "request_guard": str(path), "session": "native"})
        self.assertTrue(cloudturns.has_guard(tid))
        self.tick(1)                                  # the first start meets the guard: the thread is cloud-blocked
        self.assertTrue(status.cloud_blocked(t), t["needs"])
        self.assertEqual(runs.stranded(), [])
        before = len(decisions(tid))
        self.tick(30)
        self.assertEqual(len(decisions(tid)), before, decisions(tid))
        self.assertEqual(m["state"], "queued")       # the request is kept: the cloud observer or the user decides
        self.assertNotIn(tid, store.procs)
        self.assertFalse([d for d in decisions(tid) if d["decision"] == "queue-unstuck"])

    def test_a_start_refused_every_time_hands_off_once_across_restart(self):
        tid = "T1074"
        t = self.thread(tid, engine="claude")
        # a delivery to a thread that is no longer in the cloud: the board's start refuses it without a change
        m = self.message(tid, "q1", deliveryId="d1")
        for _ in range(60):
            runs.sweep_queue()
            if m["state"] != "queued":
                break
            time.sleep(0.05)
        self.assertEqual(m["state"], "failed", m)
        self.assertEqual(m["sweepTries"], runs.SWEEP_TRIES)
        self.assertEqual((t["status"], t["run"]), ("need", "idle"))
        self.assertFalse(t["needs"])
        self.assertEqual(t["retry"]["exhausted"], "queue")
        self.assertEqual(t["retry"]["attempts"], runs.SWEEP_TRIES)
        self.assertEqual(t["handoff"]["msg"], "q1")
        kinds = [d["decision"] for d in decisions(tid)]
        self.assertEqual(kinds, ["queue-start-refused", "handoff", "queue-gave-up"])
        self.tick(10)
        self.assertEqual(len(decisions(tid)), 3)
        store.flush()
        # a restart: a new board process on the same data folder sweeps several times
        code = textwrap.dedent(f"""
            import json, sys, time
            sys.path.insert(0, {str(HERE)!r})
            from board import runs, store
            runs.SWEEP_AFTER = 0.05
            for _ in range(10):
                runs.sweep_queue(); time.sleep(0.06)
            t = store.state["threads"]["{tid}"]
            m = next(x for x in store.state["messages"] if x["id"] == "q1")
            pending = store.state["orchEvents"]["pending"]
            print(json.dumps([t["needs"], m["state"], sorted(store.procs),
                              sum(e["decision"] == "handoff" and e["thread"] == "{tid}" for e in pending)]))
        """)
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120,
                             env=dict(os.environ, BOARD_DATA=str(TMP)), cwd=str(HERE))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout.strip().splitlines()[-1]), ["", "failed", [], 1])
        self.assertEqual(len(decisions(tid)), 3, decisions(tid))

    def test_the_pause_between_refused_starts_grows(self):
        tid = "T968"
        self.thread(tid, engine="claude")
        m = self.message(tid, "q1", deliveryId="d1")
        runs.SWEEP_AFTER = 5
        runs.sweep_queue()
        self.assertEqual(m["sweepTries"], 1)
        first = m["sweepNext"] - time.time()
        self.assertGreater(first, 5)
        runs.sweep_queue()                            # inside the pause: not tried again
        self.assertEqual(m["sweepTries"], 1)
        m["sweepNext"] = 0
        runs.sweep_queue()
        self.assertEqual(m["sweepTries"], 2)
        self.assertGreater(m["sweepNext"] - time.time(), first)


if __name__ == "__main__":
    unittest.main()
