"""A run the board doesn't hold is adopted, not refused (T461: since a restart, agents were refused with "this question
doesn't come from that thread's running agent"). A question from a process that carries this board's mark for the
thread makes its run the thread's run when no other run of the thread lives; beside another live run it is taken but
nothing is adopted; from a process without the thread's mark it is refused as before.
Real child processes play the agent (marked the way runs.spawn marks a run); no agent is started.
Run:  python -I -m pytest tests/test_adopt_run.py
"""
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-adopt-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import adopt, config, peers, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

# one HTTP request to the board; prints the status as the last line of its output (its log)
CHILD = r"""
import http.client, json, sys
port, path, body = sys.argv[1:4]
c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=20)
c.request("POST", path, body=body.encode(), headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"})
r = c.getresponse()
print(json.dumps({"status": r.status, "body": r.read().decode()[:300]}), flush=True)
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "marks are read from /proc (Linux)")
class Adopt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        web.HOSTS.add(f"127.0.0.1:{cls.port}")
        web.ORIGINS.add(f"http://127.0.0.1:{cls.port}")

    @classmethod
    def tearDownClass(cls):
        web.HOSTS.discard(f"127.0.0.1:{cls.port}")
        web.ORIGINS.discard(f"http://127.0.0.1:{cls.port}")
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        store.state.update(threads={}, messages=[], permissions=[])
        store.procs.clear()
        runs._starting.clear()
        self.addCleanup(store.procs.clear)
        self.decided, self.reads = [], []
        for patch in (mock.patch.object(store, "log_decision", side_effect=self.decided.append),
                      mock.patch.object(store, "save_and_push"),
                      mock.patch.object(runs, "start_run"),
                      mock.patch.object(runs, "read_run", side_effect=lambda *a: self.reads.append(a))):
            patch.start()
            self.addCleanup(patch.stop)

    def thread(self, tid, **kw):
        t = {"id": tid, "title": tid, "driver": "board", "cwd": str(TMP), "status": "need", "run": "idle", "options": [],
             "mode": "default", "allowed": [], **kw}
        store.state["threads"][tid] = t
        return t

    def question(self, tid="T1", run="abcd1234", rid="0123456789ab"):
        return {"id": rid, "thread": tid, "run": run, "tool": "Bash", "input": {"command": "npm publish"},
                "proof_sha256": hashlib.sha256(b"secret").hexdigest()}

    def ask(self, body, marked_as="T1", run="abcd1234", path="/api/perm/ask"):
        """The question, from a process started the way runs.spawn starts a run of thread marked_as (its log is
        logs/<thread>-<run>.jsonl), or from an unmarked process (marked_as None)."""
        args = [sys.executable, "-I", "-c", CHILD, str(self.port), path, json.dumps(body)]
        if marked_as is None:
            out = subprocess.run(args, capture_output=True, text=True, timeout=60)
            return json.loads(out.stdout.strip().splitlines()[-1])
        log = config.LOGS / f"{marked_as}-{run}.jsonl"
        p = runs.spawn(args, str(TMP), log, dict(os.environ))
        p.wait(60)
        got = json.loads(log.read_text(encoding="utf-8").strip().splitlines()[-1])
        got["pid"] = p.pid
        return got

    def decisions(self):
        return [d["decision"] for d in self.decided if d.get("decision") not in ("agent-refused",)]

    def test_a_marked_run_of_an_idle_thread_is_adopted_and_its_question_taken(self):
        self.thread("T1", runId="old00001")                  # the restart left it idle, naming an older run
        got = self.ask(self.question())
        self.assertEqual(got["status"], 200, got)
        t = store.state["threads"]["T1"]
        self.assertEqual((t["run"], t["runId"], t["pid"]), ("running", "abcd1234", got["pid"]))
        self.assertEqual(t["log"], str(config.LOGS / "T1-abcd1234.jsonl"))
        self.assertIn("T1", store.procs)
        m = next(m for m in store.state["messages"] if m["thread"] == "T1")
        self.assertEqual((m["state"], m.get("adopted")), ("running", True), "a row says the run was taken on")
        self.assertEqual([(a[0], a[1]["id"], a[2], str(a[3]), a[4]) for a in self.reads],
                         [("T1", m["id"], got["pid"], t["log"], True)], "its log is read from its saved place")
        self.assertIn("run-adopted", self.decisions())
        self.assertEqual(store.state["permissions"][-1]["thread"], "T1")

    def test_the_message_it_was_started_for_is_taken_up_again(self):
        self.thread("T1", runId="old00001")
        store.state["messages"].append({"id": "m1", "thread": "T1", "text": "do it", "state": "stopped",
                                        "answer": store.CUT_OFF_ANSWER, "at": store.now()})
        got = self.ask(self.question())
        self.assertEqual(got["status"], 200, got)
        m = store.state["messages"][0]
        self.assertEqual((m["state"], m.get("answer")), ("running", None))
        self.assertEqual(len(store.state["messages"]), 1)

    def test_a_run_the_restart_stopped_without_a_process_id_is_taken_up_again(self):
        # main's settle_pidless (#400): the restart stopped it and the thread waits for the user; when the run asks,
        # it is the thread's run again, on its own message, and nothing waits for the user any more
        self.thread("T1", runId="old00001", needs=runs.PIDLESS_NOTE)
        store.state["messages"].append({"id": "m1", "thread": "T1", "text": "do it", "state": "stopped",
                                        "answer": runs.PIDLESS_NOTE, "at": store.now()})
        got = self.ask(self.question())
        self.assertEqual(got["status"], 200, got)
        m = store.state["messages"][0]
        self.assertEqual((m["state"], m.get("answer")), ("running", None))
        self.assertEqual(store.state["threads"]["T1"]["needs"], "")

    def test_a_peek_from_a_run_with_another_id_is_adopted_too(self):
        self.thread("T1", run="running", runId="old00001", pid=2 ** 22 + 5)   # its process is gone
        got = self.ask(self.question(), path="/api/perm/peek")
        self.assertEqual(got["status"], 200, got)
        self.assertEqual(store.state["threads"]["T1"]["runId"], "abcd1234")
        self.assertIn("run-adopted", self.decisions())

    def test_beside_another_live_run_nothing_is_adopted_and_the_question_is_refused(self):
        # one run per thread (#341, the caller check): a second run gets no step through beside the live one
        other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.thread("T1", run="running", runId="live0001", pid=other.pid, pidStarted=peers.started(other.pid))
        got = self.ask(self.question())
        self.assertEqual(got["status"], 403, got)
        t = store.state["threads"]["T1"]
        self.assertEqual((t["runId"], t["pid"]), ("live0001", other.pid))
        self.assertEqual(self.reads, [])
        self.assertEqual(self.decisions(), ["stray-run-question"])

    def test_an_unmarked_asker_is_refused(self):
        self.thread("T1", runId="old00001")
        got = self.ask(self.question(), marked_as=None)
        self.assertEqual(got["status"], 403, got)
        self.assertIn("running agent", got["body"])
        self.assertEqual(store.state["threads"]["T1"]["run"], "idle")
        self.assertEqual(store.state["permissions"], [])
        self.assertNotIn("run-adopted", self.decisions())

    def test_another_threads_run_is_refused(self):
        self.thread("T1", runId="old00001")
        self.thread("T2")
        got = self.ask(self.question(), marked_as="T2")
        self.assertEqual(got["status"], 403, got)
        self.assertIn("running agent", got["body"])
        self.assertEqual(store.state["threads"]["T1"]["run"], "idle")
        self.assertEqual(store.state["threads"]["T2"]["run"], "idle")
        self.assertEqual(store.state["permissions"], [])

    def test_when_the_system_cant_say_who_asks_it_is_refused(self):
        self.thread("T1", runId="old00001")
        with mock.patch.object(web.peers, "agent_of", return_value=None):
            got = self.ask(self.question())
        self.assertEqual(got["status"], 403, got)
        self.assertIn("running agent", got["body"])
        self.assertEqual(store.state["threads"]["T1"]["run"], "idle")


class Pieces(unittest.TestCase):
    def test_the_root_is_the_topmost_marked_process_without_a_gap(self):
        marks = {1: "T1", 2: "T1", 3: "T1", 4: "", 5: "T1"}
        with mock.patch.object(peers, "ancestry", return_value=[1, 2, 3, 4, 5]), \
                mock.patch.object(peers, "marked", side_effect=marks.get):
            self.assertEqual(adopt.root_of(1, "T1"), 3)
        marks = {1: "", 2: "T1", 3: ""}                      # a bridge started with an environment of its own
        with mock.patch.object(peers, "ancestry", return_value=[1, 2, 3]), \
                mock.patch.object(peers, "marked", side_effect=marks.get):
            self.assertEqual(adopt.root_of(1, "T1"), 2)
        marks = {1: "", 2: "T2", 3: "T1"}                    # another thread's agent: nothing
        with mock.patch.object(peers, "ancestry", return_value=[1, 2, 3]), \
                mock.patch.object(peers, "marked", side_effect=marks.get):
            self.assertIsNone(adopt.root_of(1, "T1"))

    def test_a_log_is_named_by_its_run_and_nothing_else(self):
        (config.LOGS / "T9-feed0001.jsonl").write_text("", encoding="utf-8")
        self.assertEqual(adopt.log_of("T9", "feed0001"), config.LOGS / "T9-feed0001.jsonl")
        self.assertIsNone(adopt.log_of("T9", "../feed0001"))
        self.assertIsNone(adopt.log_of("T9", "feed0002"))


class AtStart(unittest.TestCase):
    """store.py at start: a run whose process may still be there is re-attached, never continued beside it."""

    def test_only_a_process_surely_gone_counts_as_gone(self):
        other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        me = other.pid
        self.assertFalse(store.gone({"pid": me, "pidStarted": peers.started(me)}))
        self.assertTrue(store.gone({"pid": me, "pidStarted": 12345}), "its number belongs to another process now")
        with mock.patch.object(peers, "started", return_value=None):
            self.assertFalse(store.gone({"pid": me, "pidStarted": 12345}), "can't say: it may be there")
            self.assertTrue(store.gone({"pid": 2 ** 22 + 9, "pidStarted": 12345}), "no process has its number")
        self.assertFalse(store.gone({"pid": 2 ** 22 + 9}), "no start time saved: re-attached, its log read to its end")

    @unittest.skipUnless(sys.platform.startswith("linux"), "found by /proc")
    def test_a_run_whose_id_was_never_saved_is_found_by_its_mark(self):
        log = config.LOGS / "T5-aaaa0001.jsonl"
        p = runs.spawn([sys.executable, "-I", "-c", "import time; time.sleep(30)"], str(TMP), log, dict(os.environ))
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(adopt.find_run("T5"), (p.pid, str(log), "aaaa0001"))
        self.assertIsNone(adopt.find_run("T5", skip={p.pid}))
        self.assertIsNone(adopt.find_run("T6"))


if __name__ == "__main__":
    unittest.main()
