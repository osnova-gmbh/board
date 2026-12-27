"""Threads an older board left in needs-you after an outage (board/parked.py), on a real board start: a board process
(server.py) on its own BOARD_DATA and port, seeded with one parked thread per old ending plus a held one, a Codex cloud
one whose request guard still holds and one that matches nothing. The Claude CLI is the stand-in
(tests/fixtures/continuity/fake_claude.py, BOARD_CLAUDE): it records every run it is started for. No real engine runs a
message here: every restart goes to Claude, the next engine of the order, and Antigravity is marked out.
No engine of the machine's can be found by the board (only the stand-in), every run works in the test's own folder,
and on Linux the board and everything it starts end with the test, also when the test process is killed outright
(SUPERVISOR).
"""
import hashlib
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
sys.path.insert(0, str(HERE / "tests"))
import stand_in
from provider_environment import isolate_provider_discovery

CAPACITY = ("the run ended with an error: Antigravity Remote Agents reached its running-environment limit; "
            "stop an unused cloud environment and retry.")
HANDOFF_ASK = ("The orchestrator left this handoff unresolved after three review rounds: the run broke off 4 times in a "
               "row. Please decide how to continue; no run or explicit wait was started.")
RECOVERED = ("TH", "TC", "TO", "TX")
UNTOUCHED = ("THELD", "TD", "TN")

# Between the test and its board (Linux): the board runs as this process's child, and everything the board starts or
# leaves behind comes here as well (a child subreaper). It ends them all when the test closes its stdin or is gone
# (its end of the pipe closes even when it is killed outright and runs no cleanup), or when the board exits. Exit
# status 3: something survived.
SUPERVISOR = r'''
import ctypes, os, pathlib, signal, subprocess, sys, threading, time
if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0):         # PR_SET_CHILD_SUBREAPER
    raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER")
owner_gone = threading.Event()

def watch_owner():
    sys.stdin.buffer.read()
    owner_gone.set()

threading.Thread(target=watch_owner, daemon=True).start()
board = subprocess.Popen([sys.executable, "-I", sys.argv[1]], cwd=sys.argv[2], stdin=subprocess.DEVNULL)

def children():
    found = []
    for entry in pathlib.Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1]) == os.getpid():
                    found.append(int(entry.name))
            except (OSError, ValueError, IndexError):
                pass
    return found

try:
    while not owner_gone.wait(0.2) and board.poll() is None:
        pass
finally:
    code = board.poll()
    deadline = time.monotonic() + 15
    while children() and time.monotonic() < deadline:
        for pid in children():
            try:
                os.killpg(pid, signal.SIGKILL) if os.getpgid(pid) == pid else os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        while True:
            try:
                if not os.waitpid(-1, os.WNOHANG)[0]:
                    break
            except ChildProcessError:
                break
        time.sleep(0.02)
    left = children()
    print(f"supervisor: board {'stopped' if code is None else f'exited with {code}'}, left {left}", flush=True)
sys.exit(3 if left else 0 if owner_gone.is_set() else 1)
'''


