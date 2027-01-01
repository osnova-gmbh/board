"""Every way a run can end closes it, and the next queued message starts at once; nothing queued is ever stranded.

11 Dec: the orchestrator's run had a step the user refused on its card; after the refusal it went silent (its last
line: thinking, then nothing for 18 minutes) and stayed "running". Two messages the user sent meanwhile waited in its
queue the whole time, and nothing on the page said why. Only stopping the run by hand let them through. Six failed
runs from 9 Dec were still listed as if they were pending.

Covered here: a result, an error, the user's stop with "[Request interrupted by user]" after a refused card, a process
that is gone without an answer, a silent run (closed by the watchdog, with a note), a tool call (longer allowance), an
open card (no stall), an agent that lingers after its answer, a process that never ends, the runner's own bounded exit,
the queue sweeper, and retry and drop of failed runs.
Run:  python -I tests\\test_queue_delivery.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-queue-delivery-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, buttons, config, decisions, runs, store, summaries, web
assert config.DATA == TMP, "tests must never touch the real data folder"


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


def post(path, body, user=True):
    return _post(path, body, cookie=bool(user))


def assistant_tool(tid="toolu_1"):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": "Bash",
                                                          "input": {"command": "git push"}}]}}


def tool_result(text, tid="toolu_1"):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}}


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(runs, k) for k in ("start_run", "tail", "STALL_QUIET", "STALL_TOOL", "LINGER",
                                                     "GIVE_UP", "WATCH_EVERY", "SWEEP_AFTER", "pid_alive", "kill_tree")}
        self.saved_sum, self.saved_dec = summaries.summarize, decisions.decide_next
        self.saved_btn = buttons.match_decision_buttons
        self.started = []

        def fake_start(tid, m):
            self.started.append(m["id"])
            m["state"] = "running"
        runs.start_run = fake_start
        summaries.summarize = lambda m: None
        decisions.decide_next = lambda *a, **k: None
        buttons.match_decision_buttons = lambda tid: None
        store.state = {"threads": {}, "messages": [], "permissions": []}
        store.flush()  # a new scenario must not inherit the previous run's history
        store.procs.clear()
        config.LOGS.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(runs, k, v)
        summaries.summarize, decisions.decide_next = self.saved_sum, self.saved_dec
        buttons.match_decision_buttons = self.saved_btn
        store.procs.clear()
        runs.ABANDONED.clear()

    def thread(self, tid="ORCH", **kw):
        store.state["threads"][tid] = {"id": tid, "title": "t", "cwd": str(TMP), "driver": "board", "engine": "claude",
                                       "status": "working", "needs": "", "run": "running", "options": [], **kw}
        return store.state["threads"][tid]

    def message(self, mid, tid="ORCH", state="queued", **kw):
        m = {"id": mid, "thread": tid, "text": f"message {mid}", "at": store.now(), "state": state, **kw}
        store.state["messages"].append(m)
        return m

    def read(self, events, tid="ORCH", msg=None):
        """read_run over these log lines (the process counts as gone at their end)."""
        lines = [json.dumps(e) for e in events]
        runs.tail = lambda path, pid: iter(lines)
        store.procs[tid] = object()
        log = TMP / f"{tid}-x.jsonl"
        log.write_text("", encoding="utf-8")
        runs.read_run(tid, msg, 999_999, log)


class EveryEndClosesTheRun(Base):
    """However the run ends, the message is closed, the thread is idle and the next queued message starts."""

    def setUp(self):
        super().setUp()
        self.t = self.thread()
        self.run_msg = self.message("run", state="running")
        self.waiting = [self.message("q1"), self.message("q2")]

    def closed(self, state):
        self.assertEqual(self.run_msg["state"], state)
        self.assertEqual(self.t["run"], "idle")
        self.assertNotIn("ORCH", store.procs)
        self.assertEqual(self.started, ["q1"])            # the first waiting message starts at once, in order

    def test_a_result(self):
        self.read([{"type": "result", "subtype": "success", "result": "all done"}], msg=self.run_msg)
        self.closed("answered")

    def test_an_error_result(self):
        self.read([{"type": "result", "subtype": "error_during_execution", "is_error": True}], msg=self.run_msg)
        self.closed("answered")
        self.assertIn("ended with an error", self.run_msg["answer"])

    def test_process_gone_without_any_answer(self):
        self.read([assistant_tool()], msg=self.run_msg)
        self.closed("failed")

    def test_refused_card_then_stop_with_request_interrupted(self):
        """The shape of the 11 Dec run: a refused step, silence, the user's stop, Claude's interrupt lines."""
        self.run_msg["state"] = "stopped"                   # what stop_run sets before the runner interrupts
        self.read([assistant_tool(), tool_result("The user said no to this step on its card (rewriting shared history)."),
                   {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 50},
                   {"type": "control_response", "response": {"subtype": "success", "request_id": "board-stop-1"}},
                   {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]}},
                   {"type": "result", "subtype": "error_during_execution", "is_error": True},
                   {"type": "board.finished", "stopped": True}], msg=self.run_msg)
        self.closed("stopped")

    def test_a_steered_message_that_came_too_late_goes_next(self):
        sm = self.message("late", state="steering")
        self.read([{"type": "board.steered", "id": "late", "ok": False, "error": "the turn had ended"},
                   {"type": "result", "subtype": "success", "result": "done"}], msg=self.run_msg)
        self.assertEqual(sm["state"], "queued")
        self.assertEqual(self.started, ["q1"])


class Watchdog(Base):
    """watch_run on a fake clock: the log's growth is the run's sign of life."""

    def setUp(self):
        super().setUp()
        self.t = self.thread()
        self.msg = self.message("run", state="running")
        self.log = TMP / "watch.jsonl"
        self.log.write_text("{}\n", encoding="utf-8")
        os.utime(self.log, None)
        runs.STALL_QUIET, runs.STALL_TOOL, runs.LINGER, runs.WATCH_EVERY = 600, 3600, 120, 60
        self.clock = [1000.0]
        self.ended = []
        self.saved_end = runs._end_process
        runs._end_process = lambda tid, pid, why: self.ended.append(why)
        self.addCleanup(setattr, runs, "_end_process", self.saved_end)

    def watch(self, act, steps, grow_at=()):
        n = [0]

        def sleep(s):
            self.clock[0] += s
            n[0] += 1
            if n[0] in grow_at:
                with open(self.log, "a", encoding="utf-8") as f:
                    event = {"type": "assistant", "message": {"content": []}}
                    f.write(json.dumps(event) + "\n")
                    act.see(event)
            if n[0] > steps:
                act.done = True
        return runs.watch_run("ORCH", self.msg, 1, self.log, act, now=lambda: self.clock[0], sleep=sleep)

    def test_a_review_can_read_for_twice_the_quiet_window(self):
        self.msg["review"] = "quality"
        self.assertEqual(self.watch(runs.RunActivity(), 25), "stalled")
        self.assertEqual(self.msg["stalled"], 20)

    def reattached(self, act, steps, **stamps):
        """watch_run for a run found alive after a restart: the message's start time is two hours old."""
        self.msg.pop("providerAt", None)
        self.msg.update(startedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7200)), **stamps)
        n = [0]

        def sleep(s):
            self.clock[0] += s
            n[0] += 1
            if n[0] > steps:
                act.done = True
        return runs.watch_run("ORCH", self.msg, 1, self.log, act, now=lambda: self.clock[0], sleep=sleep, resume=True)

    def test_a_reattached_run_with_a_missing_or_empty_last_output_time_gets_a_fresh_silence_window(self):
        for stamps in ({}, {"providerAt": ""}, {"providerAt": None}):
            with self.subTest(stamps=stamps):
                self.msg["state"], self.msg.pop("stalled", None), self.msg.pop("live", None)
                self.ended.clear()
                self.clock[0] = 1000.0
                self.assertEqual(self.reattached(runs.RunActivity(), 8, **stamps), "")        # 9 quiet minutes: no timeout
                self.assertEqual(self.ended, [])
                self.assertNotIn("stalled", self.msg)
                self.msg["state"] = "running"
                self.clock[0] = 1000.0
                self.assertEqual(self.reattached(runs.RunActivity(), 20, **stamps), "stalled")   # real silence still ends it
                self.assertEqual(self.msg["stalled"], 10)

    def test_a_reattached_run_whose_saved_last_output_is_old_is_still_closed_at_once(self):
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
        self.assertEqual(self.reattached(runs.RunActivity(), 3, providerAt=old), "stalled")
        self.assertGreaterEqual(self.msg["stalled"], 60)

    def test_a_silent_run_is_closed_with_a_visible_note(self):
        act = runs.RunActivity()
        self.assertEqual(self.watch(act, 20), "stalled")
        self.assertEqual(self.ended, ["stalled"])
        self.assertEqual(self.msg["stalled"], 10)
        self.assertIn("no output for 10 min", self.msg["live"])

    def test_output_keeps_it_alive(self):
        act = runs.RunActivity()
        self.assertEqual(self.watch(act, 30, grow_at=range(1, 40, 5)), "")
        self.assertEqual(self.ended, [])
        self.assertTrue(self.t.get("lastOutputAt"))

    def test_an_open_tool_call_gets_the_longer_allowance(self):
        act = runs.RunActivity()
        act.see(assistant_tool())
        self.assertEqual(self.watch(act, 30), "")         # 30 min inside a tool call: still fine
        act2 = runs.RunActivity()
        act2.see(assistant_tool())
        self.assertEqual(self.watch(act2, 80), "stalled")  # past STALL_TOOL
        self.assertIn("inside a tool call", self.msg["live"])

    def test_an_opaque_remote_turn_can_wait_without_fake_progress_but_still_has_a_deadline(self):
        act = runs.RunActivity()
        act.see({"type": "board.remote-request", "pending": True})
        self.assertEqual(self.watch(act, 30), "")
        self.assertFalse(self.t.get("lastOutputAt"))       # no fabricated heartbeat or claim of progress
        act.done = False
        self.assertEqual(self.watch(act, 80), "stalled")
        self.assertIn("waiting for a remote reply", self.msg["live"])

    def test_a_tool_result_closes_the_tool_call(self):
        act = runs.RunActivity()
        act.see(assistant_tool())
        act.see(tool_result("no"))
        self.assertEqual(act.tools, set())

    def test_an_open_card_is_the_users_silence(self):
        store.state["permissions"].append({"id": "c1", "thread": "ORCH", "state": "waiting"})
        act = runs.RunActivity()
        self.assertEqual(self.watch(act, 40), "")
        self.assertEqual(self.ended, [])

    def test_a_stopped_run_is_left_to_its_own_path(self):
        self.msg["state"] = "stopped"
        self.assertEqual(self.watch(runs.RunActivity(), 40), "")

    def test_an_agent_that_lingers_after_its_answer_is_ended(self):
        act = runs.RunActivity()
        act.see({"type": "board.finished"})
        act.finished_at = self.clock[0]
        self.assertEqual(self.watch(act, 5, grow_at=range(1, 10)), "lingered")
        self.assertNotIn("stalled", self.msg)                # its answer counts: not a stall


