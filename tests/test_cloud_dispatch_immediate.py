"""Cloud runs start their sessions at once: no board-wide queue that grows with the number of threads or retries.

19 Dec 2026: with about 37 active cloud threads, the shared launch file's "next" drifted 65 minutes ahead (30 s per
claimed slot), runs waiting for it were closed as silent, and every retry claimed one more slot further out. The
owner's rule: dispatch immediately; at most a few seconds of burst smoothing; a 429 backs off only the run that met it;
a stale far-future launch time is healed, not obeyed.

Real processes and a real launch file with its lock (cloud_runner.launch_slot), real relay.py runs against a local
HTTP server. Run: python -I -m pytest tests/test_cloud_dispatch_immediate.py -q
"""
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import typing
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from board.runners import cloud_runner

CLAIM = ("import json,sys,time\n"
         "sys.path.insert(0, sys.argv[1])\n"
         "from board.runners import cloud_runner\n"
         "cloud_runner.emit = lambda ev: None\n"
         "cloud_runner.launch_slot(sys.argv[2])\n"
         "print(time.time(), flush=True)\n")


def stale_file(folder, ahead=3900.0):
    """A launch file as the 19 Dec board left it: next, one claimed slot and a rate limit all an hour ahead."""
    path = pathlib.Path(folder) / "cloud-launches.json"
    at = time.time() + ahead
    path.write_text(json.dumps({"next": at, "slots": {"dead-run": at}, "limited": at}), encoding="utf-8")
    return path


class Dispatch(unittest.TestCase):
    def test_twenty_runs_reach_session_creation_within_seconds_even_from_a_stale_queue(self):
        folder = tempfile.mkdtemp(prefix="launch-")
        path = stale_file(folder)
        start = time.time()
        procs = [subprocess.Popen([sys.executable, "-I", "-c", CLAIM, str(HERE), str(path)],
                                  stdout=subprocess.PIPE, text=True) for _ in range(20)]
        reached = [float(p.communicate(timeout=120)[0].strip()) for p in procs]
        self.assertTrue(all(p.returncode == 0 for p in procs))
        spread = max(reached) - start
        # 20 x LAUNCH_GAP of smoothing plus process start-up: seconds, never the hour the stale file named
        self.assertLess(spread, 20 * cloud_runner.LAUNCH_GAP + 30, f"last run reached creation after {spread:.1f} s")
        state = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(state["limited"], 0.0)
        self.assertNotIn("dead-run", state["slots"])
        self.assertLess(state["next"], time.time() + 5)

    def test_spacing_does_not_grow_with_dead_runs_or_retries(self):
        folder = tempfile.mkdtemp(prefix="launch-")
        path = pathlib.Path(folder) / "cloud-launches.json"
        now = time.time()
        # 200 claims left behind by runs that died (each would have added LAUNCH_GAP before the fix)
        dead = {f"dead-{i}": now + i * 0.01 for i in range(200)}
        path.write_text(json.dumps({"next": now, "slots": dead, "limited": 0.0}), encoding="utf-8")
        state = cloud_runner._recount(json.loads(path.read_text(encoding="utf-8")), now)
        self.assertLess(state["next"] - now, 200 * 0.01 + cloud_runner.LAUNCH_GAP + 1)

    def test_a_429_backs_off_only_the_run_that_met_it(self):
        """The run that met "Try again in 300s" waits the 300 s out (on a fake clock) without giving up, while another
        run claims its slot at once on the same launch file."""
        folder = tempfile.mkdtemp(prefix="launch-")
        path = str(pathlib.Path(folder) / "cloud-launches.json")
        answers = iter(['HTTP 429\n{"error": "Trigger creation rate limit reached. Try again in 300s"}',
                        'HTTP 200\n{"id": "trig_1", "session_id": "session_1"}'])
        events, creates = [], []
        fake = [time.time()]
        release = threading.Event()                              # the backing-off run waits until the other claimed

        def nap(s):
            release.wait(60)
            fake[0] += s

        def remote(claude, inp, timeout=240):
            creates.append(fake[0])
            return next(answers)
        backoff_started = threading.Event()

        def emit(ev):
            events.append(ev)
            if ev.get("why") == "rate limit":
                backoff_started.set()
        saved = {n: getattr(cloud_runner, n) for n in ("remote", "say", "emit", "nap", "clock")}
        self.addCleanup(lambda: [setattr(cloud_runner, n, f) for n, f in saved.items()])
        cloud_runner.remote, cloud_runner.say, cloud_runner.emit = remote, lambda text: None, emit
        cloud_runner.nap, cloud_runner.clock = nap, lambda: fake[0]
        other = {}

        def blocked_run():
            other["answer"] = cloud_runner.create({"claude": "claude", "launch_file": path}, {"events": []})
        t = threading.Thread(target=blocked_run)
        t.start()
        self.assertTrue(backoff_started.wait(30), "the 429 run never started its back-off")
        # while that run backs off, another run claims its slot at once
        t0 = time.time()
        subprocess.run([sys.executable, "-I", "-c", CLAIM, str(HERE), path], check=True, timeout=60,
                       capture_output=True)
        self.assertLess(time.time() - t0, 15, "a 429 on one run held another run back")
        state = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        self.assertEqual(state.get("limited", 0.0), 0.0, "a 429 pushed the launch time out for every run")
        release.set()
        t.join(timeout=60)
        self.assertFalse(t.is_alive())
        self.assertEqual(other.get("answer", {}).get("session_id"), "session_1", "the run gave up")
        self.assertEqual(len(creates), 2, "the run burnt tries before the named wait was over")
        self.assertGreaterEqual(creates[1] - creates[0], 300, "the run tried again before the cloud's 300 s")
        waits = [e for e in events if e.get("type") == "board.waiting" and e.get("why") == "rate limit"]
        self.assertTrue(waits, "the backing-off run never said it was alive")
        self.assertTrue(all(e["until"] - creates[0] <= cloud_runner.MAX_WAIT for e in waits))

    def test_a_stale_far_future_launch_time_is_healed(self):
        now = time.time()
        state = cloud_runner._recount({"next": now + 3900, "slots": {"x": now + 3900}, "limited": now + 3900}, now)
        self.assertEqual(state["limited"], 0.0)
        self.assertEqual(state["slots"], {})
        self.assertLessEqual(state["next"], now)