def stamp(ahead_s=0.0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + ahead_s))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ParkedRecoveryOnStart(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="board-parked-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.data = self.root / "data"
        self.fake = self.root / "fake"
        ctl = self.root / "fake-claude.json"
        ctl.write_text(json.dumps({"dir": str(self.fake)}), encoding="utf-8")
        settings = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        settings["agents"] = "claude"
        settings["continuity"] = {"enabled": True, "wait_minutes": 0, "return": "stay",
                                  "order": {"work": ["antigravity", "claude"], "orch": ["claude"], "decider": ["claude"],
                                            "review": ["claude"], "probe": ["claude"]}}
        (self.root / "board-settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.port = free_port()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        isolate_provider_discovery(self.env, self.root)      # no engine of the machine's: the stand-in alone below
        found = [name for name in ("claude", "codex", "agy", "pi", "gemini") if shutil.which(name, path=self.env["PATH"])]
        self.assertEqual(found, [], "an engine of the machine's is on the board's PATH")
        self.env["HOME"] = str(self.root / "home")
        tmp = self.root / "tmp"                              # the board's own temporary folders (its summaries' runs)
        tmp.mkdir()
        self.env.update(TMPDIR=str(tmp), TEMP=str(tmp), TMP=str(tmp))
        self.env.update(BOARD_PORT=str(self.port), BOARD_DATA=str(self.data), BOARD_NO_BROWSER="1",
                        BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0", BOARD_SETTINGS=str(self.root / "board-settings.json"),
                        BOARD_AUTHORITY=str(self.root / "authority.md"),
                        BOARD_CLAUDE=stand_in.make_claude(self.root / "bin"), FAKE_CLAUDE_CTL=str(ctl))
        self.seed()

    # ---- the seeded board ----------------------------------------------------------------------------------------

    def repo(self, tid):
        d = self.root / "work" / tid
        d.mkdir(parents=True)
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "test@example.invalid"],
                    ["git", "config", "user.name", "test"], ["git", "commit", "-q", "--allow-empty", "-m", "start"]):
            subprocess.run(cmd, cwd=d, check=True, capture_output=True)
        return str(d)

    def seed(self):
        threads, messages = {}, []

        def parked(tid, needs, msg, **kw):
            threads[tid] = {"id": tid, "title": f"parked {tid}", "goal": "g", "status": "need", "run": "idle",
                            "driver": "board", "engine": "antigravity", "cwd": self.repo(tid), "needs": needs,
                            "options": [{"label": "continue", "text": "Continue.", "rec": True}], "updated": stamp(-7200),
                            **kw}
            messages.append({"id": f"m-{tid}", "thread": tid, "text": f"Fix the parser. TOKEN-{tid}", "at": stamp(-7300),
                             "state": "failed", "answeredAt": stamp(-7200), "principal": "user", **msg})

        parked("TH", HANDOFF_ASK, {"answer": "the run broke off"},
               lastDecision={"kind": "ask-user", "source": "rule", "at": stamp(-7000), "reason": HANDOFF_ASK})
        parked("TC", "", {"answer": CAPACITY})
        parked("TO", "Blocked on external outage/limit (quota spent). Start it with a button, retry, or move it to done.",
               {"answer": "the run ended with an error: Quota exceeded for quota metric", "account": "quota"})
        parked("TX", "Every engine in your work order failed within 6 h, the last with usage limit on antigravity. "
                     "Retry it, or move it to done?", {"answer": "You've hit your limit", "limit": "unknown time"},
               chainExhausted={"at": stamp(-7200), "msg": "m-TX",
                               "why": "every engine in your work order failed within 6 h, the last with usage limit on "
                                      "antigravity"})
        parked("THELD", "Blocked on external outage/limit (quota spent). Start it with a button, retry, or move it to done.",
               {"answer": "the run ended with an error: Quota exceeded for quota metric", "account": "quota"},
               hold={"by": "user", "why": "leave it", "at": stamp(-7000)})
        parked("TD", "Cloud request unresolved: the remote turn may still be running. Submission is blocked until a "
                     "supported observer verifies a matching remote result.", {"answer": "the run ended"},
               engine="codex", cloud=True, cloudProvider="codex")
        # a question of the user's on an answer they have seen: nothing of the board's own picks it up either
        parked("TN", "Which database should it use: Postgres or SQLite?",
               {"answer": "DONE: most of it\nNEEDS YOU: Postgres or SQLite?", "state": "answered",
                "answeredAt": stamp(-8 * 86400)}, engine="claude",
               lastDecision={"kind": "ask-user", "source": "rule", "at": stamp(-7000),
                             "reason": "Which database should it use: Postgres or SQLite?"})
        # the orchestrator works in the test's own folder too, never in the checkout the board runs from
        orch = self.root / "orch"
        orch.mkdir()
        threads["ORCH"] = {"id": "ORCH", "title": "orchestrator", "goal": "oversee the board's threads", "status": "need",
                           "run": "idle", "driver": "board", "cwd": str(orch), "updated": stamp(-7200)}
        # TD's cloud-request guard still holds (a legacy guard folder: active, fail closed)
        tid_hash = hashlib.sha256(b"TD").hexdigest()
        (self.data / "cloud-requests" / tid_hash).mkdir(parents=True)
        state = {"threads": threads, "messages": messages, "permissions": [],
                 "accounts": {"antigravity": {"kind": "quota", "until": stamp(6 * 3600), "at": stamp(-7200), "when": "",
                                              "gen": 1}}}
        seed = self.root / "seed.json"
        seed.write_text(json.dumps(state), encoding="utf-8")
        code = ("import json,sys,pathlib; sys.path.insert(0, sys.argv[1])\n"
                "from board import store\n"
                "store.state.clear(); store.state.update(json.loads(pathlib.Path(sys.argv[2]).read_text(encoding='utf-8')))\n"
                "store.flush(cache=False)\n")
        subprocess.run([sys.executable, "-I", "-c", code, str(HERE), str(seed)], env=self.env, check=True,
                       capture_output=True, text=True, timeout=120)

    # ---- the board process ---------------------------------------------------------------------------------------

    def start(self):
        log = open(self.root / "server.log", "a", encoding="utf-8")
        self.addCleanup(log.close)
        flags = 0x00000200 if os.name == "nt" else 0          # CREATE_NEW_PROCESS_GROUP
        if sys.platform.startswith("linux"):
            # the supervisor's stdin: closing it (or the test's end) ends the board and all it started
            cmd, stdin = [sys.executable, "-I", "-c", SUPERVISOR, str(HERE / "server.py"), str(HERE)], subprocess.PIPE
        else:
            cmd, stdin = [sys.executable, "-I", str(HERE / "server.py")], subprocess.DEVNULL
        proc = subprocess.Popen(cmd, cwd=str(HERE), env=self.env,
                                stdout=log, stderr=subprocess.STDOUT, stdin=stdin, creationflags=flags,
                                start_new_session=os.name != "nt")
        self.addCleanup(self.stop, proc)
        end = time.time() + 90
        while time.time() < end:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    return proc
            self.assertIsNone(proc.poll(), (self.root / "server.log").read_text(encoding="utf-8")[-3000:])
            time.sleep(0.5)
        self.fail("the board did not come up: " + (self.root / "server.log").read_text(encoding="utf-8")[-3000:])

    def stop(self, proc):
        """Ends the board and everything it started (its runners and the stand-in's processes)."""
        if proc.stdin is not None:
            # Linux: the supervisor ends the board and everything it started, and says whether anything survived
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        if os.name == "nt":
            find = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*"
                    + str(self.root).replace("'", "''") + "*' } | ForEach-Object { $_.ProcessId }")
            left = subprocess.run(["powershell", "-NoProfile", "-Command", find], capture_output=True, text=True).stdout
            for pid in left.split():
                subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True)
        self.assertNotEqual(proc.returncode, 3, "processes the board started outlived it: "
                            + (self.root / "server.log").read_text(encoding="utf-8", errors="replace")[-3000:])

    # ---- what happened -------------------------------------------------------------------------------------------

    def state(self):
        code = ("import json,sys,pathlib; sys.path.insert(0, sys.argv[1])\n"
                "from board.db import SqliteBoardStore\n"
                "print(json.dumps(SqliteBoardStore(pathlib.Path(sys.argv[2])).read_state()))")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(HERE), str(self.data / "board.db")], env=self.env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def decisions(self, kind):
        f = self.data / "decisions.jsonl"
        rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.is_file() else []
        return [r for r in rows if r.get("decision") == kind]

    def runs_for(self, tid):
        f = self.fake / "calls.jsonl"
        rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.is_file() else []
        # (an independent review of the restarted run's answer runs in the same folder: not a restart)
        return [r for r in rows if r["kind"] == "run" and f"TOKEN-{tid}" in r["text"]
                and "INDEPENDENT reviewer" not in r["text"]
                and pathlib.Path(r["cwd"]).resolve() == (self.root / "work" / tid).resolve()]

    def stray_runs(self):
        """The folders of runs the stand-in was started for outside this test's own folder (the checkout's, say)."""
        f = self.fake / "calls.jsonl"
        rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.is_file() else []
        root = self.root.resolve()
        return [r["cwd"] for r in rows
                if pathlib.Path(r["cwd"]).resolve() != root and root not in pathlib.Path(r["cwd"]).resolve().parents]

    def wait_for(self, fn, secs, what):
        end = time.time() + secs
        while time.time() < end:
            if fn():
                return
            time.sleep(1)
        self.fail(f"timed out: {what}; server log: "
                  + (self.root / "server.log").read_text(encoding="utf-8", errors="replace")[-3000:])

    def test_parked_threads_restart_once_on_the_next_engine_and_a_second_start_changes_nothing(self):
        before = self.state()
        proc = self.start()
        self.wait_for(lambda: all(self.runs_for(tid) for tid in RECOVERED), 180,
                      "every recovered thread's message to run on claude")
        self.wait_for(lambda: all(self.state()["threads"][tid].get("run") != "running" for tid in RECOVERED), 120,
                      "the restarted runs to end")
        self.stop(proc)
        first = self.state()
        for tid in RECOVERED:
            with self.subTest(tid):
                self.assertEqual(len(self.runs_for(tid)), 1)                          # exactly once
                self.assertEqual(first["threads"][tid]["engine"], "claude")          # on the next engine of the order
                self.assertTrue(first["threads"][tid].get("parkedRecovered"))
                self.assertFalse(first["threads"][tid].get("chainExhausted"))
        recovered = self.decisions("parked-recovered")
        self.assertEqual(sorted(r["thread"] for r in recovered), sorted(RECOVERED))
        self.assertTrue(all(r["source"] == "rule" for r in recovered))
        for tid in UNTOUCHED:
            with self.subTest(tid):
                t0, t1 = before["threads"][tid], first["threads"][tid]
                self.assertEqual(self.runs_for(tid), [])
                self.assertNotIn("parkedRecovered", t1)
                self.assertEqual((t1["engine"], t1.get("hold"), t1.get("cloudProvider")),
                                 (t0["engine"], t0.get("hold"), t0.get("cloudProvider")))
                m0 = next(m for m in before["messages"] if m["thread"] == tid)
                m1 = [m for m in first["messages"] if m["thread"] == tid]
                self.assertEqual([m["state"] for m in m1], [m0["state"]])
        # a second start: nothing is recovered or restarted again
        runs_after_first = {tid: len(self.runs_for(tid)) for tid in (*RECOVERED, *UNTOUCHED)}
        proc = self.start()
        time.sleep(25)                       # several rounds of the board's watches
        self.stop(proc)
        self.assertEqual(len(self.decisions("parked-recovered")), len(RECOVERED))
        self.assertEqual({tid: len(self.runs_for(tid)) for tid in (*RECOVERED, *UNTOUCHED)}, runs_after_first)
        second = self.state()
        for tid in UNTOUCHED:
            self.assertNotIn("parkedRecovered", second["threads"][tid])
        self.assertTrue(self.runs_for("TH"))             # the stand-in's record is there to check
        self.assertEqual(self.stray_runs(), [])          # every run worked in the test's own folders


if __name__ == "__main__":
    unittest.main()