class SleepingPC(Watchdog):
    """The PC slept while a run went on: that time is nobody's silence."""

    def watch_with_sleep(self, act, steps, nap_at, nap, grow_at=()):
        n = [0]

        def sleep(s):
            self.clock[0] += s + (nap if n[0] + 1 == nap_at else 0)
            n[0] += 1
            if n[0] in grow_at:
                with open(self.log, "a", encoding="utf-8") as f:
                    event = {"type": "assistant", "message": {"content": []}}
                    f.write(json.dumps(event) + "\n")
                    act.see(event)
            if n[0] > steps:
                act.done = True
        return runs.watch_run("ORCH", self.msg, 1, self.log, act, now=lambda: self.clock[0], sleep=sleep)

    def test_a_sleep_gap_does_not_stall_a_run(self):
        act = runs.RunActivity()
        # 2 quiet minutes, 39 min asleep, then 5 more quiet minutes: 7 awake minutes, under STALL_QUIET (10)
        self.assertEqual(self.watch_with_sleep(act, 7, nap_at=3, nap=39 * 60), "")
        self.assertEqual(self.ended, [])
        self.assertNotIn("stalled", self.msg)
        self.assertNotIn("no output", self.msg.get("live") or "")

    def test_after_a_sleep_its_silence_clock_goes_on_from_where_it_was(self):
        act = runs.RunActivity()
        self.assertEqual(self.watch_with_sleep(act, 30, nap_at=3, nap=39 * 60), "stalled")
        self.assertEqual(self.msg["stalled"], 10)          # the awake minutes only, never the 39 asleep

    def test_a_late_step_is_not_sleep(self):
        self.assertEqual(runs.slept_through(0.0, 60.0 + 30, every=60), (0.0, 90.0))
        self.assertEqual(runs.slept_through(0.0, 60.0 + 39 * 60, every=60), (39 * 60, 60.0 + 39 * 60))

    def test_lingering_does_not_count_the_sleep_either(self):
        act = runs.RunActivity()
        act.see({"type": "board.finished"})
        act.finished_at = self.clock[0]
        # asleep right after its answer: 1 awake minute, under LINGER (2), then it goes away by itself
        self.assertEqual(self.watch_with_sleep(act, 1, nap_at=1, nap=30 * 60, grow_at=range(1, 10)), "")


