"""A native Codex cloud turn that completes while Board holds board.db's write lock, then two restarts of the same
Board message: one submission, one relayed final answer, the guard completed once, the runs history unchanged by the
restarts, and the paid turn never submitted again. A page read over HTTP finishes while a writer holds the lock.
Real relay and provider processes, a real SQLite write lock; nothing is mocked."""
import hashlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing

from http_board import HTTPBoard

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROVIDER = r'''
import json, pathlib, sys, time
here = pathlib.Path(sys.argv[0]).resolve().parent
sys.stdin.read()
with (here / "submissions").open("a") as f:
    f.write("1\n")
print(json.dumps({"type": "thread.started", "thread_id": "remote"}), flush=True)
deadline = time.monotonic() + 60
while not (here / "go").exists() and time.monotonic() < deadline:
    time.sleep(0.05)
for event in ({"type": "turn.started"},
              {"type": "item.completed", "item": {"type": "agent_message", "text": "DONE: the one final answer"}},
              {"type": "turn.completed", "usage": {}}):
    print(json.dumps(event), flush=True)
'''


class CloudResultUnderWriteLock(unittest.TestCase):
    def setUp(self):
        self.data = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="board-cloud-lock-")))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        self.env.update(BOARD_DATA=str(self.data), BOARD_SETTINGS=str(self.data / "settings.json"))
        self.tools = self.data / "provider"
        self.tools.mkdir()
        script = self.tools / "codex.py"
        script.write_text(PROVIDER, encoding="utf-8")
        if os.name == "nt":
            codex = self.tools / "codex.cmd"
            codex.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            codex = self.tools / "codex"
            codex.write_text(f"#!{sys.executable}\n" + PROVIDER, encoding="utf-8")
            codex.chmod(0o755)
        guard = self.data / "cloud-requests" / hashlib.sha256(b"T5").hexdigest()
        self.cfg = self.data / "run.json"
        self.cfg.write_text(json.dumps(dict(
            thread="T5", message="m1", run="r1", request_guard=str(guard), stop_file=str(self.data / "stop"),
            cwd=str(self.data), codex=str(codex), session="", model="", environment="env", text="the work")), encoding="utf-8")
        subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); from board import store; store.flush()",
                        str(ROOT)], cwd=ROOT, env=self.env, check=True, capture_output=True, timeout=60)

    def relay(self):
        return subprocess.Popen([sys.executable, "-I", "board/runners/codex_cloud_runner.py", str(self.cfg)], cwd=ROOT, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")

    def runs(self):
        with closing(sqlite3.connect(self.data / "board.db")) as con:
            return con.execute("SELECT id, kind, state, rev, payload_json FROM runs ORDER BY id").fetchall()

    def guard_session(self):
        rows = [json.loads(r[4]) for r in self.runs() if r[1] == "guard" and r[2] == "active"]
        return rows[0].get("session") if rows else None

    def submissions(self):
        path = self.tools / "submissions"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def test_a_turn_completed_under_a_write_lock_is_recorded_once_and_never_submitted_again(self):
        proc = self.relay()
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.monotonic() + 60
        while self.guard_session() != "remote" and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.guard_session(), "remote")
        writer = sqlite3.connect(self.data / "board.db", timeout=5)
        try:
            writer.execute("BEGIN IMMEDIATE")              # Board is saving: the write lock is held
            (self.tools / "go").touch()                    # the remote turn completes now
            time.sleep(7)                                  # longer than one busy wait of board.db
            self.assertIsNone(proc.poll())                 # the relay still waits to record it, it did not give up
        finally:
            writer.rollback()
            writer.close()
        out, err = proc.communicate(timeout=60)
        events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        self.assertEqual(proc.returncode, 0, err + out)
        self.assertFalse([e for e in events if e.get("is_error")], out)
        self.assertEqual([e["item"]["text"] for e in events if "item" in e], ["DONE: the one final answer"])
        self.assertEqual(sum(e["type"] == "board.finished" for e in events), 1)
        self.assertEqual(self.submissions(), 1)
        history = self.runs()
        self.assertEqual(sorted((r[1], r[2]) for r in history), [("guard", "completed"), ("message", "completed")])
        for _restart in range(2):                          # the board restarts and launches the same message again
            again = self.relay()
            out, err = again.communicate(timeout=60)
            self.assertEqual(again.returncode, 1, err)
            self.assertIn("already collected", out)
            self.assertEqual(self.submissions(), 1)        # the paid turn is never submitted again
            self.assertEqual(self.runs(), history)         # and the history stays as it was


class ReadWhileWriterHoldsLock(HTTPBoard):
    def test_a_page_read_finishes_while_a_writer_holds_the_lock(self):
        writer = sqlite3.connect(self.data / "board.db", timeout=5)
        try:
            writer.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            _, raw = self.request("/api/threads?thread=T5")
            self.assertLess(time.monotonic() - started, 5)
            self.assertIn("T5", json.loads(raw)["threads"])
        finally:
            writer.rollback()
            writer.close()
