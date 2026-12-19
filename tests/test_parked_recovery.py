"""Threads an older board left in needs-you after an outage (board/parked.py), on a real board start: a board process
(server.py) on its own BOARD_DATA and port, seeded with one parked thread per old ending plus a held one, a Codex cloud
one whose request guard still holds and one that matches nothing. The Claude CLI is the stand-in
(tests/fixtures/continuity/fake_claude.py, BOARD_CLAUDE): it records every run it is started for. No real engine runs a
message here: every restart goes to Claude, the next engine of the order, and Antigravity is marked out.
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
import stand_in

CAPACITY = ("the run ended with an error: Antigravity Remote Agents reached its running-environment limit; "
            "stop an unused cloud environment and retry.")
HANDOFF_ASK = ("The orchestrator left this handoff unresolved after three review rounds: the run broke off 4 times in a "
               "row. Please decide how to continue; no run or explicit wait was started.")
RECOVERED = ("TH", "TC", "TO", "TX")
UNTOUCHED = ("THELD", "TD", "TN")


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
        proc = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], cwd=str(HERE), env=self.env,
                                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags,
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


if __name__ == "__main__":
    unittest.main()
