"""Thread control (board/threadcontrol.py, docs/thread-control.md) on a stand-in cloud: a real board process starts 30
cloud threads through POST /api/control as a supervisor (a verified relay), the stand-in cloud refuses every session
above 10, a batch is stopped with one call, the board is restarted while the runs go on, and a corrected brief is
re-dispatched into a running thread. Every thread ends running, queued or held, and none gets a second turn.

Real processes: the board (its HTTP handler, store and loop), cloud_runner.py for each run, and the stand-in Claude CLI
(tests/fixtures/continuity/fake_claude.py, control "max_working"). No model and no cloud are called.
Run: python -I -m pytest tests/test_thread_control.py -q
"""
import http.client
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "fixtures" / "continuity"))
import stand_in
from provider_environment import isolate_provider_discovery

VIA = "claude-desktop"
CAP = 10
TASK = "Build your part of the feature. FAKE-SLOW 900"
BRIEF = "Corrected brief: build only the parser, leave the tokenizer as it is. FAKE-SLOW 900"
FAST = {"BOARD_CLOUD_SEND_RETRY_S": "0.2", "BOARD_CLOUD_START_POLL_S": "0.5", "BOARD_CLOUD_READY_POLL_S": "0.5",
        "BOARD_CLOUD_BUSY_WAIT_S": "2", "BOARD_CLOUD_WAIT_REPORT_S": "1", "BOARD_CLOUD_QUEUE_POLL_S": "0.3",
        "BOARD_SWEEP_AFTER_S": "1", "BOARD_RELAUNCH_GAP_S": "0"}

# One life of the board: the state from the data folder (the seed on the first start), what the board does at start
# for runs that outlived it (app.main), the real HTTP handler, and the loop's watches this service relies on.
HOST = r'''
import json, os, pathlib, sys, threading, time
sys.path.insert(0, sys.argv[1])
control = pathlib.Path(sys.argv[2])
from board import app, config, peers, relay, runs, store, threadcontrol, web
relay.key()
seed = control / "seed.json"
if seed.exists():
    store.state.clear()
    store.state.update(json.loads(seed.read_text(encoding="utf-8")))
    seed.unlink()
    store.flush()
with store.lock:
    app.reconcile_startup_state(store.state, {str(r[0]) for r in store.REATTACH})
for tid, m, pid, log in store.REATTACH:
    store.procs[tid] = type("P", (), {"pid": pid})()
    threading.Thread(target=runs.read_run, args=(tid, m, pid, pathlib.Path(log), True), daemon=True).start()
with store.lock:
    runs.refresh_local_running()
server = app.Server(("127.0.0.1", 0), web.H)
config.PORT = server.server_port
os.environ["BOARD_PORT"] = str(config.PORT)
import importlib
server.RequestHandlerClass = importlib.reload(web).H      # the handler's allowed hosts name the port
threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
print(json.dumps({"port": config.PORT, "reattached": sorted(str(r[0]) for r in store.REATTACH)}), flush=True)
while not (control / "stop").exists():
    for watch in (runs.sweep_queue, threadcontrol.tick, app.continue_cut_off):
        watch()
    store.flush()
    time.sleep(0.5)
server.shutdown()
store.flush()
peers.detach_for_restart()      # a graceful restart lets the runs go on: on Windows their job would end them with the board
'''


