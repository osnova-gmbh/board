"""The relay against a real server and real processes: the board names the caller from the connection (board/peers.py),
and scripts/relay.py signs with the real key file. The user's own process (not a board run) is accepted; the same script
started by a run the board started (a thread's agent, the orchestrator's run) is refused, key and all.
Run:  python -I tests\\test_relay_live.py
"""
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-relay-live-"))
with socket.socket() as _s:
    _s.bind(("127.0.0.1", 0))
    PORT = _s.getsockname()[1]
_before = os.environ.get("BOARD_PORT")           # the port is this file's alone: other files must not inherit it
os.environ["BOARD_DATA"], os.environ["BOARD_PORT"] = str(TMP), str(PORT)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, peers, relay, store, web
assert config.DATA == TMP and config.PORT == PORT
if _before is None:
    os.environ.pop("BOARD_PORT", None)
else:
    os.environ["BOARD_PORT"] = _before

SCRIPT = str(HERE / "scripts" / "relay.py")


def call(*args, body=None):
    """scripts/relay.py as a program: (exit code, output)."""
    out = subprocess.run([sys.executable, SCRIPT, "--port", str(PORT), "--data", str(TMP), *args],
                         capture_output=True, text=True, timeout=60)
    return out.returncode, out.stdout + out.stderr


@unittest.skipUnless(peers.SUPPORTED, "the board can't name callers on this system")
class Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        relay.key()
        cls.server = ThreadingHTTPServer(("127.0.0.1", PORT), web.H)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        store.state["threads"] = {tid: {"id": tid, "title": "the work", "engine": "claude", "driver": "board", "run": "idle",
                                        "status": "need", "cwd": str(TMP), "updated": store.now()} for tid in ("T5", "ORCH")}
        store.state["messages"] = []
        self.logged = []
        for patch in (mock.patch.object(store, "save_and_push"),
                      mock.patch.object(store, "log_decision", side_effect=self.logged.append)):
            patch.start()
            self.addCleanup(patch.stop)

    def rename(self, title="renamed"):
        return call("post", "/api/threads/rename", json.dumps({"thread": "T5", "title": title}))

    def as_a_run(self, tid):
        """Run the script as the child of a process the board registers as thread tid's run."""
        code = ("import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:], capture_output=True, text=True).returncode)")
        cmd = [sys.executable, SCRIPT, "--port", str(PORT), "--data", str(TMP), "post", "/api/threads/rename",
               json.dumps({"thread": "T5", "title": "by an agent"})]
        root = subprocess.Popen([sys.executable, "-c", code, *cmd])
        store.procs[tid] = root
        self.addCleanup(store.procs.pop, tid, None)
        self.assertEqual(root.wait(timeout=60) != 0, True, "the agent's call was refused")

    def test_the_users_own_process_is_accepted(self):
        status, out = self.rename()
        self.assertEqual(status, 0, out)
        self.assertEqual(store.state["threads"]["T5"]["title"], "renamed")
        [entry] = [e for e in self.logged if e["decision"] == "relayed"]
        self.assertEqual((entry["via"], entry["message"]), ("claude-desktop", "/api/threads/rename"))

    def test_a_driver_holding_only_its_own_key_is_accepted(self):
        status, key = call("driver-key", "remote-agent")
        self.assertEqual(status, 0, key)
        self.assertEqual(key.strip(), relay.driver_key("remote-agent"))
        env = {**os.environ, "BOARD_RELAY_DRIVER_KEY": key.strip()}
        out = subprocess.run([sys.executable, SCRIPT, "--port", str(PORT), "--data", str(TMP / "nowhere"), "--via",
                              "remote-agent", "post", "/api/threads/rename", json.dumps({"thread": "T5", "title": "remote"})],
                             capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(store.state["threads"]["T5"]["title"], "remote")
        self.assertEqual([e["via"] for e in self.logged if e["decision"] == "relayed"], ["remote-agent"])
        # the same key under another name is no good
        bad = subprocess.run([sys.executable, SCRIPT, "--port", str(PORT), "--data", str(TMP / "nowhere"), "--via",
                              "claude-desktop", "post", "/api/threads/rename", json.dumps({"thread": "T5", "title": "x"})],
                             capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(store.state["threads"]["T5"]["title"], "remote")

    def test_the_same_script_started_by_a_threads_run_is_refused(self):
        self.as_a_run("T5")
        self.assertEqual(store.state["threads"]["T5"]["title"], "the work")
        refused = [e for e in self.logged if e["decision"] == "agent-refused"]
        self.assertTrue(refused and "relay signature" in refused[-1]["message"], self.logged)
        self.assertEqual(refused[-1]["thread"], "T5")
        self.assertFalse([e for e in self.logged if e["decision"] == "relayed"])

    def test_and_by_the_orchestrators_run(self):
        self.as_a_run("ORCH")
        self.assertEqual(store.state["threads"]["T5"]["title"], "the work")
        refused = [e for e in self.logged if e["decision"] == "agent-refused"]
        self.assertTrue(refused and refused[-1]["thread"] == "ORCH", self.logged)

    def test_a_request_without_the_signature_is_a_sender_the_board_cant_name(self):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/threads/rename", method="POST",
                                     data=json.dumps({"thread": "T5", "title": "stranger"}).encode(),
                                     headers={"Origin": f"http://127.0.0.1:{PORT}"})
        with self.assertRaises(urllib.error.HTTPError) as got:
            urllib.request.urlopen(req)  # noqa: S310 -- a fixed http://127.0.0.1 address
        self.assertEqual(got.exception.code, 403)
        self.assertEqual(store.state["threads"]["T5"]["title"], "the work")

    def test_a_non_ascii_signature_gets_an_answer_not_a_dropped_connection(self):
        good = relay.sign(relay.driver_key("claude-desktop"), "claude-desktop", "POST", "/api/threads/rename", b"{}")
        header = good.rsplit(".", 1)[0] + "." + "é" * 64
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/threads/rename", method="POST", data=b"{}",
                                     headers={"Origin": f"http://127.0.0.1:{PORT}", relay.HEADER: header})
        with self.assertRaises(urllib.error.HTTPError) as got:
            urllib.request.urlopen(req)  # noqa: S310 -- a fixed http://127.0.0.1 address
        self.assertEqual(got.exception.code, 403)
        self.assertIn("refused", got.exception.read().decode())

    def test_a_message_to_a_thread_arrives_as_the_users_relayed_words(self):
        with mock.patch("board.runs.start_run") as started:
            status, out = call("send", "T5", "Fix the findings, then report.")
        self.assertEqual(status, 0, out)
        m = store.state["messages"][-1]
        self.assertEqual((m["text"], m["relay"], m.get("from_agent")), ("Fix the findings, then report.", "claude-desktop", None))
        started.assert_called_once()


if __name__ == "__main__":
    unittest.main()
