"""A canary that only runs out of time does not condemn its commit. Real git repositories, real child processes
(a tiny stand-in board per commit), isolated data. The probe's own failures are the real ones."""
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-canary-timeouts-")).resolve()
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, selfupdate as su

assert config.DATA.resolve() == TMP

SERVER = '''
import http.server, json, os, pathlib, socketserver, sys, time
MODE = {mode!r}
pathlib.Path({pidfile!r} + "-" + str(os.getpid())).write_text(str(os.getpid()))
if MODE == "exit":
    sys.exit(3)
if MODE == "slow-start":
    time.sleep({delay})
PAGE = "<html>board</html>"
if MODE == "bad-text":
    PAGE = "<html>caf\\u00c3\\u00a9 \\ufffd</html>"

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, body, ctype="text/html", status=200):
        data = body.encode("utf-8")
        self.send_response(status); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        if MODE == "stalled-http":
            time.sleep(120)
        if MODE == "http-error":
            return self.send("boom", status=500)
        if self.path == "/": return self.send(PAGE)
        if self.path == "/static/board.js": return self.send("1", "text/javascript")
        if self.path == "/api/state":
            return self.send(json.dumps({{}} if MODE == "no-threads" else {{"threads": {{}}}}), "application/json")
        if self.path == "/api/stats": return self.send("{{}}", "application/json")
        if self.path == "/api/events":
            body = "data:" + json.dumps({{"full": True}}) + "\\n\\n"
            data = body.encode()
            self.send_response(200); self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
        self.send("nope", status=404)

class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
http_port = int(os.environ["BOARD_PORT"])
S(("127.0.0.1", http_port), H).serve_forever()
'''


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class CanaryTimeouts(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), "-c", "user.name=test", "-c",
                                        "user.email=test@example.invalid", "-c", "core.autocrlf=false", *args],
                                       text=True).strip()

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(dir=TMP)).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.repo, self.scratch, self.pids = self.root / "repo", self.root / "scratch", self.root / "pids"
        for d in (self.repo, self.scratch, self.pids):
            d.mkdir()
        self.git("init", "-q", "-b", "main")
        self.settings = self.root / "board-settings.json"
        self.enterContext(mock.patch.multiple(su, REPO=self.repo, LOG=self.root / "updates.jsonl", START="",
                                              _blacklist=set(), _timeouts={}))
        self.enterContext(mock.patch.object(config, "SETTINGS_FILE", self.settings))
        self.enterContext(mock.patch.object(tempfile, "tempdir", str(self.scratch)))
        self.n = 0
        self.head = self.release("good")

    def release(self, mode, delay=0):
        self.n = getattr(self, "n", 0) + 1
        pidfile = self.pids / f"{mode}-{self.n}"
        (self.repo / "server.py").write_text(SERVER.format(mode=mode, delay=delay, pidfile=str(pidfile)),
                                             encoding="utf-8")
        (self.repo / "salt").write_text(str(self.n))
        self.git("add", "-A")
        self.git("commit", "-qm", mode)
        return self.git("rev-parse", "HEAD")

    def rows(self, event=None):
        try:
            rows = [json.loads(x) for x in su.LOG.read_text(encoding="utf-8").splitlines()]
        except OSError:
            return []
        return [r for r in rows if event is None or r.get("event") == event]

    def restart_updater(self):
        """What a restart of the board forgets: the process's memory, not the log."""
        su._blacklist.clear()
        su._timeouts.clear()

    def assert_nothing_left(self):
        self.assertEqual(list(self.scratch.glob("board-canary-*")), [])
        paths = [pathlib.Path(x[9:]).resolve() for x in self.git("worktree", "list", "--porcelain").splitlines()
                 if x.startswith("worktree ")]
        self.assertEqual(paths, [self.repo])
        for pidfile in self.pids.iterdir():
            pid = int(pidfile.read_text())
            if sys.platform == "win32":
                continue
            with self.assertRaises(ProcessLookupError, msg=f"child {pid} still running"):
                os.kill(pid, 0)

    def try_commit(self, target, now=None, deadline=1.5):
        with mock.patch.object(su, "canary_timeout", return_value=deadline):
            return su.apply(self.head, target, False, time.time() if now is None else now, False)

    def slow_pc(self, deadline=1.5):
        """Make every probe run out of time: a start that takes much longer than the deadline."""
        return self.release("slow-start", delay=30)

    # 1 + 7: a timed-out canary leaves the commit eligible and is tried again after the back-off
    def test_slow_start_leaves_commit_eligible_and_is_tried_again_after_backoff(self):
        target = self.slow_pc()
        with mock.patch.object(su, "TIMEOUT_BACKOFF", 100.0):
            t0 = time.time()
            self.assertEqual(self.try_commit(target, t0), "waiting")
            self.assert_nothing_left()
            self.assertFalse(su.rejected(target))
            self.assertEqual([r["event"] for r in self.rows()], ["canary-timeout"])
            self.assertTrue(self.rows("canary-timeout")[0]["why"].startswith("TimeoutError"))
            pids = len(list(self.pids.iterdir()))
            self.assertEqual(self.try_commit(target, time.time()), "waiting")     # inside the back-off: no launch
            self.assertEqual(len(list(self.pids.iterdir())), pids)
            self.assertEqual(len(self.rows("canary-timeout")), 1)
            self.assertGreater(su.retry_in(target, time.time()), 0)
            self.assertEqual(su.retry_in(target, time.time() + 101), 0)
            self.rewind(target, 101)
            self.assertEqual(self.try_commit(target), "waiting")                  # later look: launched again
            self.assertEqual(len(list(self.pids.iterdir())), pids + 1)
            self.assertEqual(len(self.rows("canary-timeout")), 2)
            self.assert_nothing_left()

    def rewind(self, target, seconds):
        """Move the last timeout into the past by rewriting its log row and the memory of this process."""
        rows = [json.loads(x) for x in su.LOG.read_text(encoding="utf-8").splitlines()]
        for r in rows:
            if r.get("new") == target and r.get("event") == "canary-timeout":
                r["ts"] -= seconds
        su.LOG.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        su._timeouts.clear()

    def test_stalled_http_response_is_a_timeout_not_a_bad_commit(self):
        target = self.release("stalled-http")
        self.assertEqual(self.try_commit(target), "waiting")
        self.assertFalse(su.rejected(target))
        self.assertEqual(len(self.rows("canary-timeout")), 1)
        self.assertEqual(self.rows("canary-failed"), [])
        self.assert_nothing_left()

    # 2: three timeouts hold with the slow-PC reason; counts survive a restart; another commit has its own budget
    def test_three_timeouts_hold_with_slow_pc_reason_across_restarts(self):
        target = self.slow_pc()
        other = self.slow_pc()
        with mock.patch.object(su, "TIMEOUT_BACKOFF", 100.0):
            for expected in ("waiting", "waiting", "held"):
                self.assertEqual(self.try_commit(target), expected)
                self.assert_nothing_left()
                self.restart_updater()
                self.rewind(target, 10_000)
            self.assertIn("too slow", su._s["why"])
            self.assertNotIn("failed its health check", su._s["why"])
            self.assertEqual(len(self.rows("canary-timeout")), 3)
            self.assertFalse(su.rejected(target))
            launched = len(list(self.pids.iterdir()))
            self.restart_updater()
            self.assertEqual(self.try_commit(target), "held")                      # held for good, no new launch
            self.assertEqual(len(list(self.pids.iterdir())), launched)
            self.assertIn("too slow", su._s["why"])
            self.assertEqual(self.try_commit(other), "waiting")                    # its own budget
            self.assertEqual(su.retry_in(other, time.time()) > 0, True)
            self.assert_nothing_left()

    # 3: content failures condemn, now and after a restart
    def test_content_failures_reject_the_commit_even_after_restart(self):
        for mode, why in (("http-error", "HTTP 500"), ("bad-text", "invalid page text"),
                          ("no-threads", "missing threads"), ("exit", "server exited")):
            with self.subTest(mode=mode):
                target = self.release(mode)
                self.assertEqual(self.try_commit(target, deadline=20), "held")
                self.assertIn(why, self.rows("canary-failed")[-1]["why"])
                self.assertTrue(su.rejected(target))
                self.restart_updater()
                self.assertTrue(su.rejected(target))
                self.assertEqual(su.apply(self.head, target, False, 0, False), "held")
                self.assertEqual([r for r in self.rows("canary-timeout") if r["new"] == target], [])
                self.assert_nothing_left()

    # 4: old timeout rows do not condemn; mixed logs still reject genuine failures
    def test_old_timeout_rows_do_not_reject_but_content_rows_do(self):
        for i, why in enumerate(("worktree: TimeoutExpired", "TimeoutError: health check timed out",
                                 "TimeoutError: timed out some stderr line")):
            su.log({"event": "canary-failed", "old": "a", "new": f"slow{i}", "why": why})
        su.log({"event": "canary-failed", "old": "a", "new": "bad", "why": "ValueError: /: HTTP 500"})
        su.log({"event": "canary-failed", "old": "a", "new": "slow0", "why": "RuntimeError: server exited (1)"})
        su.log({"event": "auto-rollback", "old": "rolled", "new": "x"})
        self.restart_updater()
        self.assertFalse(su.rejected("slow1"))
        self.assertFalse(su.rejected("slow2"))
        self.assertTrue(su.rejected("bad"))
        self.assertTrue(su.rejected("slow0"))                                       # one genuine failure is enough
        self.assertTrue(su.rejected("rolled"))

    # 5: checkout time is separate from probe time; a checkout failure never condemns the commit
    @unittest.skipIf(sys.platform == "win32", "needs a POSIX post-checkout hook")
    def test_slow_checkout_does_not_use_up_the_probe_deadline(self):
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.write_text("#!/bin/sh\nsleep 3\n")
        hook.chmod(0o755)
        target = self.release("good")
        started = time.monotonic()
        with mock.patch.object(su, "CANARY_SECONDS", 0.5):
            ok, why = su.canary_check(target, 2.5)     # the checkout alone (3 s) is longer than the probe's deadline
        self.assertTrue(ok, why)
        self.assertGreaterEqual(time.monotonic() - started, 3)
        self.assert_nothing_left()
        with mock.patch.object(su, "WORKTREE_SECONDS", 1.0):
            ok, why = su.canary_check(target, 8)
        self.assertFalse(ok)
        self.assertTrue(why.startswith("worktree: TimeoutExpired"), why)
        self.assertTrue(su.timed_out(why))
        self.assert_nothing_left()

    @unittest.skipIf(sys.platform == "win32", "needs a POSIX post-checkout hook")
    def test_checkout_failure_is_the_pcs_fault_and_is_retried(self):
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.write_text("#!/bin/sh\nsleep 5\n")
        hook.chmod(0o755)
        target = self.release("good")
        with mock.patch.object(su, "WORKTREE_SECONDS", 1.0), mock.patch.object(su, "TIMEOUT_BACKOFF", 100.0):
            self.assertEqual(su.apply(self.head, target, False, time.time(), False), "waiting")
        self.assertFalse(su.rejected(target))
        self.assertEqual(self.rows("canary-failed"), [])
        self.assertTrue(self.rows("canary-timeout")[0]["why"].startswith("worktree: TimeoutExpired"))
        self.assert_nothing_left()
        ok, why = su.canary_check("0" * 40, 5)         # a commit git cannot check out: still not the commit's verdict
        self.assertFalse(ok)
        self.assertTrue(su.pc_fault(why), why)
        self.assert_nothing_left()

    # 6: deadline selection and fresh reload
    def test_probe_deadline_follows_settings_with_a_floor(self):
        self.assertEqual(su.canary_timeout(), 12.0)                                 # no file
        cases = [("{not json", 12.0), ('{"self_update": "x"}', 12.0), ('{"self_update": {}}', 12.0),
                 ('{"self_update": {"canary_timeout_s": "90"}}', 12.0),
                 ('{"self_update": {"canary_timeout_s": true}}', 12.0),
                 ('{"self_update": {"canary_timeout_s": 3}}', 12.0),
                 ('{"self_update": {"canary_timeout_s": -5}}', 12.0),
                 ('{"self_update": {"canary_timeout_s": 45}}', 45.0),
                 ('{"self_update": {"canary_timeout_s": 90.5}}', 90.5)]
        for text, want in cases:
            with self.subTest(text=text):
                self.settings.write_text(text, encoding="utf-8")
                self.assertEqual(su.canary_timeout(), want)                         # read fresh, no restart
        example = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        self.assertIn("canary_timeout_s", example["self_update"])
        self.assertIn("_self_update", example)

    def test_raised_setting_lets_a_slow_start_pass(self):
        target = self.release("slow-start", delay=4)
        self.settings.write_text('{"self_update": {"canary_timeout_s": 30}}', encoding="utf-8")
        with mock.patch.object(su, "CANARY_SECONDS", 0.5):
            ok, why = su.canary_check(target)
        self.assertTrue(ok, why)
        self.assert_nothing_left()
        self.settings.write_text("{}", encoding="utf-8")
        ok, why = su.canary_check(target, 2)
        self.assertFalse(ok)
        self.assertTrue(su.timed_out(why), why)
        self.assert_nothing_left()


if __name__ == "__main__":
    unittest.main()
