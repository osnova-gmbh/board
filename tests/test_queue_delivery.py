"""Every way a run can end closes it, and the next queued message starts at once; nothing queued is ever stranded.

11 Dec: the orchestrator's run had a step the user refused on its card; after the refusal it went silent (its last
line: thinking, then nothing for 18 minutes) and stayed "running". Two messages the user sent meanwhile waited in its
queue the whole time, and nothing on the page said why. Only stopping the run by hand let them through. Six failed
runs from 9 Dec were still listed as if they were pending.

Covered here: a result, an error, the user's stop with "[Request interrupted by user]" after a refused card, a process
that is gone without an answer, a silent run (closed by the watchdog, with a note), a tool call (longer allowance), an
open card (no stall), an agent that lingers after its answer, a process that never ends, the runner's own bounded exit,
the queue sweeper, retry and drop of failed runs, and the page's queue view.
Run:  python -I tests\\test_queue_delivery.py
"""
import io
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
from board import buttons, config, decisions, runs, store, summaries, web
assert config.DATA == TMP, "tests must never touch the real data folder"
from test_index_ui import NODE, const


class FakeRequest(web.H):
    def __init__(self, path, body, user=True):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if user:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, user=True):
    r = FakeRequest(path, body, user)
    r.do_POST()
    return r.out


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
                    f.write("{}\n")
            if n[0] > steps:
                act.done = True
        return runs.watch_run("ORCH", self.msg, 1, self.log, act, now=lambda: self.clock[0], sleep=sleep)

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
        src = (HERE / "board" / "app.py").read_text(encoding="utf-8")
        self.assertIn("orch.WATCHES.append(runs.sweep_queue)", src)


class NewRunResetsTheSilenceFigure(Base):
    """Starting a run drops the thread's last-output time from its previous run (the watchdog sets it again)."""

    def test_start_run_clears_it(self):
        t = self.thread("T1", run="idle", status="need", lastOutputAt="2026-12-11T15:00:00Z")
        m = self.message("m1", tid="T1")
        runs.start_run = self.saved["start_run"]
        saved_spawn = runs.spawn
        self.addCleanup(setattr, runs, "spawn", saved_spawn)
        runs.spawn = lambda *a, **k: type("P", (), {"pid": 4321})()
        saved_read = runs.read_run
        self.addCleanup(setattr, runs, "read_run", saved_read)
        runs.read_run = lambda *a, **k: None
        saved_args = runs.agents.claude_args
        self.addCleanup(setattr, runs.agents, "claude_args", saved_args)
        runs.agents.claude_args = lambda tid, t, text, run_id: [sys.executable, "-p"]
        runs.start_run("T1", m)
        self.assertEqual(m["state"], "running")
        self.assertNotIn("lastOutputAt", t)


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
        p = subprocess.run([sys.executable, "-I", str(HERE / "steer_runner.py"), str(rdir / "run.json")],
                           capture_output=True, text=True, encoding="utf-8", timeout=60,
                           env=dict(os.environ, BOARD_RUNNER_EXIT_S="2"))
        evs = [json.loads(ln) for ln in p.stdout.splitlines() if ln.startswith("{")]
        self.assertLess(time.monotonic() - t0, 30)
        types = [e["type"] for e in evs]
        self.assertIn("board.finished", types)
        self.assertLess(types.index("result"), types.index("board.finished"))
        self.assertTrue(any(e["type"] == "board.note" and "had not exited" in e["text"] for e in evs))


@unittest.skipUnless(NODE, "needs node")
class QueueView(unittest.TestCase):
    """The page's queue view: what runs, what waits in order, and failed runs as history, never as waiting."""

    def view(self, S):
        js = const("queueView") + const("queueCount") + \
            f"\nconst rows=queueView({json.dumps(S)}, Date.parse('2026-12-11T16:20:00Z'));" \
            "\nconsole.log(JSON.stringify({rows, n: queueCount(rows)}));"
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_order_and_history(self):
        S = {"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "lastOutputAt": "2026-12-11T16:02:00Z"},
                         "T1": {"id": "T1", "title": "one"}, "T2": {"id": "T2", "title": "two"}},
             "messages": [
                 {"id": "old", "thread": "ORCH", "state": "failed", "at": "2026-12-09T13:43:22Z", "text": "x"},
                 {"id": "ok", "thread": "ORCH", "state": "answered", "at": "2026-12-10T10:00:00Z", "text": "y"},
                 {"id": "run", "thread": "ORCH", "state": "running", "at": "2026-12-11T15:58:11Z",
                  "startedAt": "2026-12-11T15:58:11Z", "text": "check-in"},
                 {"id": "a", "thread": "ORCH", "state": "queued", "at": "2026-12-11T16:06:23Z", "text": "wait for it"},
                 {"id": "b", "thread": "ORCH", "state": "queued", "at": "2026-12-11T16:15:02Z", "text": "tell all", "now": True},
                 {"id": "gone", "thread": "ORCH", "state": "failed", "at": "2026-12-09T14:00:00Z", "text": "z", "dropped": "x"},
                 {"id": "w", "thread": "T1", "state": "queued", "at": "2026-12-11T16:10:00Z", "text": "idle wait"},
                 {"id": "f2", "thread": "T2", "state": "failed", "at": "2026-12-11T16:00:00Z", "text": "broke"}]}
        r = self.view(S)
        rows = {x["id"]: x for x in r["rows"]}
        self.assertEqual([x["id"] for x in r["rows"]], ["ORCH", "T1", "T2"])
        o = rows["ORCH"]
        self.assertEqual(o["running"]["id"], "run")
        self.assertEqual([m["id"] for m in o["waiting"]], ["b", "a"])      # send now first, then oldest first
        self.assertEqual(o["quietMin"], 18)                              # silent since its last output
        self.assertEqual([(f["m"]["id"], f["old"]) for f in o["failed"]], [("old", True)])   # dropped: gone
        self.assertTrue(o["shown"])
        self.assertEqual(rows["T1"]["held"], "starts within a few seconds")
        self.assertEqual([(f["m"]["id"], f["old"]) for f in rows["T2"]["failed"]], [("f2", False)])
        self.assertEqual(r["n"], 4)                                       # 1 running + 3 waiting; failures don't count

    def test_a_new_run_is_not_silent_since_the_last_runs_output(self):
        """Right after a run starts, the previous run's last output must not count as this run's silence."""
        S = {"threads": {"T1": {"id": "T1", "title": "one", "lastOutputAt": "2026-12-11T15:00:00Z"}},
             "messages": [{"id": "r", "thread": "T1", "state": "running", "at": "2026-12-11T16:19:30Z",
                           "startedAt": "2026-12-11T16:19:30Z", "text": "go"}]}
        self.assertEqual(self.view(S)["rows"][0]["quietMin"], 0)

    def test_page_has_the_view(self):
        html = (HERE / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="queue-btn"', html)
        self.assertIn('id="qv"', html)


if __name__ == "__main__":
    unittest.main()