class UngatedCodexExec(Watchdog):
    """A plain `codex exec` run has the board's command check as Codex's own hook; if Codex never loaded it, nothing
    looks at the commands of the run. The check touches a file at every call: a command that started without it is closed."""

    def exec_run(self, touched, command=True, gate=True):
        marker = TMP / "codex-gate-alive"
        marker.unlink(missing_ok=True)
        act = runs.RunActivity()
        act.gate_file = str(marker) if gate else None
        if command:
            act.see({"type": "item.started", "item": {"type": "command_execution", "id": "i1", "command": "ls"}})
            if gate:
                self.assertTrue(act.command_at)
                act.command_at = self.clock[0] - 100                 # the command started 100 s ago
        if touched:
            marker.write_text("1", encoding="utf-8")
        return act

    def test_a_command_without_the_checks_sign_of_life_closes_the_run(self):
        act = self.exec_run(touched=False)
        self.assertEqual(self.watch(act, 5, grow_at=range(1, 6)), "ungated")
        self.assertEqual(self.ended, ["ungated"])
        self.assertTrue(self.msg["ungated"])
        self.assertIn("command check did not run", self.msg["live"])

    def test_a_check_that_ran_lets_the_run_go_on(self):
        self.assertEqual(self.watch(self.exec_run(touched=True), 5, grow_at=range(1, 6)), "")
        self.assertEqual(self.ended, [])

    def test_nothing_is_closed_before_a_command_starts_or_for_a_run_without_the_check(self):
        self.assertEqual(self.watch(self.exec_run(touched=False, command=False), 5, grow_at=range(1, 6)), "")
        self.assertEqual(self.watch(self.exec_run(touched=False, gate=False), 5, grow_at=range(1, 6)), "")
        self.assertEqual(self.ended, [])

    def test_a_command_that_just_started_gets_its_time(self):
        act = self.exec_run(touched=False)
        act.command_at = self.clock[0]                         # started now: GATE_WAIT (20 s) is not over at the first step
        runs.WATCH_EVERY = 5
        self.assertEqual(self.watch(act, 2, grow_at=range(1, 4)), "")
        self.assertEqual(self.ended, [])

    def test_only_a_run_started_with_the_check_is_watched(self):
        run = TMP / "runs" / "ORCH-x"
        run.mkdir(parents=True, exist_ok=True)
        log = TMP / "ORCH-x.jsonl"
        self.assertEqual(runs.gate_file_of("ORCH", log), "")                   # no sign that it was started with it
        (run / agents.CODEX_EXPECTED).write_text("1", encoding="utf-8")
        self.assertEqual(pathlib.Path(runs.gate_file_of("ORCH", log)), run / agents.CODEX_ALIVE)
        self.t["runner"] = True                                                # the steerable runner watches its own
        self.assertEqual(runs.gate_file_of("ORCH", log), "")

    def test_a_steerable_run_the_runner_stopped_is_said_the_same_way_and_not_continued(self):
        runner_said = "the board's command check did not run for a command of this run, so the run was stopped"
        self.read([{"type": "item.started", "item": {"type": "command_execution", "id": "i1", "command": "ls"}},
                   {"type": "turn.failed", "error": runner_said}], msg=self.msg)
        self.assertTrue(self.msg["ungated"])
        self.assertEqual(self.msg["state"], "failed")
        self.assertIn("command check did not run", self.msg["answer"])
        self.assertIn("command check did not run", self.t["needs"])
        self.assertEqual(self.started, [])                    # not continued by itself

    def test_another_failed_turn_is_not_taken_for_it(self):
        self.read([{"type": "turn.failed", "error": "something else broke"}], msg=self.msg)
        self.assertNotIn("ungated", self.msg)

    def test_the_board_names_the_run_in_the_thread_and_does_not_continue_it_by_itself(self):
        self.msg["ungated"] = True
        self.read([{"type": "item.started", "item": {"type": "command_execution", "id": "i1", "command": "ls"}}],
                  msg=self.msg)
        self.assertEqual(self.msg["state"], "failed")
        self.assertIn("command check did not run", self.msg["answer"])
        self.assertIn("command check did not run", self.t["needs"])
        self.assertEqual(self.started, [])                    # nothing was started by itself afterwards


