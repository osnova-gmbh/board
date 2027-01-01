"""A Claude cloud run waiting for its launch slot (the board spaces session creations, and a 429 backs every run off)
is waiting, not silent. 19 Dec 2026: runs queued up to 53 min for a slot wrote nothing but their first line, the
board closed them as silent after 15 quiet minutes and retried them, and every retry claimed one more slot.

Real processes: the runner (cloud_runner.py) against the stand-in Claude CLI (tests/fixtures/continuity/fake_claude.py)
and the board's own reader and watchdog (runs.read_run) on an isolated BOARD_DATA, with a launch file whose "next"
lies ahead. Run: python -I -m pytest tests/test_cloud_launch_wait.py -q
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-launch-wait-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import cloud, config, limits, runs, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in

LAUNCHES = config.DATA / "cloud-launches.json"
GAP = 0.25                             # cloud_runner.LAUNCH_GAP
# a run that hangs after saying it waits for a slot (a runner stuck, or one whose slot passed with no session)
HUNG = ("import json,sys,time\n"
        "print(json.dumps({'type':'board.run','engine':'claude'}),flush=True)\n"
        "print(json.dumps({'type':'board.waiting','for':'launch','until':float(sys.argv[1]),'why':'queue',"
        "'slot':sys.argv[2],'file':sys.argv[3]}),flush=True)\n"
        "time.sleep(600)\n")


class Base(unittest.TestCase):
    def setUp(self):
        config.DATA.mkdir(parents=True, exist_ok=True)
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        self.claude = stand_in.make_claude(self.dir / "bin")
        self.ctl = self.dir / "ctl.json"
        self.ctl.write_text(json.dumps({"dir": str(self.dir / "fake")}), encoding="utf-8")
        store.state["threads"], store.state["messages"] = {}, []
        saved = (runs.STALL_QUIET, runs.WATCH_EVERY, getattr(runs, "SLOT_MARGIN", None), runs.GIVE_UP)
        self.addCleanup(lambda: setattr(runs, "STALL_QUIET", saved[0]) or setattr(runs, "WATCH_EVERY", saved[1])
                        or setattr(runs, "SLOT_MARGIN", saved[2]) or setattr(runs, "GIVE_UP", saved[3]))
        runs.WATCH_EVERY, runs.GIVE_UP = 0.2, 10
        LAUNCHES.unlink(missing_ok=True)

    def thread(self):
        t = {"id": "T5", "title": "report", "engine": "claude", "run": "running", "status": "working",
             "cwd": str(TMP), "cloud": True}
        store.state["threads"]["T5"] = t
        msg = {"id": "m1", "thread": "T5", "text": "write the report", "state": "running", "at": store.now(),
               "mergeAsked": True}
        store.state["messages"].append(msg)
        return t, msg

    def spawn(self, argv, log):
        out = open(log, "w", encoding="utf-8")
        self.addCleanup(out.close)
        p = subprocess.Popen(argv, stdout=out, stderr=subprocess.DEVNULL,
                             env=dict(os.environ, FAKE_CLAUDE_CTL=str(self.ctl), BOARD_CLOUD_WAIT_REPORT_S="3"))
        threading.Thread(target=p.wait, daemon=True).start()     # reaped as soon as it ends, as the board's are
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def board_reads(self, msg, p, log):
        """The board reads the run's log and watches it, as it does every run, until the process is gone."""
        # the merge step, the summary and the next decision are not this test's (they would call GitHub or an engine)
        with mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"):
            runs.read_run("T5", msg, p.pid, log)

    def creates(self):
        try:
            lines = (self.dir / "fake" / "calls.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0
        return sum(1 for x in lines if json.loads(x).get("action") == "create")


class WaitingForTheLaunchSlot(Base):
    def test_a_run_waiting_for_its_slot_stays_open_then_starts_once_with_no_extra_launch(self):
        runs.STALL_QUIET, runs.SLOT_MARGIN = 25, 5       # longer than the runner's own quiet 20 s while its task fires
        t, msg = self.thread()
        slot = time.time() + 40                          # the queue (or a 429's backoff) holds launches for 40 s
        LAUNCHES.write_text(json.dumps({"next": slot}), encoding="utf-8")
        cfg = {**cloud.run_config("T5", t, "write the report"), "claude": str(self.claude), "session": "", "poll": 1,
               "skills_check": None}
        self.assertEqual(cfg["launch_file"], str(LAUNCHES))
        (self.dir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        log = self.dir / "T5-r1.jsonl"
        log.write_text("", encoding="utf-8")
        p = self.spawn([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(self.dir / "run.json")], log)
        started = time.time()
        self.board_reads(msg, p, log)
        events = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.startswith("{")]
        self.assertNotIn("stalled", msg, msg.get("live"))                  # never closed as silent while it waited
        self.assertEqual(msg["state"], "answered", msg.get("answer"))
        waits = [e for e in events if e["type"] == "board.waiting"]
        self.assertGreaterEqual(len(waits), 5, events[:5])                 # said while it waited, every few seconds
        self.assertAlmostEqual(waits[0]["until"], slot, delta=1)
        self.assertEqual(waits[0]["why"], "rate limit")
        self.assertGreaterEqual(time.time() - started, 40)
        cloud_at = next(e for e in events if e["type"] == "board.cloud")
        self.assertTrue(cloud_at["session"].startswith("session_"))
        self.assertIn("waiting for a cloud launch slot until " + time.strftime("%H:%M", time.localtime(slot)),
                      msg["live"])
        self.assertEqual(self.creates(), 1)                                # one launch, no retry stacked behind it
        state = json.loads(LAUNCHES.read_text(encoding="utf-8"))
        self.assertLessEqual(len(state["slots"]), 1)
        self.assertLessEqual(state["next"], slot + GAP + 1)
        self.assertIsNone(t.get("limit"))                                  # no retry queued

    def test_a_run_whose_task_has_not_fired_yet_is_waiting_not_silent(self):
        """After the create, the cloud runs the task at its run time; until the first look finds the session the
        runner had nothing to say (22 Dec: 20 s of quiet right after the launch slot, longer than a loaded Windows
        runner left before the board's silence clock closed the run). The runner now says it waits for the task."""
        # Shorter than the runner's first look for its session, yet longer than a loaded Windows runner needs to start the
        # runner's Python (the silence clock runs from the start, and it said nothing in that time): 3 s was missed.
        runs.STALL_QUIET, runs.SLOT_MARGIN = 20, 1
        t, msg = self.thread()
        cfg = {**cloud.run_config("T5", t, "write the report"), "claude": str(self.claude), "session": "", "poll": 1,
               "skills_check": None}
        (self.dir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        log = self.dir / "T5-r2.jsonl"
        log.write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, BOARD_CLOUD_START_POLL_S="30"):
            p = self.spawn([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(self.dir / "run.json")], log)
        made = time.time()
        self.board_reads(msg, p, log)
        events = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.startswith("{")]
        self.assertNotIn("stalled", msg, msg.get("live"))
        self.assertEqual(msg["state"], "answered", msg.get("answer"))
        starts = [e for e in events if e["type"] == "board.waiting" and e.get("why") == "task start"]
        self.assertTrue(starts, events[:8])
        # the task's own run time (a minute and a half after the create), not the moment of the look
        self.assertGreater(starts[0]["until"], made + 60, starts[0])
        self.assertIn("waiting for the cloud task to start until", msg["live"])
        self.assertEqual(self.creates(), 1)

    def test_a_run_whose_slot_passed_with_no_session_is_closed_as_silent_and_frees_its_slot(self):
        runs.STALL_QUIET, runs.SLOT_MARGIN = 2, 2
        for ago, bound in ((3600, 0), (-4, 4 + 2)):     # its slot long gone; its slot 4 s ahead, never followed
            with self.subTest(slot_in=-ago):
                self.setUp()
                runs.STALL_QUIET, runs.SLOT_MARGIN = 2, 2
                _t, msg = self.thread()
                at = time.time() - ago
                LAUNCHES.write_text(json.dumps({"slots": {"hung": at}, "limited": 0, "next": at + GAP}),
                                    encoding="utf-8")
                log = self.dir / "T5-hung.jsonl"
                p = self.spawn([sys.executable, "-I", "-c", HUNG, str(at), "hung", str(LAUNCHES)], log)
                started = time.time()
                self.board_reads(msg, p, log)
                took = time.time() - started
                self.assertEqual(msg.get("state"), "failed")
                self.assertIn("stalled", msg)                              # closed as silent, as before
                self.assertGreaterEqual(took, bound + runs.STALL_QUIET - 1)   # ... only once its slot and margin passed
                self.assertIsNotNone(p.poll())                             # its process is really gone
                state = json.loads(LAUNCHES.read_text(encoding="utf-8"))
                self.assertNotIn("hung", state.get("slots", {}))           # and its slot is no one's

    def test_a_run_stopped_while_it_waits_frees_its_slot_for_the_next(self):
        t, msg = self.thread()
        runs.STALL_QUIET, runs.SLOT_MARGIN = 600, 60
        now = time.time()
        # another run launches in 10 s; this one waits behind it, 40 s out
        LAUNCHES.write_text(json.dumps({"slots": {"other": now + 10}, "limited": 0, "next": now + 10 + GAP}),
                            encoding="utf-8")
        cfg = {**cloud.run_config("T5", t, "go"), "claude": str(self.claude), "session": "", "poll": 1, "skills_check": None}
        (self.dir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        log = self.dir / "T5-stop.jsonl"
        log.write_text("", encoding="utf-8")
        p = self.spawn([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(self.dir / "run.json")], log)
        reader = threading.Thread(target=self.board_reads, args=(msg, p, log))
        reader.start()
        deadline = time.time() + 60                                        # a loaded Windows xdist worker starts slowly
        while time.time() < deadline and "board.waiting" not in log.read_text(encoding="utf-8"):
            time.sleep(0.2)
        self.assertIn("board.waiting", log.read_text(encoding="utf-8"), "the run never reached its wait for a slot")
        self.assertEqual(len(json.loads(LAUNCHES.read_text(encoding="utf-8"))["slots"]), 2)   # its own claim and the other's
        runs.kill_tree(p)                                                  # the board's stop
        reader.join(60)
        self.assertFalse(reader.is_alive())
        state = json.loads(LAUNCHES.read_text(encoding="utf-8"))
        self.assertEqual(list(state["slots"]), ["other"])                  # only the other run's claim is left
        self.assertAlmostEqual(state["next"], now + 10 + GAP, delta=0.01)
        self.assertEqual(self.creates(), 0)


class RetryWaitsForTheQueue(Base):
    def test_a_silent_cloud_run_needing_a_session_retries_only_after_the_launch_queue(self):
        t, msg = self.thread()
        msg.update(state="failed", stalled=20)
        queue = time.time() + 3000                       # 50 min of launches ahead (or a long backoff)
        LAUNCHES.write_text(json.dumps({"slots": {"a": queue - GAP}, "limited": 0, "next": queue}),
                            encoding="utf-8")
        with store.lock:
            self.assertTrue(limits.retry_run("T5", t, msg, "it went silent and the board closed it"))
        self.assertGreaterEqual(t["limit"]["until"], time.strftime("%Y-%m-%dT%H:%M", time.gmtime(queue)))
        # a thread whose session exists needs no slot: the usual short wait
        t2 = dict(t, cloudSid="session_x", cloudModel=cloud.model(t), cloudSessionEnv=cloud.env_id(t))
        t2.pop("limit", None)
        store.state["threads"]["T5"] = t2
        msg.pop("retryTry", None)
        with store.lock:
            self.assertTrue(limits.retry_run("T5", t2, msg, "it went silent and the board closed it"))
        self.assertLess(t2["limit"]["until"], time.strftime("%Y-%m-%dT%H:%M", time.gmtime(queue - 600)))


if __name__ == "__main__":
    unittest.main()
