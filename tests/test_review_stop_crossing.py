"""A stop of a review thread and the save of its run's end can commit in either order. A run that ended without a
verdict is queued again on the next engine and restarted after the save; a stop between the two found no run and no
running message, was lost, and the review started again after it. Both orders now end the same: the review message
stopped, the review handed back once as broken off, nothing queued, no process.
Run:  python -I tests/test_review_stop_crossing.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-stop-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, continuity, decider, decisions, ownbranches, reviews, runs, store, summaries
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
CRASH = [json.dumps({"type": "system", "subtype": "init"})]      # a run that ended with no output: no verdict


class StopCrossesReviewSave(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"], store.state["accounts"] = {}, [], {}
        self.addCleanup(setattr, runs, "tail", runs.tail)
        self.restarts, self.handed = [], []
        real_start = runs.start_run
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.restarts.append((tid, msg))),
                                (decisions, "decide_next", lambda *a: None),
                                (summaries, "summarize", lambda msg: None),
                                (agents, "engine_missing", lambda e: "gone" if e in ("pi", "antigravity") else ""),
                                (ownbranches, "of", lambda tid: frozenset()),
                                (reviews, "deliver_review", lambda *a: self.handed.append(a)),
                                (continuity, "model_unavailable", lambda e, m="": "")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        self.real_start = real_start
        base = {"title": "x", "goal": "y", "cwd": str(TMP), "ccid": "", "status": "working", "run": "running", "options": []}
        store.state["threads"]["T1"] = {**base, "engine": "claude", "waitingReview": "T2"}
        store.state["threads"]["T2"] = {**base, "engine": "codex", "kind": "review", "reviewOf": "T1",
                                        "reviewKind": "quality", "model": "gpt-6-model", "effort": "high"}
        self.msg = {"id": "m0", "thread": "T2", "text": "Independent quality review of T1", "at": store.now(),
                    "state": "running", "startedAt": store.now(), "review": "quality"}
        store.state["messages"].append(self.msg)
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(self._reap, self.proc)
        store.procs["T2"] = self.proc
        self.addCleanup(store.procs.clear)

    @staticmethod
    def _reap(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    def run_ends(self):
        runs.tail = lambda path, pid: iter(CRASH)
        log = TMP / "T2-run.jsonl"
        log.write_text("\n".join(CRASH) + "\n", encoding="utf-8")
        store.state["threads"]["T2"]["log"] = str(log)
        runs.read_run("T2", self.msg, self.proc.pid, log)

    def outcome(self):
        rt = store.state["threads"]["T2"]
        return {"msg": self.msg["state"], "queued": [m["id"] for m in store.state["messages"] if m["thread"] == "T2" and m["state"] == "queued"],
                "running": "T2" in store.procs, "run": rt.get("run"), "reviewDone": rt.get("reviewDone"),
                "status": rt.get("status"), "handed": [(a[0], a[1], a[5]) for a in self.handed]}

    def expected(self):
        return {"msg": "stopped", "queued": [], "running": False, "run": "idle", "reviewDone": True, "status": "done",
                "handed": [("T1", "T2", True)]}

    def restart_what_was_queued(self):
        """The restart the run's end asked for, through the real start_run, after the stop."""
        for tid, msg in self.restarts:
            self.real_start(tid, msg)

    def test_stop_first_then_the_runs_end_is_saved(self):
        runs.stop_run("T2")
        self.proc.wait(timeout=10)
        self.run_ends()
        self.restart_what_was_queued()
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.outcome(), self.expected())

    def crash(self):
        self.proc.kill()                             # the engine's process ends by itself, without a verdict
        self.proc.wait(timeout=10)
        self.run_ends()

    def test_the_runs_end_is_saved_first_then_the_stop(self):
        self.crash()                              # queued again on the next engine, its restart not yet begun
        self.assertEqual(len(self.restarts), 1)
        self.assertEqual(self.msg["state"], "queued")
        runs.stop_run("T2")
        self.restart_what_was_queued()               # the restart comes after the stop: it must not start
        self.assertEqual(self.outcome(), self.expected())

    def test_a_stop_while_the_restart_spawns_ends_its_process_unregistered(self):
        self.crash()
        child = None
        real_spawn = runs.spawn

        def spawn(*args, **kw):
            nonlocal child
            child = real_spawn(*args, **kw)
            runs.stop_run("T2")                      # stop after spawn, before the launch registers the child
            return child
        self.addCleanup(setattr, runs, "spawn", real_spawn)
        runs.spawn = spawn
        runs.launch("T2", self.msg, [sys.executable, "-c", "import time; time.sleep(60)"], str(TMP))
        self.assertIsNotNone(child)
        self.assertIsNotNone(child.poll(), "the process of a stopped message was left running")
        self.assertEqual(self.outcome(), self.expected())


if __name__ == "__main__":
    unittest.main()