class StandInCloud(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="board-thread-control-"))
        self.data = self.dir / "data"
        self.data.mkdir()
        work = self.dir / "work"
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", "https://github.com/o/r.git"], check=True)
        self.fake = self.dir / "fake"
        self.ctl = self.dir / "ctl.json"
        self.ctl.write_text(json.dumps({"dir": str(self.fake), "max_working": CAP}), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_DATA=str(self.data), BOARD_SETTINGS=str(self.data / "settings.json"),
                   BOARD_AUTHORITY=str(self.data / "authority.md"), BOARD_POLICY="strict", BOARD_PORT="0",
                   BOARD_SELF_UPDATE="0", **FAST)
        isolate_provider_discovery(env, self.data)
        env.update(BOARD_CLAUDE=stand_in.make_claude(self.dir / "bin"), FAKE_CLAUDE_CTL=str(self.ctl))
        self.env = env
        self.ids = [f"T{100 + i}" for i in range(1, 31)]
        threads = {"ORCH": {"id": "ORCH", "title": "orchestrator", "goal": "g", "status": "need", "run": "idle",
                            "driver": "board", "cwd": str(work)}}
        for i, tid in enumerate(self.ids):
            threads[tid] = {"id": tid, "title": f"feature part {i + 1}", "goal": "g", "status": "need", "run": "idle",
                            "driver": "board", "cwd": str(work), "engine": "claude", "cloud": True,
                            "cloudProvider": "claude", **({"batch": "B1"} if i % 3 == 0 else {})}
        messages: list = []
        self.prepare_seed(threads, messages)
        self.control = self.dir / "control"
        self.control.mkdir()
        (self.control / "seed.json").write_text(json.dumps({"threads": threads, "messages": messages, "permissions": []}),
                                                encoding="utf-8")
        self.board = None
        self.addCleanup(self.cleanup)

    def prepare_seed(self, threads, messages):
        if self._testMethodName == "test_a_brief_left_pending_by_a_restart_goes_in_once_and_no_continue_follows":
            # the board went down right after it stopped T101's old run for a re-dispatch: the run is gone, its
            # message cut off, the service's hold and the pending brief are in the state
            threads["T101"].update(status="working", run="running", pid=2 ** 30 + 7, pidStarted=1,
                                   log=str(self.data / "T101-gone.jsonl"),
                                   hold={"why": "re-dispatch: a corrected brief replaces this run", "by": "supervisor:" + VIA,
                                         "at": "2026-12-22T10:00:00Z", "stop": True, "control": "k1"},
                                   control={"pending": {"key": "k1", "text": BRIEF, "by": "supervisor:" + VIA,
                                                        "at": "2026-12-22T10:00:00Z",
                                                        "flags": {"principal": "supervisor:" + VIA, "relay": VIA}}})
            messages.append({"id": "m1", "thread": "T101", "text": TASK, "state": "running", "at": "2026-12-22T09:00:00Z",
                             "startedAt": "2026-12-22T09:00:00Z", "principal": "supervisor:" + VIA})
        if self._testMethodName == "test_it_starts_no_work_on_protected_threads_and_never_lifts_the_users_hold":
            threads["T101"]["title"] = "fix the customer website checkout"
            threads["T102"]["hold"] = {"why": "I look at this myself", "by": "user", "at": "2026-12-22T10:00:00Z"}

    def cleanup(self):
        self.stop_board()
        # the runs outlive the board on purpose: end them, and the stand-in processes they started
        if os.name == "nt":
            find = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*"
                    + str(self.dir).replace("'", "''") + "*' -and $_.ProcessId -ne " + str(os.getpid())
                    + " } | ForEach-Object { $_.ProcessId }")
            out = subprocess.run(["powershell", "-NoProfile", "-Command", find], capture_output=True, text=True).stdout.split()
            for pid in out:
                subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True)
            return
        out = subprocess.run(["pgrep", "-f", str(self.dir)], capture_output=True, text=True).stdout.split()
        for pid in out:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass

    def start_board(self):
        (self.control / "stop").unlink(missing_ok=True)
        log = open(self.dir / "board.log", "a", encoding="utf-8")
        self.addCleanup(log.close)
        self.board = subprocess.Popen([sys.executable, "-B", "-I", "-u", "-c", HOST, str(ROOT), str(self.control)],
                                      env=self.env, stdout=subprocess.PIPE, stderr=log, text=True, encoding="utf-8")
        line = self.board.stdout.readline()
        self.assertTrue(line, "the board did not start: " + (self.dir / "board.log").read_text(encoding="utf-8")[-3000:])
        got = json.loads(line)
        self.port = got["port"]
        return got

    def stop_board(self):
        if self.board is None:
            return
        (self.control / "stop").touch()
        try:
            self.board.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.board.kill()
            self.board.wait(timeout=10)
        self.board.stdout.close()
        self.board = None

    def control_call(self, body, expected=200):
        raw = json.dumps(body)
        code = ("import json,sys; sys.path.insert(0,sys.argv[1]); from board import relay; "
                "print(json.dumps(relay.sign(relay.driver_key(sys.argv[2]), sys.argv[2], 'POST', '/api/control', "
                "sys.argv[3].encode())))")
        header = json.loads(subprocess.run([sys.executable, "-B", "-I", "-c", code, str(ROOT), VIA, raw], env=self.env,
                                           capture_output=True, text=True, check=True, timeout=60).stdout)
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        try:
            client.request("POST", "/api/control", raw.encode(), {
                "Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json", "X-Board-Relay": header})
            response = client.getresponse()
            got = json.loads(response.read())
        finally:
            client.close()
        self.assertEqual(response.status, expected, got)
        return got

    def report(self):
        return self.control_call({"op": "report"})["report"]

    def settle(self, want, timeout=240, *, cloud_started=False):
        """Wait until the report's counts are `want` (and stay so for a few seconds); the last report."""
        deadline, stable_since, rep = time.time() + timeout, None, None
        while time.time() < deadline:
            rep = self.report()
            if all(rep["counts"][k] == v for k, v in want.items()) and (not cloud_started or all(
                self.task_turns(row["thread"]) for row in rep["threads"] if row["state"] == "running"
            )):
                stable_since = stable_since or time.time()
                if time.time() - stable_since >= 4:
                    return rep
            else:
                stable_since = None
            time.sleep(1)
        self.fail(f"the threads never settled at {want}: {rep and rep['counts']}\n"
                  + (self.dir / "board.log").read_text(encoding="utf-8")[-3000:])

    def state(self):
        code = ("import json,sys; from board.db import SqliteBoardStore; from pathlib import Path; "
                "print(json.dumps(SqliteBoardStore(Path(sys.argv[1])).read_state()))")
        return json.loads(subprocess.run([sys.executable, "-B", "-I", "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); " + code,
                                          str(self.data / "board.db")], env=self.env, capture_output=True, text=True,
                                         check=True, timeout=60).stdout)

    def inbox(self):
        """Every message that went into a simulated session: {session: [text, ...]}."""
        got = {}
        for f in self.fake.glob("inbox-*.jsonl"):
            got[f.stem[len("inbox-"):]] = [json.loads(x)["text"] for x in f.read_text(encoding="utf-8").splitlines()]
        return got

    def task_turns(self, tid):
        """The task turns that went into the thread's sessions (not the stop orders)."""
        mine = set(self.sessions(tid))
        return [x for sid, texts in self.inbox().items() if sid in mine for x in texts if not x.startswith("BOARD STOP:")]

    def sessions(self, tid):
        made = []
        path = self.fake / "triggers.jsonl"
        for x in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
            t = json.loads(x)
            if str(t.get("name") or "").startswith(f"board {tid}:"):
                made.append("session_" + t["id"].split("_", 1)[1])
        return made

    def test_thirty_starts_a_cap_of_ten_a_group_stop_and_a_restart_leave_each_thread_in_one_state_with_one_turn(self):
        stops_ready = self.dir / "stops-ready"
        self.addCleanup(stops_ready.touch)
        self.ctl.write_text(json.dumps({"dir": str(self.fake), "max_working": CAP, "stop_release_file": str(stops_ready)}),
                            encoding="utf-8")
        self.start_board()
        got = self.control_call({"op": "start", "threads": self.ids, "text": TASK})
        self.assertEqual(set(got["threads"].values()) - {"started", "queued"}, set(), got["threads"])
        # the cloud takes ten; the other twenty wait in the launch queue, nobody re-tunes anything
        # A local watcher can be marked running before its task has reached the cloud.
        rep = self.settle({"running": CAP, "queued": 30 - CAP, "held": 0}, cloud_started=True)
        self.assertTrue(rep["launch"]["held"], rep["launch"])
        again = self.control_call({"op": "start", "threads": self.ids, "text": TASK})
        self.assertEqual(set(again["threads"].values()), {"running"}, "a second start sends no second turn")

        # one call stops the batch: its ten threads are held, their freed sessions go to queued launches
        batch = self.ids[::3]                    # started early and late: some run, some wait in the launch queue
        self.assertEqual({r["state"] for r in rep["threads"] if r["thread"] in batch}, {"running", "queued"})
        # The provider acknowledges stops after the whole group has been held.
        # This keeps freed slots from starting a launch that the same call is stopping.
        try:
            stopped = self.control_call({"op": "stop", "batch": "B1", "why": "stopped: the brief was wrong"})
        finally:
            stops_ready.touch()
        self.assertEqual(sorted(stopped["threads"]), batch)
        self.assertTrue(set(stopped["threads"].values()) <= {"stopped", "held"})
        rep = self.settle({"running": CAP, "queued": 10, "held": 10}, cloud_started=True)
        held = sorted(r["thread"] for r in rep["threads"] if r["state"] == "held")
        self.assertEqual(held, batch)
        twice = self.control_call({"op": "stop", "batch": "B1", "why": "stopped: the brief was wrong"})
        self.assertEqual(set(twice["threads"].values()), {"held"}, "a second stop ends nothing twice")

        # the board restarts while the runs go on: they are re-attached, the held stay held, the queued keep waiting
        before = {r["thread"]: r["state"] for r in rep["threads"]}
        self.stop_board()
        life = self.start_board()
        self.assertTrue(set(life["reattached"]) >= {t for t, s in before.items() if s == "running"}, life)
        rep = self.settle({"running": CAP, "queued": 10, "held": 10})
        self.assertEqual({r["thread"]: r["state"] for r in rep["threads"] if r["state"] == "held"},
                         {t: "held" for t in batch})
        for r in rep["threads"]:
            self.assertIn(r["state"], ("running", "queued", "held"), r)

        # a corrected brief for a running thread: its turn is stopped, the brief goes into the same session, once
        target = next(r["thread"] for r in rep["threads"] if r["state"] == "running")
        sessions_before = self.sessions(target)
        got = self.control_call({"op": "redispatch", "thread": target, "brief": BRIEF})
        self.assertEqual(got["threads"][target], "pending")
        self.assertEqual(self.control_call({"op": "redispatch", "thread": target, "brief": BRIEF})["threads"][target],
                         "already")
        deadline = time.time() + 120
        while time.time() < deadline and BRIEF not in "\n".join(self.task_turns(target)):
            time.sleep(1)
        self.assertEqual(sum(1 for x in self.task_turns(target) if BRIEF in x), 1, self.task_turns(target))
        self.assertEqual(self.sessions(target), sessions_before, "the brief went into the thread's own session")
        # (while its turn was stopped, its sandbox was free and a queued launch may have taken it: the stand-in cloud
        # does not refuse a message into a session it already has, so 10 or 11 run now)
        rep = self.settle({"held": 10, "idle": 0, "done": 0})
        self.assertEqual(rep["counts"]["running"] + rep["counts"]["queued"], 20, rep["counts"])

        # no duplicate turn anywhere: one start message per thread (plus the one brief), one task per session
        state = self.state()
        for tid in self.ids:
            msgs = [m for m in state["messages"] if m["thread"] == tid and m["state"] != "deleted"]
            self.assertEqual(len(msgs), 2 if tid == target else 1, (tid, [(m["state"], m["text"][:40]) for m in msgs]))
            turns = self.task_turns(tid)
            self.assertLessEqual(sum(1 for x in turns if TASK in x), 1, (tid, len(turns)))
        decisions = [json.loads(x) for f in self.data.glob("decisions*.jsonl")
                     for x in f.read_text(encoding="utf-8").splitlines()]
        sources = {d.get("source") for d in decisions if str(d.get("decision", "")).startswith("control-")}
        self.assertEqual(sources, {"supervisor:" + VIA})

    def test_a_brief_left_pending_by_a_restart_goes_in_once_and_no_continue_follows(self):
        self.start_board()
        deadline = time.time() + 120
        while time.time() < deadline and not self.task_turns("T101"):
            time.sleep(1)
        time.sleep(6)                             # the loop's continue for cut-off runs has had its rounds
        self.assertEqual(self.report()["counts"]["running"], 1)
        turns = self.task_turns("T101")
        self.assertEqual(len(turns), 1, turns)
        self.assertIn(BRIEF, turns[0])
        state = self.state()
        mine = [m for m in state["messages"] if m["thread"] == "T101" and m["state"] != "deleted"]
        self.assertEqual([m.get("controlKey") for m in mine[1:]], ["k1"], [(m["state"], m["text"][:50]) for m in mine])
        t = state["threads"]["T101"]
        self.assertNotIn("hold", t)
        self.assertEqual(t["control"].get("sent"), ["k1"])
        self.assertNotIn("pending", t["control"])
        self.stop_board()                         # and once more: a second restart sends nothing again
        self.start_board()
        time.sleep(6)
        self.assertEqual(len(self.task_turns("T101")), 1)

    def test_it_starts_no_work_on_protected_threads_and_never_lifts_the_users_hold(self):
        self.start_board()
        got = self.control_call({"op": "start", "threads": ["T101", "T102"], "text": TASK})["threads"]
        self.assertEqual(got, {"T101": "protected", "T102": "user-hold"})
        self.assertEqual(self.control_call({"op": "release", "threads": ["T102"]})["threads"], {"T102": "user-hold"})
        self.assertEqual(self.control_call({"op": "redispatch", "thread": "T101", "brief": BRIEF})["threads"],
                         {"T101": "protected"})
        stopped = self.control_call({"op": "stop", "threads": ["T101", "T102"], "why": "stop for now"})["threads"]
        self.assertEqual(stopped, {"T101": "held", "T102": "held"})        # stopping is always allowed
        state = self.state()
        self.assertEqual(state["threads"]["T102"]["hold"]["by"], "user", "the user's hold stays the user's")
        self.assertEqual([m for m in state["messages"] if m["thread"] in ("T101", "T102")], [])
        self.assertEqual(self.inbox(), {})
        self.control_call({"op": "start", "threads": ["T1", "T101"]}, expected=400)        # an unknown id: nothing


if __name__ == "__main__":
    unittest.main()
