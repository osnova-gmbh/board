"""Cloud runs read their sessions through one shared broker: many reads go out in one helper run, each run gets its
own session's events and nothing else, a call the helper left out fails only the read it belonged to, and the broker
ends when idle, comes back for the next run and takes over the lock of one that died. Real runner processes, the real
broker process and the stand-in Claude CLI (tests/fixtures/continuity/fake_claude.py)."""
import datetime
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-shared-reads-"))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
sys.path.insert(0, str(HERE))
import cloud_runner
import fake_claude
import stand_in


def iso(at):
    return datetime.datetime.fromtimestamp(at, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def working_session(sid, now, done_in):
    """A session at work when the runner attaches (a board restart): its answer, naming the session, comes later."""
    return [[now - 60, "user", "do the task"], [now - 20, "assistant", f"Still going on {sid}."],
            [now + done_in, "assistant", f"DONE: {sid} finished"],
            [now + done_in + 0.5, "result", f"success is_error=false — DONE: {sid} finished"]]


class SharedReads(unittest.TestCase):
    def board(self, **ctl):
        """A board's data folder (the launch file's, so the runs share cloud-reads/ there) and the stand-in."""
        run = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        claude = stand_in.make_claude(run / "bin")
        (run / "fake").mkdir(parents=True)
        c = {"dir": str(run / "fake"), **ctl}
        (run / "ctl.json").write_text(json.dumps(c), encoding="utf-8")
        (run / "data").mkdir()
        return run, claude, c

    def start(self, run, claude, sid, now, env=None, since=70):
        cfg = {"claude": str(claude), "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": "Continue where you stopped.", "session": sid, "poll": 1, "attach_since": iso(now - since),
               "launch_file": str(run / "data" / "cloud-launches.json")}
        path = run / f"run-{sid}.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return subprocess.Popen([sys.executable, "-I", str(HERE / "cloud_runner.py"), str(path)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                env=dict(os.environ, FAKE_CLAUDE_CTL=str(run / "ctl.json"),
                                         BOARD_CLOUD_SEND_RETRY_S="0.2", **(env or {})))

    def finish(self, p):
        out, err = p.communicate(timeout=240)
        return [json.loads(x) for x in out.splitlines() if x.startswith("{")], out + err

    def helper_records(self, run):
        f = run / "fake" / "calls.jsonl"
        return [r for r in map(json.loads, f.read_text(encoding="utf-8").splitlines()) if r["kind"] == "cloud-helper"]

    def lock(self, run):
        return cloud_runner._read_json(str(run / "data" / "cloud-reads" / "broker.lock"))

    def wait_gone(self, run, pid, seconds=30):
        end = time.time() + seconds
        while time.time() < end:
            if self.lock(run) is None and not cloud_runner.pid_alive(pid):
                return True
            time.sleep(0.3)
        return False

    def test_five_runs_share_few_helper_runs_and_each_gets_only_its_own_session(self):
        run, claude, c = self.board()
        now = time.time()
        sids = [f"session_shared{k}" for k in range(5)]
        for k, sid in enumerate(sids):
            fake_claude.save_session(c, sid, {"events": working_session(sid, now, 15 + 2 * k)})
        procs = [self.start(run, claude, sid, now, {"BOARD_CLOUD_BATCH_WAIT_S": "1"}) for sid in sids]
        results = [self.finish(p) for p in procs]
        for sid, (events, raw) in zip(sids, results, strict=True):
            self.assertEqual(events[-1]["type"], "result", raw[-2000:])
            self.assertIn(f"DONE: {sid} finished", events[-1]["result"])
            said = " ".join(json.dumps(e) for e in events)
            for other in sids:
                if other != sid:
                    self.assertNotIn(other, said, "a run got another session's events")
            self.assertEqual([e for e in events if e.get("type") == "board.unread"], [], raw[-2000:])
            self.assertEqual([x for x in (run / "fake").glob(f"inbox-{sid}.jsonl")], [], "a working session got a message")
        reads = [r for r in self.helper_records(run) if r["action"] == "get_run_log"]
        launches = {r["batch"] for r in self.helper_records(run)}
        print(f"\nshared reads: {len(reads)} reads in {len(launches)} helper runs "
              f"(largest batch {max(r['size'] for r in reads)})")
        self.assertGreaterEqual(len(reads), 15)                 # every run read its session several times
        self.assertLessEqual(len(launches) * 3, len(reads))     # at least three reads per helper run on average
        self.assertGreater(max(r["size"] for r in reads), 2)
        # the run ledger counts each helper run once, at one of the runs it served
        calls = sum(1 for events, _ in results for e in events if e.get("type") == "board.call")
        self.assertEqual(calls, len(launches))
        for events, _ in results:
            ids = [e["callId"] for e in events if e.get("type") == "board.call"]
            ends = [e["callId"] for e in events if e.get("type") in ("board.call_end", "board.usage")]
            self.assertEqual(ids, ends)                         # every call it counts also ends in its ledger

    def test_a_call_the_helper_left_out_fails_only_its_own_read(self):
        run, claude, c = self.board(drop_read={"session": "session_dropB", "after": 1, "times": 1})
        now = time.time()
        for sid in ("session_dropA", "session_dropB"):
            fake_claude.save_session(c, sid, {"events": working_session(sid, now, 5)})
        procs = {sid: self.start(run, claude, sid, now, {"BOARD_CLOUD_BATCH_WAIT_S": "1.5"})
                 for sid in ("session_dropA", "session_dropB")}
        got = {sid: self.finish(p) for sid, p in procs.items()}
        self.assertEqual((run / "fake" / "drops.txt").read_text(), "1")
        a, b = got["session_dropA"][0], got["session_dropB"][0]
        self.assertEqual([e for e in a if e.get("type") == "board.unread"], [], got["session_dropA"][1][-2000:])
        unread = [e for e in b if e.get("type") == "board.unread"]
        self.assertEqual(len(unread), 1, got["session_dropB"][1][-2000:])
        self.assertIn("left this RemoteTrigger call out", unread[0]["said"])
        self.assertIn("DONE: session_dropA finished", a[-1]["result"])
        self.assertIn("DONE: session_dropB finished", b[-1]["result"])     # its usual retry read it after all
        dropped_batch = [r for r in self.helper_records(run) if r["action"] == "get_run_log" and r["size"] > 1]
        self.assertTrue(dropped_batch, "the two runs' reads never shared a helper run")

    def test_the_broker_ends_when_idle_and_the_next_run_starts_it_again(self):
        run, claude, c = self.board()
        env = {"BOARD_CLOUD_BROKER_IDLE_S": "4"}
        now = time.time()
        fake_claude.save_session(c, "session_idle1", {"events": working_session("session_idle1", now, 3)})
        events, raw = self.finish(self.start(run, claude, "session_idle1", now, env))
        self.assertIn("DONE: session_idle1 finished", events[-1]["result"], raw[-2000:])
        first = self.lock(run)
        self.assertIsNotNone(first, "no broker served the run")
        self.assertTrue(self.wait_gone(run, first["pid"]), "the idle broker never ended")
        now = time.time()
        fake_claude.save_session(c, "session_idle2", {"events": working_session("session_idle2", now, 3)})
        events, raw = self.finish(self.start(run, claude, "session_idle2", now, env))
        self.assertIn("DONE: session_idle2 finished", events[-1]["result"], raw[-2000:])
        second = self.lock(run)
        self.assertIsNotNone(second, "no broker served the next run")
        self.assertNotEqual(second["pid"], first["pid"])
        self.assertTrue(cloud_runner.pid_alive(second["pid"]))
        self.assertTrue(self.wait_gone(run, second["pid"]))

    def test_one_helper_run_reads_every_run_of_a_round(self):
        run, claude, c = self.board()
        now = time.time()
        sids = [f"session_round{k}" for k in range(6)]
        for sid in sids:
            fake_claude.save_session(c, sid, {"events": working_session(sid, now, 12)})
        procs = [self.start(run, claude, sid, now, {"BOARD_CLOUD_BATCH_WAIT_S": "2"}) for sid in sids]
        results = [self.finish(p) for p in procs]
        for sid, (events, raw) in zip(sids, results, strict=True):
            self.assertIn(f"DONE: {sid} finished", events[-1]["result"], raw[-2000:])
        batches: dict = {}
        for r in self.helper_records(run):
            if r["action"] == "get_run_log":
                batches.setdefault(r["batch"], set()).add(json.loads(r["text"] if "text" in r else "{}").get("session_id"))
        full = [b for b, got in batches.items() if set(sids) <= got]
        print(f"\none round: {len(batches)} helper runs, {len(full)} of them read all {len(sids)} sessions at once")
        self.assertTrue(full, f"no helper run read every run's session at once: {sorted(map(len, batches.values()))}")
        # the helper is asked for every call in one message, as parallel tool calls
        self.assertIn("one single message as parallel tool calls", cloud_runner.BATCH_ASK)

    def test_a_session_that_fails_or_ends_after_a_quiet_spell_is_noticed_in_the_next_round(self):
        run, claude, c = self.board()
        now = time.time()
        quiet = {   # no event of their own for 7 minutes, then the end comes 4 s after the runner attached
            "session_quietfail": [[now - 500, "user", "do the task"], [now - 420, "assistant", "Waiting on CI."],
                                  [now + 4, "result", "error_during_execution is_error=true — the sandbox died"]],
            "session_quietdone": [[now - 500, "user", "do the task"], [now - 420, "assistant", "Waiting on CI."],
                                  [now + 4, "assistant", "DONE: session_quietdone finished"],
                                  [now + 4.5, "result", "success is_error=false — DONE: session_quietdone finished"]],
        }
        for sid, events in quiet.items():
            fake_claude.save_session(c, sid, {"events": events})
        procs = {sid: self.start(run, claude, sid, now, since=600) for sid in quiet}
        got = {sid: self.finish(p) for sid, p in procs.items()}
        took = time.time() - now
        fail, done = got["session_quietfail"][0], got["session_quietdone"][0]
        self.assertEqual(fail[-1]["type"], "result", got["session_quietfail"][1][-2000:])
        self.assertTrue(fail[-1]["is_error"], fail[-1])
        self.assertFalse(done[-1]["is_error"], done[-1])
        self.assertIn("DONE: session_quietdone finished", done[-1]["result"])
        # poll is 1 s: both ends are seen within a round or two of their arrival, never a slower "quiet" pace later
        self.assertLess(took, 40, f"the ends were noticed only after {took:.0f} s")

    def test_runs_keep_working_when_the_broker_is_killed(self):
        run, claude, c = self.board()
        now = time.time()
        sids = [f"session_crash{k}" for k in range(3)]
        for sid in sids:
            fake_claude.save_session(c, sid, {"events": working_session(sid, now, 14)})
        procs = [self.start(run, claude, sid, now) for sid in sids]
        end = time.time() + 30
        first = None
        while time.time() < end and not first:
            first = self.lock(run)
            time.sleep(0.2)
        self.assertIsNotNone(first, "no broker started")
        time.sleep(3)                                  # the runs are mid-watch, reads in flight
        os.kill(int(first["pid"]), signal.SIGTERM)     # dies at once, its lock and claimed reads left behind
        later = None
        end = time.time() + 30
        while time.time() < end:                       # the waiting runs start a new broker, which takes the lock
            got = self.lock(run)
            if got and got["pid"] != first["pid"]:
                later = got
                break
            time.sleep(0.2)
        self.assertIsNotNone(later, "no new broker took over after the kill")
        results = [self.finish(p) for p in procs]
        for sid, (events, raw) in zip(sids, results, strict=True):
            self.assertEqual(events[-1]["type"], "result", raw[-2000:])
            self.assertIn(f"DONE: {sid} finished", events[-1]["result"])
        self.assertFalse(cloud_runner.pid_alive(first["pid"]))
        self.assertTrue(self.wait_gone(run, later["pid"]))

    def test_a_lock_left_by_a_dead_broker_is_taken_over(self):
        run, claude, c = self.board()
        dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True,
                              text=True, check=True)
        pid = int(dead.stdout)
        self.assertFalse(cloud_runner.pid_alive(pid))
        folder = run / "data" / "cloud-reads"
        folder.mkdir(parents=True)
        (folder / "broker.lock").write_text(json.dumps({"pid": pid, "beat": time.time()}), encoding="utf-8")
        now = time.time()
        fake_claude.save_session(c, "session_stale", {"events": working_session("session_stale", now, 3)})
        events, raw = self.finish(self.start(run, claude, "session_stale", now))
        self.assertIn("DONE: session_stale finished", events[-1]["result"], raw[-2000:])
        self.assertEqual([e for e in events if e.get("type") == "board.unread"], [], raw[-2000:])
        lock = self.lock(run)
        self.assertIsNotNone(lock)
        self.assertNotEqual(lock["pid"], pid)
        self.assertTrue(self.wait_gone(run, lock["pid"]))


if __name__ == "__main__":
    unittest.main()
