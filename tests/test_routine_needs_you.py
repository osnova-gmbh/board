"""Routine needs-you endings are settled by the decision engine or the orchestrator, never by the user (board/settle.py).

A real board process (server.py) on its own BOARD_DATA and port, seeded with one thread per routine class and one per
owner-only class. The Claude CLI is the stand-in (tests/fixtures/continuity/fake_claude.py, BOARD_CLAUDE). The board's
own watch (settle.sweep, every round of the events loop) must settle each routine thread in the decider's name, and leave
every owner-only thread in "needs you" with its question untouched.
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

DECIDERS = ("decision engine", "orchestrator")
# thread -> the class it must be settled as
ROUTINE = {
    "RACCEPT": "accept-done",
    "RSTOP": "continue-stopped",
    "REMPTY": "verify-empty",
    "RASK": "verify-routine",
    "RPARK": "continue-parked",
    "RENGINE": "engine-switch",
    "RHANDOFF": "handoff",
    "RREVIEW": "review-limit",
}
ORCH_SETTLED = ("RREVIEW",)
OWNER = {
    "UMAIN": "Promote staging to main now?",
    "UDEPLOY": "Ready to deploy to production. Deploy now?",
    "USPEND": "This needs a paid plan for 40 EUR a month. Buy it?",
    "UQUESTION": "Which database should it use: Postgres or SQLite?",
    "UDELETE": "Delete the old export files from the bucket?",
    "USLACK": "Shall I post the release notes in the #general Slack channel?",
}
# owner-only asks the needs line does not carry: the thread must show one clear question for them
OWNER_IN_REPORT = {"UREPORT": "Should I remove the customers' old invoices from the archive?"}
PROVEN = ("DONE: the parser is fixed\nTESTS: uv run pytest tests/test_parser.py: 12 tests passed\nLEFT: nothing\n"
          "GOAL REACHED: yes")


def stamp(ahead_s=0.0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + ahead_s))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RoutineNeedsYou(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="board-settle-"))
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

    def repo(self, tid):
        d = self.root / "work" / tid
        d.mkdir(parents=True)
        (d / "README.md").write_text("parser\n", encoding="utf-8")
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "test@example.invalid"],
                    ["git", "config", "user.name", "test"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "start"]):
            subprocess.run(cmd, cwd=d, check=True, capture_output=True)
        return str(d)

    def seed(self):
        threads, messages, perms = {}, [], []
        old = stamp(-8 * 86400)           # older than decisions.UNDECIDED_MAX_AGE: the undecided watch leaves it alone

        def thread(tid, needs, *, msg=None, **kw):
            threads[tid] = {"id": tid, "title": f"thread {tid}", "goal": "fix the parser", "status": "need",
                            "run": "idle", "driver": "board", "engine": "claude", "cwd": self.repo(tid),
                            "needs": needs, "updated": stamp(-7200), **kw}
            messages.append({"id": f"m-{tid}", "thread": tid, "text": f"Fix the parser. TOKEN-{tid}", "at": old,
                             "state": "answered", "answer": "DONE: part of it\nLEFT: the rest", "answeredAt": old,
                             "principal": "user", **(msg or {})})

        thread("RACCEPT", "the goal looks reached: accept as done", complete=True, msg={"answer": PROVEN},
               lastDecision={"kind": "complete", "source": "engine", "at": stamp(-7000), "run": "m-RACCEPT"})
        thread("RSTOP", "", msg={"state": "stopped", "answer": "stopped by you."})
        thread("REMPTY", "")
        thread("RASK", "Shall I continue with the next item from LEFT?")
        thread("RPARK", "Not finished: the rest of the parser. Start it with a button, or move it to done if that is "
                        "enough.", parked={"at": stamp(-7000), "note": "the rest of the parser"})
        thread("RENGINE", "Every engine in your work order failed within 6 h, the last with an error on antigravity. "
                          "Retry it, or move it to done?", engine="antigravity",
               chainExhausted={"at": stamp(-7200), "msg": "m-RENGINE",
                               "why": "every engine in your work order failed within 6 h, the last with an error on "
                                      "antigravity"})
        recovered = {"at": stamp(-7000), "ending": "outage", "did": "outage-wait"}   # parked.recover took them already
        thread("RHANDOFF", "The orchestrator left this handoff unresolved after three review rounds: the run broke off "
                           "4 times in a row. Please decide how to continue; no run or explicit wait was started.",
               parkedRecovered=recovered, msg={"state": "failed", "answer": "the run broke off"})
        thread("RREVIEW", "", reviewLimit={"kind": "quality", "at": stamp(-7000)}, gateStarts=3,
               msg={"answer": "DONE: fixed\nLEFT: the reviewer's last two items"})
        for tid, needs in OWNER.items():
            thread(tid, needs)
        for tid, ask in OWNER_IN_REPORT.items():
            thread(tid, "", msg={"answer": f"DONE: the archive is indexed\nNEEDS YOU: {ask}\nLEFT: nothing"})
        state = {"threads": threads, "messages": messages, "permissions": perms}
        seed = self.root / "seed.json"
        seed.write_text(json.dumps(state), encoding="utf-8")
        code = ("import json,sys,pathlib; sys.path.insert(0, sys.argv[1])\n"
                "from board import store\n"
                "store.state.clear(); store.state.update(json.loads(pathlib.Path(sys.argv[2]).read_text(encoding='utf-8')))\n"
                "store.flush(cache=False)\n")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(HERE), str(seed)], env=self.env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)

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
            self.assertIsNone(proc.poll(), self.log())
            time.sleep(0.5)
        self.fail("the board did not come up: " + self.log())

    def stop(self, proc):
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

    def log(self):
        f = self.root / "server.log"
        return f.read_text(encoding="utf-8", errors="replace")[-3000:] if f.is_file() else ""

    def state(self):
        code = ("import json,sys,pathlib; sys.path.insert(0, sys.argv[1])\n"
                "from board.db import SqliteBoardStore\n"
                "print(json.dumps(SqliteBoardStore(pathlib.Path(sys.argv[2])).read_state()))")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(HERE), str(self.data / "board.db")], env=self.env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def decisions(self):
        f = self.data / "decisions.jsonl"
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.is_file() else []

    def settled(self):
        return [r for r in self.decisions() if r.get("decision") == "settled"]

    def wait_for(self, fn, secs, what):
        end = time.time() + secs
        while time.time() < end:
            if fn():
                return
            time.sleep(1)
        self.fail(f"timed out: {what}; settled so far: {[(r['thread'], r['class']) for r in self.settled()]}; "
                  f"server log: {self.log()}")

    def test_routine_classes_are_settled_by_a_decider_and_owner_questions_stay(self):
        proc = self.start()
        self.wait_for(lambda: set(ROUTINE) <= {r["thread"] for r in self.settled()}, 180,
                      "every routine thread settled")
        time.sleep(10)                    # a few more rounds of the watches
        self.stop(proc)
        after = self.state()
        rows = self.settled()
        for tid, cls in ROUTINE.items():
            with self.subTest(tid):
                mine = [r for r in rows if r["thread"] == tid]
                self.assertEqual(mine[0]["class"], cls)
                self.assertTrue(all(r["source"] in DECIDERS and r["by"] in DECIDERS for r in mine), mine)
                self.assertEqual(mine[0]["source"], "orchestrator" if tid in ORCH_SETTLED else "decision engine")
                self.assertLessEqual(len(mine), 3 + 1)     # bounded: MAX_SETTLES (+ the card and its follow-up)
                self.assertTrue(mine[0]["path"])           # the code path that used to send it to the user
        # accept as done: closed in the decision engine's name, not the user's
        acc = after["threads"]["RACCEPT"]
        self.assertEqual(acc["status"], "done")
        self.assertEqual(acc["acceptedBy"]["by"], "decision engine")
        # engine switch: the next engine of the order took it, and a continue went to it
        self.assertEqual(after["threads"]["RENGINE"]["engine"], "claude")
        self.assertNotIn("chainExhausted", after["threads"]["RENGINE"])
        # continues and verifies went out under the decider's own name
        self.assertNotIn("reviewLimit", after["threads"]["RREVIEW"])          # the orchestrator decided the limit
        for tid in ("RSTOP", "REMPTY", "RASK", "RPARK", "RENGINE", "RHANDOFF"):
            sent = [m for m in after["messages"] if m["thread"] == tid and m.get("settled")]
            self.assertTrue(sent, tid)
            self.assertEqual(sent[0]["principal"], "decision-engine")
            self.assertEqual(sent[0]["decider"], "engine")
        # owner-only: untouched, still in needs-you with their one question, and no one answered for them
        for tid, needs in OWNER.items():
            with self.subTest(tid):
                t = after["threads"][tid]
                self.assertEqual(t["status"], "need")
                self.assertEqual(t["needs"], needs)
                self.assertNotIn("settled", t)
                self.assertEqual([m["id"] for m in after["messages"] if m["thread"] == tid], [f"m-{tid}"])
        for tid, ask in OWNER_IN_REPORT.items():
            with self.subTest(tid):
                t = after["threads"][tid]
                self.assertEqual((t["status"], t["needs"]), ("need", ask))      # one clear question, shown
                self.assertEqual([m["id"] for m in after["messages"] if m["thread"] == tid], [f"m-{tid}"])
        self.assertFalse([r for r in rows if r["thread"] in OWNER or r["thread"] in OWNER_IN_REPORT])


CARDS_SCRIPT = r'''
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
from board import ownbranches, settle, store
ownbranches.record("CCONFLICT", "git switch -c fix/claimed")
ownbranches.record("COTHER", "git switch -c fix/claimed")
store.state.clear()
store.state.update(json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8")))
store.flush(cache=False)
classes = {tid: settle.classify(tid, t, store.state["messages"], store.state["permissions"])
           for tid, t in store.state["threads"].items()}
did = settle.sweep()
store.flush(cache=False)
print(json.dumps({"classes": classes, "did": did}))
'''


class PermissionCards(unittest.TestCase):
    """Waiting cards of a live run, on a real store, policy and git: the board's watch (settle.sweep) allows the
    routine ones in the decision engine's name, and the owner's stay waiting."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="board-settle-cards-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.data = self.root / "data"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        self.env.update(BOARD_DATA=str(self.data), BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
                        BOARD_SETTINGS=str(self.root / "board-settings.json"),
                        BOARD_AUTHORITY=str(self.root / "authority.md"))
        (self.root / "board-settings.json").write_text(
            (HERE / "board-settings.example.json").read_text(encoding="utf-8"), encoding="utf-8")

    def repo(self, tid):
        d = self.root / "work" / tid
        (d / "examples").mkdir(parents=True)
        (d / "README.md").write_text("parser\n", encoding="utf-8")
        (d / "examples" / "credentials.json").write_text('{"example": true}\n', encoding="utf-8")
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "test@example.invalid"],
                    ["git", "config", "user.name", "test"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "start"]):
            subprocess.run(cmd, cwd=d, check=True, capture_output=True)
        return str(d)

    def test_read_and_in_folder_cards_are_allowed_by_the_decision_engine_and_owner_cards_wait(self):
        cases = {   # thread -> (tool, input, classes, class it must be, settled)
            "CREAD": ("Read", {"file_path": "README.md"}, ["flagged-step"], "permission-read", True),
            "CGREP": ("Bash", {"command": "cat README.md"}, ["flagged-step"], "permission-read", True),
            "CEDIT": ("Edit", {"file_path": "README.md"}, ["flagged-step"], "permission-own-folder", True),
            "CPUSH": ("Bash", {"command": "git push origin HEAD:fix/parser"}, ["push-feature", "flagged-step"],
                      "permission-own-folder", True),
            "CEXAMPLE": ("Read", {"file_path": "examples/credentials.json"}, ["change-credentials"],
                         "permission-read", True),
            "CPROTECTED": ("Edit", {"file_path": ".claude/settings.json"}, ["flagged-step"], "permission-owner", False),
            "CFOREIGN": ("Bash", {"command": "git push origin HEAD:fix/someone-else"}, ["push-feature", "flagged-step"],
                         "permission-owner", False),
            "CCONFLICT": ("PowerShell", {"command": "git push origin HEAD:fix/claimed"}, ["push-feature"],
                          "permission-owner", False),
            "CMIXED": ("Bash", {"command": "git push origin HEAD:fix/parser HEAD:fix/another"}, ["push-feature"],
                       "permission-owner", False),
            "CRM": ("Bash", {"command": "rm -rf data/exports"}, ["local-work", "flagged-step"], "permission-owner", False),
            "CSPEND": ("Bash", {"command": "stripe charges create --amount 4000"}, ["spend-big"], "permission-owner", False),
            "CMAIN": ("Bash", {"command": "git push origin HEAD:main"}, ["push-default"], "permission-owner", False),
            "CDELETE": ("Bash", {"command": "psql -c 'drop table users'"}, ["delete-data"], "permission-owner", False),
            "COUTSIDE": ("Read", {"file_path": str(pathlib.Path.home() / ".ssh" / "id_ed25519")}, ["change-credentials"],
                         "permission-owner", False),
            "CWRITEOUT": ("Write", {"file_path": "/etc/hosts"}, ["machine-setup"], "permission-owner", False),
        }
        threads, perms = {}, []
        for i, (tid, (tool, inp, classes, _, _)) in enumerate(cases.items()):
            cwd = self.repo(tid)
            if "file_path" in inp and not pathlib.PureWindowsPath(inp["file_path"]).root:
                inp = {"file_path": cwd + "/" + inp["file_path"]}
            threads[tid] = {"id": tid, "title": tid, "status": "need", "run": "running", "runId": f"r{i}",
                            "branch": "fix/parser",
                            "driver": "board", "engine": "claude", "cwd": cwd, "needs": "", "updated": stamp(-60)}
            perms.append({"id": f"{i + 1:06x}", "thread": tid, "run": f"r{i}", "tool": tool, "input": inp,
                          "state": "waiting", "at": stamp(-30), "policy": {"classes": classes}})
        # more threads than one sweep takes (16), all cooling down after every engine failed: they must not take the
        # sweep's slots from the cards that are ready
        for i in range(20):
            threads[f"COOL{i}"] = {"id": f"COOL{i}", "title": "cooling", "status": "need", "run": "idle",
                                   "driver": "board", "engine": "claude", "cwd": str(self.root), "updated": stamp(-60),
                                   "needs": "Every engine failed. Retry it, or move it to done?",
                                   "chainExhausted": {"at": stamp(-60), "why": "every engine failed"}}
        seed = self.root / "seed.json"
        seed.write_text(json.dumps({"threads": threads, "messages": [], "permissions": perms}), encoding="utf-8")
        out = subprocess.run([sys.executable, "-I", "-c", CARDS_SCRIPT, str(HERE), str(seed)], env=self.env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        result = json.loads(out.stdout.strip().splitlines()[-1])
        code = ("import json,sys,pathlib; sys.path.insert(0, sys.argv[1])\n"
                "from board.db import SqliteBoardStore\n"
                "print(json.dumps(SqliteBoardStore(pathlib.Path(sys.argv[2])).read_state()))")
        state = json.loads(subprocess.run([sys.executable, "-I", "-c", code, str(HERE), str(self.data / "board.db")],
                                          env=self.env, capture_output=True, text=True, timeout=60,
                                          check=True).stdout.strip().splitlines()[-1])
        rows = [json.loads(x) for x in (self.data / "decisions.jsonl").read_text(encoding="utf-8").splitlines() if x]
        self.assertFalse([r for r in rows if r.get("decision") == "settled" and r["thread"].startswith("COOL")])
        for i, (tid, (_, _, _, cls, settled)) in enumerate(cases.items()):
            with self.subTest(tid):
                self.assertEqual(result["classes"][tid], cls)
                card = next(p for p in state["permissions"] if p["id"] == f"{i + 1:06x}")
                mine = [r for r in rows if r.get("decision") == "settled" and r["thread"] == tid]
                if settled:
                    self.assertEqual(card["state"], "allowed")
                    self.assertIn(card["by"], ("decision engine", "orchestrator"))
                    self.assertEqual([r["verdict"] for r in mine], ["allow"])
                    self.assertIn(mine[0]["source"], ("decision engine", "orchestrator"))
                else:
                    self.assertEqual(card["state"], "waiting")
                    self.assertEqual(mine, [])


CLOUD_SCRIPT = r'''
import json, pathlib, sys, time
sys.path.insert(0, sys.argv[1])
from board import settle, store
store.state.clear()
store.state.update(json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8")))
store.flush(cache=False)
t = store.state["threads"]["TCLOUD"]
fresh = dict(t, updated=store.now())
out = {"class": settle.classify("TCLOUD", t, store.state["messages"], store.state["permissions"]),
       "fresh_due": settle.due(fresh, "cloud-request", time.time()), "stale_due": settle.due(t, "cloud-request", time.time())}
out["did"] = settle.sweep()
store.flush(cache=False)
print(json.dumps(out))
'''


class StaleCloudRequest(unittest.TestCase):
    """A native Codex cloud request whose watcher is gone (the guard made by the real cloudturns.claim): fresh, the
    decider leaves it; stale, the decision engine retires it in its own name."""

    def test_a_stale_cloud_request_is_retired_by_the_decision_engine(self):
        root = pathlib.Path(tempfile.mkdtemp(prefix="board-settle-cloud-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        data = root / "data"
        data.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_DATA=str(data), BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
                   BOARD_SETTINGS=str(root / "board-settings.json"), BOARD_AUTHORITY=str(root / "authority.md"))
        (root / "board-settings.json").write_text(
            (HERE / "board-settings.example.json").read_text(encoding="utf-8"), encoding="utf-8")
        guard = data / "cloud-requests" / hashlib.sha256(b"TCLOUD").hexdigest()
        cfg = {"thread": "TCLOUD", "message": "native-request", "run": "r1", "session": "remote", "model": "m",
               "environment": "env", "request_guard": str(guard)}
        claim = subprocess.run([sys.executable, "-I", "-c", "import json,sys; sys.path.insert(0, sys.argv[2]); "
                                "from board import cloudturns; cloudturns.claim(json.loads(sys.argv[1]))",
                                json.dumps(cfg), str(HERE)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(claim.returncode, 0, claim.stderr)
        launch = data / "runs" / "TCLOUD-r1"
        launch.mkdir(parents=True)
        (launch / "run.json").write_text(json.dumps({**cfg, "codex": "unused", "standalone": False, "cwd": str(root),
                                                     "text": "work", "stop_file": str(launch / "stop")}), encoding="utf-8")
        (data / "logs").mkdir(exist_ok=True)
        (data / "logs" / "TCLOUD-r1.jsonl").write_text("", encoding="utf-8")
        wait = "Cloud request unresolved: the remote turn may still be running."
        state = {"threads": {"TCLOUD": {
            "id": "TCLOUD", "title": "cloud", "status": "need", "run": "idle", "driver": "board", "cwd": str(root),
            "needs": wait, "updated": stamp(-3 * 3600), "cloud": True, "engine": "codex", "cloudProvider": "codex",
            "cloudSid": "remote", "cloudPick": "m", "cloudModel": "m", "cloudEnv": "env", "cloudSessionEnv": "env",
            "runId": "r1", "pid": claim_pid(data), "log": str(data / "logs" / "TCLOUD-r1.jsonl")}},
            "messages": [{"id": "native-request", "thread": "TCLOUD", "state": "failed", "text": "work",
                          "answer": "native stream disconnected", "at": stamp(-3 * 3600)}], "permissions": []}
        seed = root / "seed.json"
        seed.write_text(json.dumps(state), encoding="utf-8")
        out = subprocess.run([sys.executable, "-I", "-c", CLOUD_SCRIPT, str(HERE), str(seed)], env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        result = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual((result["class"], result["fresh_due"], result["stale_due"]), ("cloud-request", False, True))
        self.assertEqual(result["did"], ["TCLOUD: retired"])
        rows = [json.loads(x) for x in (data / "decisions.jsonl").read_text(encoding="utf-8").splitlines() if x]
        [abandoned] = [r for r in rows if r.get("decision") == "cloud-request-abandoned"]
        self.assertEqual((abandoned["source"], abandoned["by"]), ("decision engine", "decision engine"))
        [settled] = [r for r in rows if r.get("decision") == "settled"]
        self.assertEqual((settled["class"], settled["source"]), ("cloud-request", "decision engine"))


OUTAGE_SCRIPT = r'''
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
from board import settle, store
store.state.clear()
store.state.update(json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8")))
store.flush(cache=False)
out = {tid: settle.classify(tid, t, store.state["messages"], store.state["permissions"])
       for tid, t in store.state["threads"].items()}
out = {"classes": out, "did": settle.sweep()}
store.flush(cache=False)
print(json.dumps(out))
'''


class OutageBackstop(unittest.TestCase):
    """An outage wait that ran out without the board's own resume (limits.resume_due) taking it up: past the grace
    the decision engine continues it; one still inside the grace, or still waiting for its reset, is left alone."""

    def test_an_outage_left_in_needs_you_is_continued_by_the_decision_engine(self):
        root = pathlib.Path(tempfile.mkdtemp(prefix="board-settle-outage-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        data = root / "data"
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_DATA=str(data), BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
                   BOARD_SETTINGS=str(root / "board-settings.json"), BOARD_AUTHORITY=str(root / "authority.md"),
                   BOARD_CLAUDE=str(root / "absent"))
        (root / "board-settings.json").write_text(
            (HERE / "board-settings.example.json").read_text(encoding="utf-8"), encoding="utf-8")
        threads, messages = {}, []
        for tid, until in (("OPAST", stamp(-3600)), ("OGRACE", stamp(-60)), ("OWAIT", stamp(3600))):
            threads[tid] = {"id": tid, "title": tid, "status": "need", "run": "idle", "driver": "board", "cwd": str(root),
                            "engine": "claude", "needs": "", "updated": stamp(-7200),
                            "limit": {"until": until, "when": "", "msg": f"m-{tid}", "what": "run", "at": stamp(-7200),
                                      "why": "quota exceeded on claude"}}
            messages.append({"id": f"m-{tid}", "thread": tid, "text": "Fix the parser.", "state": "failed",
                             "answer": "Quota exceeded", "account": "quota", "at": stamp(-7300),
                             "answeredAt": stamp(-7200), "principal": "user"})
        seed = root / "seed.json"
        seed.write_text(json.dumps({"threads": threads, "messages": messages, "permissions": []}), encoding="utf-8")
        out = subprocess.run([sys.executable, "-I", "-c", OUTAGE_SCRIPT, str(HERE), str(seed)], env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        result = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(result["classes"], {"OPAST": "continue-outage", "OGRACE": "continue-outage",
                                             "OWAIT": "continue-outage"})
        self.assertEqual(result["did"], ["OPAST: continue"])
        rows = [json.loads(x) for x in (data / "decisions.jsonl").read_text(encoding="utf-8").splitlines() if x]
        [settled] = [r for r in rows if r.get("decision") == "settled"]
        self.assertEqual((settled["thread"], settled["class"], settled["source"]),
                         ("OPAST", "continue-outage", "decision engine"))
        code = ("import json,sys,pathlib; sys.path.insert(0, sys.argv[1])\n"
                "from board.db import SqliteBoardStore\n"
                "print(json.dumps(SqliteBoardStore(pathlib.Path(sys.argv[2])).read_state()))")
        state = json.loads(subprocess.run([sys.executable, "-I", "-c", code, str(HERE), str(data / "board.db")],
                                          env=env, capture_output=True, text=True, timeout=60,
                                          check=True).stdout.strip().splitlines()[-1])
        self.assertNotIn("limit", state["threads"]["OPAST"])
        self.assertIn("limit", state["threads"]["OGRACE"])
        self.assertIn("limit", state["threads"]["OWAIT"])
        [sent] = [m for m in state["messages"] if m.get("settled")]
        self.assertEqual((sent["thread"], sent["principal"], sent["decider"]), ("OPAST", "decision-engine", "engine"))


class NeedsYouReport(unittest.TestCase):
    """scripts/needs_you_report.py on a real data folder: every current needs-you thread gets a class and a path, the
    last days' transitions are counted once each, the projection keeps what still reaches the owner, and the data
    folder is left byte for byte as it was."""

    def test_report_counts_classes_and_leaves_the_data_untouched(self):
        root = pathlib.Path(tempfile.mkdtemp(prefix="board-settle-report-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        data = root / "data"
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_DATA=str(data), BOARD_SETTINGS=str(root / "board-settings.json"),
                   BOARD_AUTHORITY=str(root / "authority.md"), BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0")
        (root / "board-settings.json").write_text(
            (HERE / "board-settings.example.json").read_text(encoding="utf-8"), encoding="utf-8")
        base = {"status": "need", "run": "idle", "driver": "board", "cwd": str(root), "updated": stamp(-7200)}
        threads = {"A": {**base, "id": "A", "needs": ""},
                   "B": {**base, "id": "B", "needs": "Delete the old exports from the bucket?"},
                   "C": {**base, "id": "C", "needs": "the goal looks reached: accept as done", "complete": True},
                   "D": {**base, "id": "D", "needs": "", "status": "done"}}
        seed = root / "seed.json"
        seed.write_text(json.dumps({"threads": threads, "messages": [], "permissions": []}), encoding="utf-8")
        code = ("import json,sys,pathlib; sys.path.insert(0, sys.argv[1])\n"
                "from board import store\n"
                "store.state.clear(); store.state.update(json.loads(pathlib.Path(sys.argv[2]).read_text(encoding='utf-8')))\n"
                "store.flush(cache=False)\n")
        subprocess.run([sys.executable, "-I", "-c", code, str(HERE), str(seed)], env=env, check=True,
                       capture_output=True, timeout=120)
        rows = [  # (thread, decision, seconds ago, extra)
            ("A", "failover-exhausted", 3600, {}), ("A", "failover-exhausted", 3500, {}),     # one transition (10 min)
            ("B", "ask-user", 7200, {"ask_user": "Post the notes in the Slack channel?"}),
            ("C", "complete-reconciled", 5000, {}),
            ("E", "ask-user", 9 * 86400, {"ask_user": "continue?"}),                          # outside the 7 days
            ("F", "outage-wait", 4000, {}), ("ORCH", "ask-user", 4000, {"ask_user": "continue?"}),  # not transitions
        ] + [("G", "park", 86400 - i * 3600, {"reason": "not finished"}) for i in range(5)]  # 5 in a day: 3 settled
        lines = [json.dumps({"thread": t, "decision": d, "at": stamp(-ago), **x}) for t, d, ago, x in rows]
        (data / "decisions.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        files = [data / "board.db", data / "decisions.jsonl"]
        before = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files}
        out = subprocess.run([sys.executable, "-I", str(HERE / "scripts" / "needs_you_report.py"), str(data), "--json"],
                             env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        report = json.loads(out.stdout)
        self.assertEqual({f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files}, before)
        now = report["needs_you_now"]
        self.assertEqual(now["by_class"], {"verify-empty": 1, "owner": 1, "accept-done": 1})
        self.assertEqual((now["total"], now["projected_after"], now["projected_by_class"]), (3, 1, {"owner": 1}))
        self.assertEqual(set(report["threads"]), {"A", "B", "C"})
        self.assertTrue(all(row["path"] and row["decider"] for row in report["threads"].values()))
        moves = report["transitions_last_7_days"]
        self.assertEqual(moves["by_class"], {"continue-parked": 5, "engine-switch": 1, "owner": 1, "accept-done": 1})
        self.assertEqual((moves["total"], moves["threads"]), (8, 4))
        self.assertEqual(moves["projected_by_class"], {"settle-limit": 2, "owner": 1})
        self.assertEqual(moves["projected_after"], 3)
        rec = report["reconcile"]
        self.assertEqual((rec["needs_you_threads_in_snapshot"], rec["classified_threads"], rec["class_totals_sum"],
                          rec["reconciles"], rec["unclassified"]), (3, 3, 3, True, []))
        self.assertEqual((rec["decision_rows_in_window"], rec["transition_rows"], rec["transitions_after_dedupe"]),
                         (11, 9, 8))
        self.assertEqual(rec["rows_not_transitions_by_decision"], {"outage-wait": 1, "ask-user": 1})


def claim_pid(data):
    """The watcher pid the real claim() recorded (its process has ended: the watcher is gone)."""
    code = ("import json,sys,hashlib; sys.path.insert(0, sys.argv[1]); from pathlib import Path; "
            "from board.db import SqliteBoardStore; "
            "row=SqliteBoardStore(Path(sys.argv[2])).get_active_cloud_guard(hashlib.sha256(b'TCLOUD').hexdigest()); "
            "print(json.loads(row['payload_json'])['watcher_pid'])")
    out = subprocess.run([sys.executable, "-I", "-c", code, str(HERE), str(data / "board.db")], capture_output=True,
                         text=True, timeout=60, env={**os.environ, "BOARD_DATA": str(data)})
    return int(out.stdout.strip().splitlines()[-1])


if __name__ == "__main__":
    unittest.main()