LIMIT_SAID = "You've hit your weekly limit · resets 11am (Europe/Berlin)"


class CloudReadAtTheLimit(Watchdog):
    """12 Dec, 00:57Z: the relay of six cloud runs could not read their sessions on the account's usage limit, and the
    board closed them after 15 quiet minutes. A limit is waited for until its reset; a real silence still closes."""

    def run_with(self, act, steps, lines_at, wall0):
        """watch_run with the runner's lines appended (and seen) at the given steps; wall time moves with the clock."""
        n = [0]

        def sleep(s):
            self.clock[0] += s
            n[0] += 1
            for ev in lines_at.get(n[0], []):
                with open(self.log, "a", encoding="utf-8") as f:
                    f.write(json.dumps(ev) + "\n")
                act.see(ev)
            if n[0] > steps:
                act.done = True
        return runs.watch_run("ORCH", self.msg, 1, self.log, act, now=lambda: self.clock[0], sleep=sleep,
                              wall=lambda: wall0 + self.clock[0] - 1000.0)

    def unread(self, at, said=LIMIT_SAID):
        return {"type": "board.unread", "session": "session_1", "at": at, "said": said}

    def test_relay_calls_and_usage_never_extend_silence_or_cancel_a_wait(self):
        act = runs.RunActivity()
        wall = time.time()
        lines = {k: [{"type": "board.call"}, {"type": "board.usage"}, {"type": "board.call_end"},
                     {"type": "assistant", "board_note": True}, {"type": "turn.completed", "source": "board-usage"}] for k in range(1, 25)}
        self.assertEqual(self.run_with(act, 24, lines, wall), "stalled")
        self.assertEqual(self.msg["stalled"], 10)
        self.assertNotIn("lastOutputAt", self.t)
        act.see(self.unread(wall, "You've hit your limit · resets in 3h"))
        for event in lines[1]:
            act.see(event)
        self.assertGreater(act.limit_until, wall)

    def test_a_read_failing_on_the_limit_keeps_the_run_open_and_it_goes_on_after_the_reset(self):
        wall0 = time.time()
        act = runs.RunActivity()
        said = "You've hit your weekly limit · resets in 2h"           # a reset 2 hours from the failed read
        fails = {k: [self.unread(wall0 + k * 60, said)] for k in range(1, 121, 10)}   # every 10 min while limited
        after = {k: [{"type": "assistant", "message": {"content": [{"type": "text", "text": str(k)}]}}]
                 for k in range(125, 200)}
        self.assertEqual(self.run_with(act, 200, {**fails, **after}, wall0), "")
        self.assertEqual(self.ended, [])
        self.assertNotIn("stalled", self.msg)
        self.assertIn("the account's usage limit stops reading the cloud session (it resets in 2h)", self.msg["live"])
        self.assertFalse(act.unreadable)
        self.assertEqual(act.limit_until, 0.0)                            # read again: the wait is over

    def test_after_the_reset_a_session_still_silent_is_closed(self):
        wall0 = time.time()
        act = runs.RunActivity()
        self.assertEqual(self.run_with(act, 300, {1: [self.unread(wall0 + 60, "You've hit your limit · resets in 1h")]},
                                       wall0), "stalled")
        # quiet counted from the reset (about 61 min in), never during the hour's wait
        self.assertEqual(self.msg["stalled"], 10)
        self.assertGreaterEqual(self.clock[0] - 1000.0, 70 * 60)

    def test_a_real_silence_without_a_limit_still_closes(self):
        act = runs.RunActivity()
        fails = {k: [self.unread(time.time(), "the RemoteTrigger call was not made: HTTP 503")] for k in range(1, 30)}
        self.assertEqual(self.run_with(act, 40, fails, time.time()), "stalled")   # failed reads are no output
        self.assertEqual(self.msg["stalled"], 10)
        self.assertNotIn("usage limit", self.msg["live"])

    def test_the_reset_is_counted_from_the_failed_read_and_a_spent_quota_counts_too(self):
        act = runs.RunActivity()
        act.see(self.unread(1_000_000.0, "You've hit your limit · resets in 3h"))
        self.assertEqual(act.limit_until, 1_000_000.0 + 3 * 3600 + 90)            # limits.until's margin
        self.assertEqual(act.limit_when, "in 3h")
        act.see(self.unread(1_000_100.0, "the RemoteTrigger call was not made: HTTP 503"))
        self.assertEqual(act.limit_until, 1_000_000.0 + 3 * 3600 + 90)            # not a limit: nothing changes
        act.see(self.unread(1_000_000.0, "Credit balance is too low"))           # the account's credits are spent
        self.assertEqual(act.limit_until, 1_000_000.0 + 6 * 3600)
        act.see({"type": "board.alive", "session": "session_1"})
        self.assertEqual(act.progress, 0)
        self.assertEqual((act.unreadable, act.limit_until), (False, 0.0))