class Capture(http.server.BaseHTTPRequestHandler):
    got: typing.ClassVar[list] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        Capture.got.append((self.path, body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *args):
        pass


class RelayCli(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Capture)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.data = pathlib.Path(tempfile.mkdtemp(prefix="relay-data-"))
        (self.data / "runtime").mkdir()
        (self.data / "runtime" / "relay-key").write_text("k" * 64, encoding="utf-8")
        Capture.got = []

    def relay(self, path, stdin: bytes):
        env = {**os.environ, "PYTHONIOENCODING": "cp1252"}            # a Windows console's code page
        env.pop("BOARD_RELAY_DRIVER_KEY", None)
        return subprocess.run([sys.executable, "-I", str(HERE / "scripts" / "relay.py"), "--data", str(self.data),
                               "--port", str(self.server.server_address[1]), "post", path, "-"],
                              input=stdin, capture_output=True, env=env, timeout=60)

    def test_a_body_from_standard_input_keeps_its_umlauts(self):
        text = "Einschließlich Prüfung der Größe"
        r = self.relay("/api/threads/new", json.dumps({"first_message": text}, ensure_ascii=False).encode("utf-8"))
        self.assertEqual(r.returncode, 0, r.stderr)
        path, body = Capture.got[-1]
        self.assertEqual(path, "/api/threads/new")
        self.assertEqual(json.loads(body)["first_message"], text)
        self.assertNotIn("\ufffd", json.loads(body)["first_message"])

    def test_a_path_without_its_slash_or_rewritten_by_git_bash_still_reaches_the_board(self):
        for given in ("api/threads/new", "C:/Program Files/Git/api/threads/new"):
            with self.subTest(given=given):
                r = self.relay(given, b'{"title": "x"}')
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(Capture.got[-1][0], "/api/threads/new")
        r = self.relay("/etc/passwd", b"{}")
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
