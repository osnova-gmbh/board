"""The board's one launch queue for Claude cloud launches (cloud_runner.py, "queue"): when the cloud refuses a launch as
busy ("Too many tasks at once"), that launch and every later one wait in the shared launch file, oldest first, and only
one probe goes out at a time; a launch that gets through or a cloud turn that ends lets the next one go at once. No cap
on running sessions, a queued run waits (never fails), overflow to the other cloud still works, and a run started again
for the same thread keeps its place.

Real processes: cloud_runner.py against the stand-in Claude CLI (tests/fixtures/continuity/fake_claude.py, whose
"busy_creates" refuses the first N sessions made), and the board's own reader and watchdog (runs.read_run) on an
isolated BOARD_DATA. Run: python -I -m pytest tests/test_cloud_launch_queue.py -q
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

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-launch-queue-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import cloud, config, runs, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in

FAST = {"BOARD_CLOUD_SEND_RETRY_S": "0.2", "BOARD_CLOUD_START_POLL_S": "0.5", "BOARD_CLOUD_READY_POLL_S": "0.5",
        "BOARD_CLOUD_BUSY_WAIT_S": "3", "BOARD_CLOUD_WAIT_REPORT_S": "1", "BOARD_CLOUD_QUEUE_POLL_S": "0.3"}
OVERFLOW_TEXT = "the cloud refused the task: too many tasks at once (it goes to another cloud)"   # cloud_runner's


class Queue(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        self.claude = stand_in.make_claude(self.dir / "bin")
        self.ctl = self.dir / "ctl.json"
        self.launches = self.dir / "cloud-launches.json"
        self.control()

    def control(self, **extra):
        self.ctl.write_text(json.dumps({"dir": str(self.dir / "fake"), **extra}), encoding="utf-8")

    def runner(self, key, env=None, **cfg):
        """One cloud run for thread `key`, started as the board starts it; returns (process, its stdout file)."""
        conf = {"claude": str(self.claude), "name": f"board {key}: work", "repos": ["https://github.com/o/r"],
                "model": "m", "env_id": "e", "text": f"task of {key}", "poll": 1, "launch_file": str(self.launches),
                "queue_key": key, **cfg}
        path = self.dir / f"{key}.json"
        path.write_text(json.dumps(conf), encoding="utf-8")
        log = self.dir / f"{key}.out"
        out = open(log, "w", encoding="utf-8")
        self.addCleanup(out.close)
        p = subprocess.Popen([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(path)], stdout=out,
                             stderr=subprocess.DEVNULL,
                             env={**os.environ, "FAKE_CLAUDE_CTL": str(self.ctl), **FAST, **(env or {})})
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p, log

    @staticmethod
    def events(log):
        return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.startswith("{")]

    def creates(self):
        """The runs' session creations, in order: the thread each was for."""
        try:
            lines = (self.dir / "fake" / "calls.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        made = []
        for x in lines:
            e = json.loads(x)
            if e.get("action") == "create":
                made.append(json.loads(e["text"])["body"]["name"].split(":")[0].split()[-1])
        return made

    def create_times(self):
        """When each run's session creations went out: {thread: [epoch, ...]}."""
        out: dict[str, list[float]] = {}
        for x in (self.dir / "fake" / "calls.jsonl").read_text(encoding="utf-8").splitlines():
            e = json.loads(x)
            if e.get("action") == "create":
                out.setdefault(json.loads(e["text"])["body"]["name"].split(":")[0].split()[-1], []).append(e["at"])
        return out

    def queue(self):
        try:
            return json.loads(self.launches.read_text(encoding="utf-8")).get("queue") or {}
        except (OSError, ValueError):
            return {}

    def wait_for(self, what, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if what():
                return True
            time.sleep(0.2)
        return False

    def seed(self, queue, **state):
        self.launches.write_text(json.dumps({"queue": queue, **state}), encoding="utf-8")


class RefusalHoldsLaunches(Queue):
    def test_a_refusal_pauses_every_launch_one_probe_goes_and_its_start_resumes_them_all(self):
        probe_ready = self.dir / "probe-ready"
        others_ready = self.dir / "others-ready"
        self.addCleanup(others_ready.touch)
        self.addCleanup(probe_ready.touch)
        self.control(busy_creates=2, create_ready_files={"board A: work": str(probe_ready),
                                                       "board B: work": str(others_ready),
                                                       "board C: work": str(others_ready)})
        a, a_log = self.runner("A")
        self.assertTrue(self.wait_for(lambda: "A" in self.queue()), "the refused launch never went into the queue")
        b, b_log = self.runner("B")
        c, c_log = self.runner("C")
        self.assertTrue(self.wait_for(lambda: {"B", "C"} <= self.queue().keys()), "both later launches must wait")
        probe_ready.touch()
        # Both followers must create their sessions before either startup can
        # complete. Interpreter startup speed cannot change this ordering.
        self.assertTrue(self.wait_for(lambda: {"B", "C"} <= set(self.creates())), "the probe did not release both launches")
        for log in (b_log, c_log):
            self.assertNotIn('"type": "board.cloud"', log.read_text(encoding="utf-8"))
        others_ready.touch()
        for p in (a, b, c):
            p.wait(timeout=180)
        # B and C never launched while the cloud refused: A probed alone (twice refused, then through) ...
        made = self.creates()
        self.assertEqual(made[:3], ["A", "A", "A"])
        self.assertEqual(sorted(made[3:]), ["B", "C"])
        for log in (a_log, b_log, c_log):
            result = self.events(log)[-1]
            self.assertEqual(result["type"], "result")
            self.assertFalse(result["is_error"], result)
        for log in (b_log, c_log):
            evs = self.events(log)
            held = [e for e in evs if e["type"] == "board.waiting" and e.get("why") == "too many tasks"]
            self.assertTrue(held, "a later launch was not held in the queue")
            self.assertGreaterEqual(held[0]["queue"], 1)                 # with a launch ahead of it
            self.assertFalse([e for e in evs if e["type"] == "board.retry"])   # it never retried on its own
        self.assertEqual(self.queue(), {})                               # the queue ran empty: plain mode again

    def test_a_task_that_begins_anywhere_on_the_board_resumes_the_held_launches(self):
        self.control(busy_creates=1)
        slow = {"BOARD_CLOUD_BUSY_WAIT_S": "600"}             # the next probe only in ten minutes
        a, a_log = self.runner("A", slow)
        self.assertTrue(self.wait_for(lambda: "A" in self.queue()))
        b, b_log = self.runner("B", slow)
        self.assertTrue(self.wait_for(lambda: "B" in self.queue()))
        time.sleep(2)
        self.assertEqual(self.creates(), ["A"])                          # both held, no probe yet
        started = time.time()
        # a message into an existing session (no launch): the cloud accepts its task, so the board's launches resume
        s, _ = self.runner("S", slow, session="session_existing")
        s.wait(timeout=60)
        a.wait(timeout=60)
        b.wait(timeout=60)
        self.assertLess(time.time() - started, 120)                      # long before the ten-minute probe
        made = self.creates()
        self.assertEqual((made[0], sorted(made[1:])), ("A", ["A", "B"]))  # both held launches went at once
        for log in (a_log, b_log):
            self.assertFalse(self.events(log)[-1]["is_error"])
        self.assertEqual(self.queue(), {})


class FreedSlot(Queue):
    def test_a_turn_that_ends_while_paused_starts_exactly_the_oldest_held_launch(self):
        """While the board holds launches, a cloud turn that ends frees one slot: the oldest held launch goes on it, alone,
        and the younger one waits until that start is accepted (cloud_runner.py queue_leave, queue_wait's "free")."""
        slow = {"BOARD_CLOUD_BUSY_WAIT_S": "600"}             # no probe within this test: only the freed slot moves
        # a task already running in its session before any refusal (its start resumed nothing: nothing was held)
        s, s_log = self.runner("S", slow, session="session_existing", text="work FAKE-SLOW 30")
        self.assertTrue(self.wait_for(lambda: '"tick 1"' in s_log.read_text(encoding="utf-8")), "S's task never began")
        self.control(busy_creates=1)                       # now the cloud refuses the next session made
        a, a_log = self.runner("A", slow)
        self.assertTrue(self.wait_for(lambda: "A" in self.queue()))
        time.sleep(0.5)
        b, b_log = self.runner("B", slow)
        self.assertTrue(self.wait_for(lambda: "B" in self.queue()))
        self.assertIsNone(s.poll(), "S's turn ended before both launches were held")
        self.assertEqual(self.creates(), ["A"])                          # both held, no probe
        for p in (s, a, b):
            p.wait(timeout=120)
        # exactly the oldest went on the freed slot; the younger only after that start was accepted
        self.assertEqual(self.creates(), ["A", "A", "B"])
        at = self.create_times()
        s_end = s_log.stat().st_mtime
        self.assertGreaterEqual(at["A"][1], s_end - 2, at)              # A went when S's turn ended ...
        self.assertGreaterEqual(at["B"][0] - at["A"][1], 3, at)         # ... and B not with it (a start takes 4 s here)
        for log in (s_log, a_log, b_log):
            self.assertFalse(self.events(log)[-1]["is_error"], self.events(log)[-1])
        self.assertEqual(self.queue(), {})


class BurstRefusal(Queue):
    def test_launches_refused_together_count_as_one_refusal_for_the_probe_s_wait(self):
        # a live trial on 22 Dec: five launches refused in one burst counted as five refusals in a row, and the first
        # probe waited 16 times the first wait (with the real 60 s: the 600 s maximum after every burst)
        self.control(busy_creates=3)                       # the three launches below are refused together
        first = 16                                         # long next to what a loaded runner adds, which does not grow with the wait
        #                                                    (9.4 s were seen for 3, 17.6 s in the full Windows suite); a miscount is 4 x as long
        procs = [self.runner(k, {"BOARD_CLOUD_BUSY_WAIT_S": str(first)}) for k in ("A", "B", "C")]
        for p, _ in procs:
            p.wait(timeout=240)
        at = self.create_times()
        burst = sorted(t for k in at for t in at[k][:1])
        probe = min(t for k in at for t in at[k][1:])
        # the probe goes after one first wait (plus the runs' polling and their start), not after 4 x as long
        self.assertGreaterEqual(probe - burst[0], first - 1, at)
        self.assertLess(probe - burst[-1], 2.5 * first, at)
        for _, log in procs:
            self.assertFalse(self.events(log)[-1]["is_error"])
        self.assertEqual(self.queue(), {})


class NoCap(Queue):
    def test_launches_go_at_once_beyond_the_account_s_usual_25(self):
        procs = [self.runner(f"N{i}") for i in range(26)]
        for p, _ in procs:
            p.wait(timeout=300)
        self.assertEqual(len(self.creates()), 26)
        for _, log in procs:
            evs = self.events(log)
            self.assertFalse([e for e in evs if e["type"] == "board.waiting" and e.get("why") == "too many tasks"])
            self.assertFalse(evs[-1]["is_error"], evs[-1])
        self.assertEqual(self.queue(), {})


class Overflow(Queue):
    def test_a_thread_allowed_to_overflow_goes_to_the_other_cloud_while_launches_are_held(self):
        now = time.time()
        self.seed({"T9": {"since": now - 60, "seen": now + 3600, "out": True}}, refusals=1, probe_at=now + 3600)
        p, log = self.runner("T5", overflow=True)
        p.wait(timeout=60)
        result = self.events(log)[-1]
        self.assertTrue(result["is_error"])
        self.assertEqual(result["result"], OVERFLOW_TEXT)
        self.assertEqual(self.creates(), [])                             # no refused session added to the burst
        self.assertEqual(list(self.queue()), ["T9"])

    def test_a_refused_launch_with_overflow_still_ends_at_once_for_the_other_cloud(self):
        self.control(busy_creates=1)
        p, log = self.runner("T5", overflow=True)
        p.wait(timeout=60)
        self.assertEqual(self.events(log)[-1]["result"], OVERFLOW_TEXT)
        self.assertEqual(self.creates(), ["T5"])


class Restart(Queue):
    def test_a_run_started_again_for_its_thread_keeps_its_place_and_dead_entries_go(self):
        now = time.time()
        self.seed({"T5": {"since": now - 900, "seen": now - 5, "out": True},       # its run before the restart
                   "T7": {"since": now - 300, "seen": now + 3600, "out": False},   # another thread, still waiting
                   "T8": {"since": now - 2000, "seen": now - 5000, "out": True}},  # a run that died long ago
                  refusals=1, probe_at=now - 1)
        p, log = self.runner("T5")
        p.wait(timeout=90)
        self.assertFalse(self.events(log)[-1]["is_error"])
        self.assertEqual(self.creates(), ["T5"])                         # first in line again, ahead of T7
        self.assertEqual(list(self.queue()), ["T7"])                      # T5 launched, T8 dropped, T7 next

    def test_a_queue_file_from_an_older_board_is_read_as_no_queue(self):
        self.launches.write_text(json.dumps({"slots": {}, "limited": 0, "next": 0}), encoding="utf-8")
        p, log = self.runner("T5")
        p.wait(timeout=90)
        self.assertFalse(self.events(log)[-1]["is_error"])
        self.assertEqual(self.creates(), ["T5"])


class QueuedRunIsWaiting(unittest.TestCase):
    """The board's view: a held run stays a waiting, open run; the watchdog never takes it for a silent one."""

    def test_a_queued_thread_shows_waiting_is_never_closed_as_silent_and_then_runs(self):
        d = pathlib.Path(tempfile.mkdtemp(prefix="board-", dir=TMP))
        claude = stand_in.make_claude(d / "bin")
        ctl = d / "ctl.json"
        ctl.write_text(json.dumps({"dir": str(d / "fake")}), encoding="utf-8")
        config.DATA.mkdir(parents=True, exist_ok=True)
        launches = cloud.launch_file()
        now = time.time()
        # another thread's launch is out while the cloud refuses: this one is held behind it
        launches.write_text(json.dumps({"queue": {"T9": {"since": now - 60, "seen": now + 3600, "out": True}},
                                        "refusals": 3, "free": 0, "probe_at": now + 3600}), encoding="utf-8")
        self.addCleanup(launches.unlink, True)
        saved = (runs.STALL_QUIET, runs.WATCH_EVERY, runs.SLOT_MARGIN, runs.GIVE_UP)
        self.addCleanup(lambda: (setattr(runs, "STALL_QUIET", saved[0]), setattr(runs, "WATCH_EVERY", saved[1]),
                                 setattr(runs, "SLOT_MARGIN", saved[2]), setattr(runs, "GIVE_UP", saved[3])))
        runs.STALL_QUIET, runs.WATCH_EVERY, runs.SLOT_MARGIN, runs.GIVE_UP = 30, 0.2, 2, 10
        store.state["threads"], store.state["messages"] = {}, []
        t = {"id": "T5", "title": "report", "engine": "claude", "run": "running", "status": "working",
             "cwd": str(TMP), "cloud": True}
        store.state["threads"]["T5"] = t
        msg = {"id": "m1", "thread": "T5", "text": "write the report", "state": "running", "at": store.now(),
               "mergeAsked": True}
        store.state["messages"].append(msg)
        cfg = {**cloud.run_config("T5", t, "write the report"), "claude": str(claude), "session": "", "poll": 1,
               "skills_check": None, "overflow": False}
        self.assertEqual(cfg["queue_key"], "T5")
        (d / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        log = d / "T5.jsonl"
        log.write_text("", encoding="utf-8")
        out = open(log, "w", encoding="utf-8")
        self.addCleanup(out.close)
        p = subprocess.Popen([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(d / "run.json")], stdout=out,
                             stderr=subprocess.DEVNULL, env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), **FAST))
        threading.Thread(target=p.wait, daemon=True).start()
        self.addCleanup(lambda: p.poll() is None and p.kill())
        seen = {}

        def watch():
            # held for well over the watchdog's silence (30 s, longer than a loaded Windows runner needs to start the runner) and slot margin (2 s): it stays a running, waiting run
            time.sleep(45)
            with store.lock:
                seen.update(state=msg.get("state"), live=msg.get("live") or "", stalled=msg.get("stalled"))
            # the other launch got through: the queue lets this one go
            state = json.loads(launches.read_text(encoding="utf-8"))
            state["queue"].pop("T9")
            state["probe_at"] = time.time()
            launches.write_text(json.dumps(state), encoding="utf-8")
        w = threading.Thread(target=watch)
        w.start()
        with mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"):
            runs.read_run("T5", msg, p.pid, log)
        w.join()
        self.assertEqual(seen["state"], "running", seen)
        self.assertIsNone(seen["stalled"])
        self.assertIn("· waiting for a cloud slot: the cloud runs too many tasks at once (1 launch ahead)", seen["live"])
        self.assertNotIn("failed", seen["live"])
        self.assertNotIn("stalled", msg, msg.get("live"))
        self.assertEqual(msg["state"], "answered", msg.get("answer"))


class WaitingLines(unittest.TestCase):
    def test_the_queue_s_line_stays_when_the_launch_slot_s_line_follows(self):
        """A held launch's line ("waiting for a cloud slot") is kept when the spaced launch's own line ("waiting for a
        cloud launch slot until ...") comes after it: each wait replaces only a line of its own kind (a live trial on
        22 Dec lost the queue's line once the launch went)."""
        d = pathlib.Path(tempfile.mkdtemp(prefix="lines-", dir=TMP))
        now = time.time()
        script = ("import json\n"
                  "for ev in json.loads(open(__import__('sys').argv[1]).read()): print(json.dumps(ev), flush=True)\n")
        evs = [{"type": "board.run", "engine": "claude"},
               {"type": "board.waiting", "for": "launch", "until": now + 2, "why": "too many tasks", "queue": 2},
               {"type": "board.waiting", "for": "launch", "until": now + 3, "why": "too many tasks", "queue": 1},
               {"type": "board.waiting", "for": "launch", "until": now + 1, "why": "queue", "slot": "s", "file": ""},
               {"type": "board.waiting", "for": "launch", "until": now + 2, "why": "queue", "slot": "s", "file": ""},
               {"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0}]
        (d / "evs.json").write_text(json.dumps(evs), encoding="utf-8")
        store.state["threads"], store.state["messages"] = {}, []
        store.state["threads"]["T5"] = {"id": "T5", "title": "report", "engine": "claude", "run": "running",
                                        "status": "working", "cwd": str(TMP), "cloud": True}
        msg = {"id": "m1", "thread": "T5", "text": "go", "state": "running", "at": store.now(), "mergeAsked": True}
        store.state["messages"].append(msg)
        log = d / "T5.jsonl"
        with open(log, "w", encoding="utf-8") as out:
            p = subprocess.Popen([sys.executable, "-I", "-c", script, str(d / "evs.json")], stdout=out)
            p.wait(timeout=30)
        with mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"):
            runs.read_run("T5", msg, p.pid, log)
        lines = [x for x in (msg.get("live") or "").splitlines() if "waiting for a cloud" in x]
        self.assertEqual(len(lines), 2, msg.get("live"))
        self.assertEqual(lines[0], "· waiting for a cloud slot: the cloud runs too many tasks at once (1 launch ahead)")
        self.assertTrue(lines[1].startswith("· waiting for a cloud launch slot until "), lines)


if __name__ == "__main__":
    unittest.main()