class StalledRunEndToEnd(Base):
    """A real silent process: the watchdog ends it, the run closes as failed with the note, the queue goes on."""

    def test_silent_process(self):
        t = self.thread()
        run_msg = self.message("run", state="running")
        self.message("q1")
        runs.STALL_QUIET, runs.WATCH_EVERY, runs.GIVE_UP = 0.6, 0.1, 5
        log = TMP / "ORCH-silent.jsonl"
        log.write_text(json.dumps(assistant_tool()) + "\n" + json.dumps(tool_result("The user said no")) + "\n",
                       encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(120)"])
        self.addCleanup(lambda: p.poll() is None and p.kill())
        store.procs["ORCH"] = p
        done = threading.Thread(target=runs.read_run, args=("ORCH", run_msg, p.pid, log), daemon=True)
        done.start()
        done.join(40)
        self.assertFalse(done.is_alive(), "the silent run was never closed")
        self.assertEqual(run_msg["state"], "failed")
        self.assertIn("no output for", run_msg["answer"])
        self.assertIn("went silent", t["needs"])
        self.assertEqual(t["run"], "idle")
        self.assertEqual(self.started, ["q1"])
        self.assertEqual([o["label"] for o in t["options"]][:2], ["continue", "where did you stop?"])

    def test_a_process_that_never_ends_is_given_up(self):
        t = self.thread()
        run_msg = self.message("run", state="running")
        self.message("q1")
        runs.STALL_QUIET, runs.WATCH_EVERY, runs.GIVE_UP = 0.4, 0.1, 0.5
        runs.pid_alive = lambda pid: True                  # it keeps saying it is alive, whatever is done to it
        runs.kill_tree = lambda p: None
        log = TMP / "ORCH-undead.jsonl"
        log.write_text("", encoding="utf-8")
        store.procs["ORCH"] = type("P", (), {"pid": 424242})()
        done = threading.Thread(target=runs.read_run, args=("ORCH", run_msg, 424242, log), daemon=True)
        done.start()
        done.join(60)
        self.assertFalse(done.is_alive(), "a process that never ends kept the run open")
        self.assertEqual((run_msg["state"], t["run"]), ("failed", "idle"))
        self.assertEqual(self.started, ["q1"])


class Sweeper(Base):
    """A queued message never waits on nothing: no run, nothing deciding, no limit → it starts."""

    def setUp(self):
        super().setUp()
        runs.SWEEP_AFTER = 20
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 300))
        self.t = self.thread("T1", run="idle", status="need", updated=old)
        self.m = self.message("q1", tid="T1", at=old)

    def test_a_stranded_message_starts(self):
        self.assertEqual(runs.sweep_queue(), ["T1"])
        self.assertEqual(self.started, ["q1"])

    def test_send_now_goes_first(self):
        self.message("q2", tid="T1", at=self.m["at"], now=True)
        runs.sweep_queue()
        self.assertEqual(self.started, ["q2"])

    def test_it_never_starts_a_second_run(self):
        for case in ({"run": "running"}, {"deciding": True}, {"limit": "Dec 12"}, {"driver": "codex-app"},
                     {"hold": {"why": "moved to the cloud", "stop": True}}):
            store.procs.clear()
            self.t.update(run="idle", deciding=False, limit=None, driver="board", hold=None)
            self.t.update(case)
            self.assertEqual(runs.sweep_queue(), [], case)
        self.t.update(run="idle", deciding=False, limit=None, driver="board", hold={"why": "x", "stop": False})
        self.assertEqual(runs.sweep_queue(), ["T1"])         # a hold without stop lets what already waits run
        self.started.clear()
        self.m["state"] = "queued"
        store.procs["T1"] = object()
        self.assertEqual(runs.sweep_queue(), [])
        self.assertEqual(self.started, [])

    def test_a_fresh_message_or_a_just_ended_run_is_left_to_its_own_start(self):
        self.m["at"] = store.now()
        self.assertEqual(runs.sweep_queue(), [])
        self.m["at"] = "2026-01-01T00:00:00Z"
        self.t["updated"] = store.now()
        self.assertEqual(runs.sweep_queue(), [])

    def test_a_thread_waiting_for_its_probe_gets_only_the_probe_result(self):
        self.t["waitingProbe"] = "T9"
        self.m.update(by_orch=True, orch_kind="continue")
        self.assertEqual(runs.sweep_queue(), [])
        self.message("p1", tid="T1", at=self.m["at"], by_orch=True, orch_kind="probe")
        self.assertEqual(runs.sweep_queue(), ["T1"])
        self.assertEqual(self.started, ["p1"])

    def test_the_board_runs_the_sweeper(self):
        src = (HERE / "board" / "core" / "app.py").read_text(encoding="utf-8")
        self.assertIn("orch.WATCHES.append(runs.sweep_queue)", src)


