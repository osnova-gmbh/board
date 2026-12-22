"""After the board is killed between starting a run and saving it, the run goes on under init while the saved state
still has its message queued. At the next start the board finds the runs it started by their mark (Linux /proc):
the one its thread waits for is adopted as that thread's run (no second reviewer beside it, its answer is read), and
one the board can't take (its thread is done or gone) is stopped. Real server.py, real processes, real restart."""
import json
import os
import pathlib
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from provider_environment import isolate_provider_discovery

TOKEN = "0123456789abcdef"
STAND_IN = r'''
import json, os, pathlib, sys, time
pathlib.Path(os.environ["CALLS_DIR"], f"call-{os.getpid()}.json").write_text(json.dumps(sys.argv[1:]))
if "--version" in sys.argv or "--help" in sys.argv:
    print("1.0.0"); sys.exit(0)
if "--output-format" in sys.argv and sys.argv[sys.argv.index("--output-format") + 1] == "json":
    print(json.dumps({"type": "result", "result": "ok", "is_error": False})); sys.exit(0)
time.sleep(300)
'''
ORPHAN = r'''
import json, pathlib, sys, time
done = pathlib.Path(sys.argv[1])
print(json.dumps({"type": "system", "subtype": "init", "session_id": "orphan-session"}), flush=True)
while not done.exists():
    time.sleep(0.1)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": "Read the diff.\nVERDICT: approve\nMUST FIX: nothing"}), flush=True)
'''


