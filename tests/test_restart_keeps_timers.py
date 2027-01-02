"""A restart loses nothing and replays nothing: what the board promised to do later is a dated entry in its state (not
a timer in the process), a steered message the agent's runner already took is not sent again, an intake run's
messages are not read twice, and threads that wait together are taken up a few at a time.

The last class restarts a real second board (its own port and data folder, no browser, local test agents): the process
is killed, as when the PC restarts, and started again, twice.
Run:  python -I tests\\test_restart_keeps_timers.py
"""
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-restart-"))
os.environ["BOARD_DATA"] = str(TMP / "unit")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
from restart_runner_cleanup import RestartJob

for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, intake, limits, runs, store
assert config.DATA == TMP / "unit", "tests must never touch the real data folder"


def stamp(ahead_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + ahead_s))


def thread(tid, **kw):
    return {"id": tid, "title": tid, "goal": "g", "cwd": str(TMP), "driver": "board", "status": "working", "run": "idle",
            "options": [], **kw}


def message(mid, tid, state, **kw):
    return {"id": mid, "thread": tid, "text": "do it", "at": stamp(-300), "state": state, **kw}


class DatedEntries(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []

    def test_the_promised_continue_is_taken_up_when_it_is_due_and_only_once(self):
        store.state["threads"]["T1"] = thread("T1", autoContinue={"due": stamp(-1), "msg": "m1", "n": 1})
        store.state["messages"].append(message("m1", "T1", "failed", brokeOff=True))
        with mock.patch.object(runs, "_enqueue") as enq:
            self.assertEqual(runs.auto_continue_due(), ["T1"])
            self.assertEqual(runs.auto_continue_due(), [])          # taken: not promised twice
        self.assertEqual(enq.call_count, 1)
        self.assertEqual(enq.call_args.kwargs, {"autoRetry": 1, "auto": True, "by_orch": True})
        self.assertNotIn("autoContinue", store.state["threads"]["T1"])

    def test_one_that_is_not_due_stays_in_the_state(self):
        store.state["threads"]["T1"] = thread("T1", autoContinue={"due": stamp(+600), "msg": "m1", "n": 1})
        with mock.patch.object(runs, "_enqueue") as enq:
            self.assertEqual(runs.auto_continue_due(), [])
        enq.assert_not_called()
        self.assertIn("autoContinue", store.state["threads"]["T1"])
        json.dumps(store.state)                                      # and it is plain data: a restart reads it

    def test_a_restart_keeps_the_line_that_says_the_board_will_continue(self):
        # (store.py's start-up clean-up rewrites that line only when no dated entry stands behind it)
        src = (HERE / "board" / "store.py").read_text(encoding="utf-8")
        self.assertIn('and not _t.get("autoContinue")', src)

    def test_a_thread_the_user_wrote_to_meanwhile_is_not_continued(self):
        store.state["threads"]["T1"] = thread("T1", autoContinue={"due": stamp(-1), "msg": "m1", "n": 1})
        store.state["messages"] += [message("m1", "T1", "failed", brokeOff=True), message("m2", "T1", "queued")]
        with mock.patch.object(runs, "_enqueue") as enq:
            runs.auto_continue_due()
        enq.assert_not_called()

    def test_many_that_come_due_together_are_taken_a_few_per_round(self):
        for i in range(7):
            tid = f"T{i}"
            store.state["threads"][tid] = thread(tid, autoContinue={"due": stamp(-5), "msg": f"m{i}", "n": 1})
            store.state["messages"].append(message(f"m{i}", tid, "failed", brokeOff=True))
        rounds = []
        with mock.patch.object(runs, "_enqueue"):
            while True:
                got = runs.auto_continue_due()
                if not got:
                    break
                rounds.append(len(got))
        self.assertEqual(rounds, [2, 2, 2, 1])

    def test_usage_limit_resumes_are_staggered_the_same_way(self):
        for i in range(5):
            tid = f"L{i}"
            store.state["threads"][tid] = thread(tid, limit={"until": stamp(-5), "when": "", "msg": f"l{i}", "what": "run", "at": stamp(-900)})
            store.state["messages"].append(message(f"l{i}", tid, "failed", limit="unknown time"))
        started = []
        with mock.patch.object(runs, "start_run", side_effect=lambda tid, m: started.append(tid)), \
                mock.patch.object(store, "save_and_push"):
            first = limits.resume_due()
            second = limits.resume_due()
        self.assertEqual((len(first), len(second)), (runs.RESUME_PER_ROUND, runs.RESUME_PER_ROUND))
        self.assertEqual(len(set(started)), 4, "no thread twice")


class SteeredMessages(unittest.TestCase):
    """What the start-up clean-up does with a message handed to a runner (store.py): decided by the runner's own mark."""
    def test_a_message_the_runner_took_is_never_sent_again(self):
        d = TMP / "steer-x"
        d.mkdir()
        (d / "s1.taken").write_text("{}", encoding="utf-8")        # taken: the agent has the text
        (d / "s2.json").write_text("{}", encoding="utf-8")         # never taken
        t = thread("T1", steerDir=str(d))
        self.assertTrue(store.steer_taken(t, "s1"))
        self.assertFalse(store.steer_taken(t, "s2"))
        self.assertFalse(store.steer_taken(t, "s3"))
        self.assertFalse(store.steer_taken(thread("T2"), "s1"), "a thread without a runner folder")

    def test_the_run_end_does_not_queue_a_taken_message_again(self):
        d = TMP / "steer-y"
        d.mkdir()
        (d / "s1.taken").write_text("{}", encoding="utf-8")
        store.state["threads"] = {"T1": thread("T1", steerDir=str(d), run="running")}
        store.state["messages"] = [message("s1", "T1", "steering"), message("s2", "T1", "steering"),
                                   message("w", "T1", "running", startedAt=stamp(-60))]
        lines = [{"type": "result", "is_error": False, "result": "done", "total_cost_usd": 0.1}]
        with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)), \
                mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"),                 mock.patch.object(runs, "start_run"):            # (no agent: what is queued next only waits)
            runs.read_run("T1", store.state["messages"][2], 0, TMP / "T1-w.jsonl")
        states = {m["id"]: m["state"] for m in store.state["messages"]}
        self.assertEqual((states["s1"], states["s2"]), ("steered", "queued"))
        self.assertTrue(store.state["messages"][0]["noReply"], "the user decides what comes of a reply that never came")