class RetryAndDrop(Base):
    """A failed or stopped run is history; the user sends its message again or drops it from the list."""

    def setUp(self):
        super().setUp()
        self.t = self.thread("T1", run="idle", status="need")
        self.f = self.message("f1", tid="T1", state="failed", answer="the run ended without an answer.")

    def test_retry_queues_a_fresh_copy_and_starts_it_when_idle(self):
        code, body = post("/api/retry", {"id": "f1"})
        self.assertEqual(code, 200, body)
        new = next(m for m in store.state["messages"] if m["id"] == body["id"])
        self.assertEqual((new["text"], new["retryOf"]), ("message f1", "f1"))
        self.assertEqual(self.f["state"], "failed")          # the old row stays as it was
        self.assertEqual(self.f["retried"], new["id"])
        self.assertEqual(self.started, [new["id"]])
        self.assertEqual(post("/api/retry", {"id": "f1"})[0], 409)    # once

    def test_retry_waits_in_the_queue_while_a_run_goes(self):
        store.procs["T1"] = object()
        code, body = post("/api/retry", {"id": "f1"})
        self.assertEqual((code, body["queued"]), (200, True))
        self.assertEqual(self.started, [])

    def test_retry_on_a_stopped_hold_waits_for_the_hold(self):
        self.t["hold"] = {"why": "moved", "stop": True}
        code, body = post("/api/retry", {"id": "f1"})
        self.assertEqual((code, body["queued"]), (200, True))
        self.assertEqual(self.started, [])

    def test_drop(self):
        self.assertEqual(post("/api/drop", {"id": "f1"})[0], 200)
        self.assertTrue(self.f["dropped"])
        self.assertEqual(self.f["state"], "failed")
        self.assertEqual(post("/api/drop", {"id": "f1"})[0], 409)

    def test_only_failed_or_stopped(self):
        self.message("a1", tid="T1", state="answered")
        self.message("q1", tid="T1")
        self.assertEqual(post("/api/retry", {"id": "a1"})[0], 409)
        self.assertEqual(post("/api/drop", {"id": "q1"})[0], 409)

    def test_only_the_user(self):
        self.assertIn(post("/api/drop", {"id": "f1"}, user=False)[0], (401, 403))
        self.assertNotIn("dropped", self.f)