@unittest.skipUnless(sys.platform.startswith("linux"), "runs are found by their mark in /proc (Linux)")
class OrphanRunsAtStart(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-orphans-"))
        self.data = self.tmp / "data"
        (self.data / "runtime").mkdir(parents=True)
        (self.data / "logs").mkdir()
        (self.data / "runtime" / "agent-mark").write_text(TOKEN, encoding="utf-8")     # this board's part of the mark
        self.calls = self.tmp / "calls"
        self.calls.mkdir()
        repo = self.tmp / "repo"
        repo.mkdir()
        for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "init", "--allow-empty"]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *cmd], cwd=repo, check=True,
                           capture_output=True)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (self.tmp / "stand_in.py").write_text(STAND_IN, encoding="utf-8")
        for name in ("claude", "agy"):
            exe = bin_dir / name
            exe.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(self.tmp / "stand_in.py"))} "$@"\n',
                           encoding="utf-8")
            exe.chmod(0o755)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        isolate_provider_discovery(self.env, self.tmp)
        self.env.update(BOARD_DATA=str(self.data), BOARD_PORT=str(self.port), BOARD_NO_BROWSER="1", BOARD_CLEANUP="0",
                        BOARD_SELF_UPDATE="0", BOARD_SETTINGS=str(self.tmp / "settings.json"),
                        BOARD_AUTHORITY=str(self.tmp / "authority.md"), BOARD_CLAUDE=str(bin_dir / "claude"),
                        BOARD_AGY=str(bin_dir / "agy"), CALLS_DIR=str(self.calls))
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        review = {"kind": "review", "reviewOf": "T5", "reviewKind": "quality", "driver": "board", "cwd": str(repo),
                  "goal": "independent quality review of T5", "engine": "claude", "mode": "plan"}
        # the state as saved just before the reviewer's start: its thread made, its message queued, no run yet
        state = {"threads": {
            "T5": {"id": "T5", "title": "work", "goal": "g", "status": "working", "run": "idle", "driver": "board",
                   "cwd": str(repo), "engine": "antigravity", "waitingReview": "T06", "latestReview": {"quality": "T06"}},
            "T06": {**review, "id": "T06", "title": "quality review", "status": "working", "run": "idle"},
            "T07": {**review, "id": "T07", "title": "an old review", "status": "done", "run": "idle", "reviewDone": True}},
            "messages": [
                {"id": "w1", "thread": "T5", "text": "do", "state": "answered", "answer": "done\nGOAL REACHED: yes",
                 "at": "2026-12-22T10:00:00Z"},
                {"id": "q1", "thread": "T06", "text": "Independent quality review of T5", "state": "queued",
                 "review": "quality", "at": "2026-12-22T10:01:00Z"}],
            "permissions": []}
        (self.data / "state.json").write_text(json.dumps(state), encoding="utf-8")
        self.procs = []
        self.server = None
        self.addCleanup(self.cleanup)

    def cleanup(self):
        if self.server and self.server.poll() is None:
            self.server.kill()
            self.server.wait(timeout=30)
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=10)
        for f in self.calls.glob("call-*.json"):
            try:
                os.kill(int(f.stem.split("-")[1]), signal.SIGKILL)
            except OSError:
                pass

    def orphan(self, tid, run):
        """A run this board started for tid, writing into its log, in a session of its own, outside the board."""
        env = {**self.env, "BOARD_AGENT_RUN": f"{TOKEN}:{tid}", "BOARD_RUN_THREAD": tid}
        log = self.data / "logs" / f"{tid}-{run}.jsonl"
        with open(log, "w", encoding="utf-8") as out:
            p = subprocess.Popen([sys.executable, "-I", "-c", ORPHAN, str(self.tmp / f"finish-{tid}")], stdout=out,
                                 stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, start_new_session=True)
        self.procs.append(p)
        return p

    def snapshot(self):
        code = ("import json,sys; sys.path.insert(0,sys.argv[1]); from board.db import SqliteBoardStore; "
                "from pathlib import Path; print(json.dumps(SqliteBoardStore(Path(sys.argv[2])).read_state()))")
        out = subprocess.run([sys.executable, "-B", "-I", "-c", code, str(ROOT), str(self.data / "board.db")], env=self.env,
                             capture_output=True, text=True, timeout=60, check=True)
        return json.loads(out.stdout)

    def decisions(self):
        return [json.loads(line) for path in self.data.glob("decisions*.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def reviewer_calls(self):
        """Every reviewer the board itself started (a stream-json run, not a version probe or a one-shot question)."""
        calls = [json.loads(f.read_text(encoding="utf-8")) for f in self.calls.glob("call-*.json")]
        return [c for c in calls if "--version" not in c and "--help" not in c and "json" not in c]

    def until(self, check, what, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            got = check()
            if got:
                return got
            time.sleep(0.2)
        self.fail(f"{what}; server log:\n" + (self.tmp / "server.log").read_text(errors="replace")[-4000:])

    def test_a_reviewer_the_saved_state_never_heard_of_is_adopted_and_strays_are_stopped(self):
        reviewer = self.orphan("T06", "a1b2c3d4")
        done_thread = self.orphan("T07", "b2c3d4e5")
        gone_thread = self.orphan("T99", "c3d4e5f6")
        time.sleep(0.5)
        with open(self.tmp / "server.log", "w", encoding="utf-8") as log:
            self.server = subprocess.Popen([sys.executable, "-I", str(ROOT / "server.py")], env=self.env, stdout=log,
                                           stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

        def healthy():
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/health", timeout=2) as r:
                    return r.status == 200
            except OSError:
                return False
        self.until(healthy, "the board did not come up")
        # the run the review thread waits for is its run now, with the message it was started for
        state = self.until(lambda: (lambda s: s if s["threads"]["T06"].get("run") == "running" else None)(self.snapshot()),
                           "the orphaned reviewer was not adopted")
        t = state["threads"]["T06"]
        self.assertEqual((t["pid"], t["runId"]), (reviewer.pid, "a1b2c3d4"))
        self.assertEqual(next(m for m in state["messages"] if m["id"] == "q1")["state"], "running")
        adopted = [d for d in self.decisions() if d.get("decision") == "run-adopted"]
        self.assertEqual([(d["thread"], d["pid"]) for d in adopted], [("T06", reviewer.pid)])
        # the runs no thread can take are stopped, with a reason each
        self.assertEqual(done_thread.wait(timeout=30), -signal.SIGTERM)
        self.assertEqual(gone_thread.wait(timeout=30), -signal.SIGTERM)
        stopped = {d["thread"]: d["reason"] for d in self.decisions() if d.get("decision") == "orphan-run-stopped"}
        self.assertEqual(set(stopped), {"T07", "T99"})
        self.assertIn("is done", stopped["T07"])
        self.assertIn("is gone", stopped["T99"])
        self.assertIsNone(reviewer.poll())
        time.sleep(3)
        self.assertEqual(self.reviewer_calls(), [], "a second reviewer was started beside the adopted one")
        # the adopted run is read as the thread's own: its answer arrives when it ends
        (self.tmp / "finish-T06").write_text("x", encoding="utf-8")
        self.assertEqual(reviewer.wait(timeout=30), 0)
        state = self.until(lambda: (lambda s: s if next(m for m in s["messages"] if m["id"] == "q1")["state"] == "answered"
                                    else None)(self.snapshot()), "the adopted run's answer was not read")
        self.assertIn("VERDICT: approve", next(m for m in state["messages"] if m["id"] == "q1")["answer"])
        self.assertEqual(self.reviewer_calls(), [])


if __name__ == "__main__":
    unittest.main()