class IntakeRecovery(unittest.TestCase):
    def test_messages_an_intake_run_already_acted_on_are_not_read_twice(self):
        store.state["threads"] = {"ORCH": thread("ORCH", intakeLane={"cur": {"run": "r1", "msgs": ["a", "b"], "made": ["T9"]}})}
        store.state["messages"] = [message("a", "ORCH", "intake"), message("b", "ORCH", "intake"), message("c", "ORCH", "intake")]
        intake.recover_at_start()
        states = {m["id"]: m["state"] for m in store.state["messages"]}
        self.assertEqual((states["a"], states["b"]), ("answered", "answered"))
        self.assertIn("already made T9", store.state["messages"][0]["answer"])
        self.assertEqual(states["c"], "queued", "a message the run never took is read again")

    def test_without_threads_made_they_all_go_back_to_the_queue(self):
        store.state["threads"] = {"ORCH": thread("ORCH", intakeLane={"cur": {"run": "r1", "msgs": ["a"], "made": []}})}
        store.state["messages"] = [message("a", "ORCH", "intake")]
        intake.recover_at_start()
        self.assertEqual(store.state["messages"][0]["state"], "queued")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SecondBoard(unittest.TestCase):
    """A real board process on a data folder of its own, killed and started again. By default no agent program exists for it
    (BOARD_CLAUDE points nowhere), so a run it tries to start fails at once and leaves its mark in the state."""
    RETRY = "Orchestrator: the last run broke off"

    def setUp(self):
        self.data = pathlib.Path(tempfile.mkdtemp(prefix="board-second-", dir=TMP))
        self.data_root = self.data.resolve()
        # Exercise persisted timers and restart recovery, without the independent
        # needs-you watcher submitting new work for a stopped fixture run. With a
        # missing agent, that legitimate continue-stopped action can land after
        # the third start and look like replay. Its default behavior is covered
        # by test_routine_needs_you.py with a real stand-in agent.
        (self.data / "board-settings.json").write_text(
            json.dumps({"settle_routine": False}), encoding="utf-8")
        self.port = free_port()
        self.proc = None
        self.job = None
        self.runner_handles = []
        self.addCleanup(self.cleanup)
        if os.name == "nt":
            self.job = RestartJob()

    def start(self, **env_overrides):
        if self.proc and self.proc.poll() is None:
            raise RuntimeError("crash the previous fixture server before restarting")
        env = dict(os.environ, BOARD_PORT=str(self.port), BOARD_DATA=str(self.data), BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0",
                   BOARD_SETTINGS=str(self.data / "board-settings.json"), BOARD_AUTHORITY=str(self.data / "authority.md"),
                   BOARD_CLAUDE=str(self.data / "no-such-agent.exe"), BOARD_SESSION="x")
        env.update(env_overrides)
        with open(self.data / "out.log", "ab") as out:     # the board holds its own copy: this one closes now
            self.proc = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], cwd=str(HERE), env=env,
                                         stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                         creationflags=0x08000004 if self.job else 0)  # hidden + suspended until contained
        if self.job:
            self.job.start(self.proc)
        for _ in range(150):
            if self.proc.poll() is not None:
                self.fail("the second board stopped at start: " + (self.data / "out.log").read_text(encoding="utf-8", errors="replace")[-600:])
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.3).close()
                return
            except OSError:
                time.sleep(0.2)
        self.fail("the second board did not come up")

    def stop(self):
        if self.job:
            # Retain identity before the crash: dying children can leave job
            # accounting before their process objects finish releasing file I/O.
            # Do not wait for them or terminate the job until final cleanup.
            self.runner_handles.extend(self.job.process_handles())
        if self.proc:
            if self.proc.poll() is None:
                self.proc.kill()                   # as when the PC restarts: no goodbye, no save
            self.proc.wait(10)
            if os.name == "nt":
                self.proc._handle.Close()

    def cleanup(self):
        # This is final teardown only. stop() inside the scenario must not drain
        # runners, request a graceful shutdown, or save state before the next start.
        try:
            self.stop()
        finally:
            if self.job:
                try:
                    handles, self.runner_handles = self.runner_handles, []
                    self.job.drain(handles)
                    if not self.job.profile_released(self.data_root):
                        raise AssertionError(f"restart fixture still has a locked file: {self.data_root}")
                finally:
                    self.job.close()
                    self.job = None
        if self.data.resolve() != self.data_root or self.data_root.parent != TMP.resolve():
            raise ValueError("restart fixture cleanup must stay inside its own temporary root")
        shutil.rmtree(self.data_root)  # fail visibly if any handle or unexpected file remains

    def state(self):
        from board.db import SqliteBoardStore

        for _ in range(20):
            try:
                database = self.data / "board.db"
                if database.exists():
                    saved = SqliteBoardStore(database).read_state()
                    if saved is not None:
                        return saved
                return json.loads((self.data / "state.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.1)
        self.fail("state.json is not readable")

    def retries(self, tid=None):
        return [m for m in self.state()["messages"] if (m["text"].startswith(self.RETRY) or m.get("autoRetry"))
                and (tid is None or m["thread"] == tid)]

    def wait_for(self, check, secs, what):
        end = time.time() + secs
        while time.time() < end:
            got = check()
            if got:
                return got
            time.sleep(0.5)
        self.fail(f"not within {secs} s: {what}")

    def test_recovered_answer_releases_two_real_turns_in_order(self):
        from fixtures.continuity.stand_in import make_claude

        persist = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from board import store
store.state.clear()
store.state.update(json.loads(sys.argv[2]))
store.flush()
os._exit(0)
"""
        work = self.data / "work"
        work.mkdir()
        at = stamp(-600)
        threads = {}
        messages = []
        for tid, parent in (("T101", None), ("T102", "T101"), ("T103", "T102")):
            thread = {"id": tid, "title": tid, "goal": "step", "cwd": str(work), "driver": "board",
                      "engine": "claude", "run": "idle", "status": "waiting" if parent else "working"}
            threads[tid] = thread
            msg = {"id": "m" + tid, "thread": tid, "text": "Inspect " + tid, "at": at, "state": "pending"}
            messages.append(msg)
            if parent:
                thread["startWhen"] = {"conds": [{"thread": parent, "is": "answered"}], "set": at, "by": "orchestrator"}
            else:
                msg.update(state="running", startedAt=at, answer="Finished.")
        state = {"threads": threads, "messages": messages, "permissions": []}
        env = dict(os.environ, BOARD_DATA=str(self.data), BOARD_DOTENV="0")
        subprocess.run([sys.executable, "-I", "-c", persist, str(HERE), json.dumps(state)],
                       env=env, check=True, timeout=30)
        records = self.data / "provider"
        ctl = self.data / "control.json"
        ctl.write_text(json.dumps({"dir": str(records)}), encoding="utf-8")
        self.start(BOARD_CLAUDE=make_claude(self.data / "bin"), FAKE_CLAUDE_CTL=str(ctl), BOARD_FLEET_MODE="1")

        def finished():
            rows = {m["id"]: m for m in self.state()["messages"]}
            return rows if rows["mT103"]["state"] == "answered" else None

        rows = self.wait_for(finished, 60, "both dependent answers")
        for parent, child in (("T101", "T102"), ("T102", "T103")):
            self.assertIn(parent + " answers", rows["m" + child]["startedBecause"])
            self.assertLessEqual(rows["m" + parent]["answeredAt"], rows["m" + child]["startedAt"])
            self.assertTrue(rows["m" + child]["answer"])
        calls = [json.loads(line) for line in (records / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([call["text"].split("Inspect ")[-1][:4] for call in calls if call["kind"] == "run"],
                         ["T102", "T103"])

    def test_a_restart_loses_no_promise_and_replays_nothing(self):
        d = self.data / "steer"
        d.mkdir()
        (d / "taken1.taken").write_text("{}", encoding="utf-8")
        due = stamp(+14)                           # one value: the second start waits for this very moment, not for a new +14
        threads = {
            "T1": thread("T1", autoContinue={"due": due, "msg": "a1", "n": 1}, needs="the run broke off: the board continues it in 30 s (try 1 of 3)"),
            "T3": thread("T3", run="idle", status="need", steerDir=str(d), runnerEngine="claude", runner=True, hold={"why": "w", "by": "user", "stop": True, "at": stamp(-60)}),
        }
        for i in range(6):                         # six threads whose rest is over: they must not all go in one round
            threads[f"L{i}"] = thread(f"L{i}", limit={"until": stamp(-5), "when": "", "msg": f"l{i}", "what": "retry", "at": stamp(-900)})
        msgs = [message("a1", "T1", "failed", brokeOff=True, answer="the run ended without an answer."),
                message("taken1", "T3", "steering", text="first order"), message("lost1", "T3", "steering", text="second order")]
        msgs += [message(f"l{i}", f"L{i}", "failed", answer="it ended without an answer") for i in range(6)]
        (self.data / "state.json").write_text(json.dumps({"threads": threads, "messages": msgs, "permissions": []}), encoding="utf-8")

        # first start: the promise for T1 is not due and stands; the steered message the runner took is not queued again
        self.start()
        first = self.wait_for(lambda: len(self.retries()) >= 1 and self.retries(), 40, "the first rests are over")
        self.assertLessEqual(len(first), runs.RESUME_PER_ROUND, "six rests that end together are not all taken in one round")
        st = self.state()
        self.assertIn("autoContinue", st["threads"]["T1"], "its promise is in the state, and was not due yet")
        by_id = {m["id"]: m for m in st["messages"]}
        self.assertEqual(by_id["taken1"]["state"], "steered")
        self.assertEqual(by_id["lost1"]["state"], "queued")
        self.stop()                                                    # killed: the promise was never a timer to lose

        # second start, after the promise fell due: it is kept exactly once
        time.sleep(max(0, store.ts(due) - time.time()) + 1)
        self.start()
        self.wait_for(lambda: len(self.retries("T1")) >= 1
                      and (self.state()["threads"]["T1"].get("autoContinue") or {}).get("msg") != "a1", 40,
                      "T1's promised continue was kept")
        self.wait_for(lambda: all(any(m["text"].startswith(self.RETRY) for m in self.retries(f"L{i}")) for i in range(6)),
                      90, "every thread that rested went on")
        # let what is going settle, so that the kill does not cut a run off mid-start (that run is continued once, by design:
        # app.continue_cut_off, and it would show here as a message of the restart's own). On Windows a newly enqueued retry
        # sits briefly in "queued" while spawn() starts the runner, so wait for non-held queued messages and imminent
        # auto-continues to settle too before killing the process.
        def board_quiet():
            st = self.state()
            held = {tid for tid, t in st["threads"].items() if t.get("hold")}
            soon = stamp(+3)
            return (
                all("limit" not in st["threads"][f"L{i}"] for i in range(6))
                and all(t.get("run") != "running" for t in st["threads"].values())
                and not [m for m in st["messages"]
                         if m["state"] in ("queued", "running", "steering") and m["thread"] not in held]
                and all(not isinstance(t.get("autoContinue"), dict) or str(t["autoContinue"].get("due") or "") > soon
                        for t in st["threads"].values())
            )
        self.wait_for(board_quiet, 45, "the board is quiet")
        self.stop()

        # third start: nothing more is sent, nothing is sent twice
        before = {m["id"] for m in self.state()["messages"]}
        self.start()

        # the third start is watched until it is quiet: no message new for 4 s (at most 25 s, the old fixed wait)
        end, last, last_change = time.time() + 25, -1, time.time()
        while time.time() < end and time.time() - last_change < 4:
            n = len(self.state()["messages"])
            if n != last:
                last, last_change = n, time.time()
            time.sleep(0.25)
        after = self.state()["messages"]
        # (the agent program is missing, so the continues the second start made broke off too, and the board promised each
        # thread its next one: those fall due now and are kept once. Nothing else may come: no message sent a second time)
        # (the orchestrator's clock-driven review round, posted on ORCH at the top of a minute, is the board's schedule and
        # not something the restart sent: it falls inside this 25 s window one start in a few, so it is not counted)
        new = [m for m in after if m["id"] not in before
               and not (m["thread"] == "ORCH" and m.get("orch_kind") == "review-round")]
        self.assertEqual([m for m in new if not m.get("autoRetry")], [], "the restart sent nothing of its own")
        self.assertEqual(len({m["thread"] for m in new}), len(new), "a promised continue was kept twice")
        # (the same words may go again as the next try: the try's number tells them apart)
        seen = [(m["thread"], m["text"], m.get("autoRetry") or m.get("retryTry")) for m in after if m["thread"] != "ORCH"]
        self.assertEqual([x for x in seen if seen.count(x) > 1], [], "a message was sent twice")
        for i in range(6):
            self.assertEqual(len([m for m in self.retries(f"L{i}") if m["text"].startswith(self.RETRY)]), 1, f"L{i} was continued once")
        self.assertEqual(len([m for m in self.retries("T1") if m["id"] in before]), 1, "T1's promise was kept once")


if __name__ == "__main__":
    unittest.main()