RUNNER_LINGER = textwrap.dedent('''
    import json, sys, time
    m = json.loads(sys.stdin.readline())
    print(json.dumps({"type": "result", "subtype": "success", "result": "ANSWER", "user_message_uuids": [m["uuid"]]}), flush=True)
    time.sleep(300)                                 # an agent that doesn't exit after its answer (stdin closed or not)
''')


class RunnerExit(unittest.TestCase):
    """The runner says when the run is over and never waits long for an agent that won't exit."""

    def test_a_lingering_agent_is_ended(self):
        rdir = TMP / "linger"
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        (rdir / "agent.py").write_text(RUNNER_LINGER, encoding="utf-8")
        cfg = {"engine": "claude", "argv": [sys.executable, "-I", str(rdir / "agent.py"), "-p"], "cwd": str(rdir),
               "text": "go", "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        t0 = time.monotonic()
        p = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "steer_runner.py"), str(rdir / "run.json")],
                           capture_output=True, text=True, encoding="utf-8", timeout=60,
                           env=dict(os.environ, BOARD_RUNNER_EXIT_S="2"))
        evs = [json.loads(ln) for ln in p.stdout.splitlines() if ln.startswith("{")]
        self.assertLess(time.monotonic() - t0, 30)
        types = [e["type"] for e in evs]
        self.assertIn("board.finished", types)
        self.assertLess(types.index("result"), types.index("board.finished"))
        self.assertTrue(any(e["type"] == "board.note" and "had not exited" in e["text"] for e in evs))


class NoQueueView(unittest.TestCase):
    """The page has no queue button or queue view (the user's decision): the delivery fix and the watchdog stay."""

    def test_page_has_no_queue_view(self):
        html = (HERE / "static" / "index.html").read_text(encoding="utf-8")
        js = (HERE / "static" / "board.js").read_text(encoding="utf-8")
        for gone in ('id="queue-btn"', 'id="qv"', "n-queue"):
            self.assertNotIn(gone, html)
        for gone in ("queueView", "drawQueue", "data-qv-"):
            self.assertNotIn(gone, js)


if __name__ == "__main__":
    unittest.main()
