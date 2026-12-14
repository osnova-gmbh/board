"""T460 (13 Dec): a restart is never refused. The user's restart from the page menu was refused because "a card is
waiting": a waiting card, a step or a thread being decided and their buttons are in the state and come back after the
restart as they were; the page only says so ("1 card is waiting; it comes back after the restart"). The same for the
self-update. Fake runs only: no agent is ever started, and the board never really restarts.
Run:  python -I tests\\test_restart_never_blocked.py
"""
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-restart-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, selfupdate, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

BUTTONS = [{"label": "merge it", "text": "Merge the PR.", "rec": True}, {"label": "wait", "text": "Wait."}]
CARD = {"id": "c1", "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": "git push"}, "state": "waiting",
        "proof_sha256": "x", "policy": {"classes": ["push"], "why": "a push"}, "at": "2026-12-13T19:00:00Z"}
STEP = {"id": "c2", "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": "rm -rf build"},
        "state": "deciding", "proof_sha256": "y", "policy": {"classes": ["delete"], "why": "a delete"}}


def before():
    """The board just before the restart: T1's run waits for a card while the orchestrator decides one of its steps;
    the orchestrator is deciding T2's next step; T3 waits for the user with its buttons."""
    return {"threads": {
        "T1": {"id": "T1", "title": "T1", "goal": "g", "cwd": str(TMP), "driver": "board", "status": "working",
               "run": "running", "runId": "r1", "pid": os.getpid(), "log": str(TMP / "T1.jsonl"), "options": []},
        "T2": {"id": "T2", "title": "T2", "goal": "g", "cwd": str(TMP), "driver": "board", "status": "working",
               "run": "idle", "deciding": True, "asked": "", "options": []},
        "T3": {"id": "T3", "title": "T3", "goal": "g", "cwd": str(TMP), "driver": "board", "status": "need",
               "run": "idle", "needs": "merge the PR?", "options": [dict(b) for b in BUTTONS]}},
        "messages": [
            {"id": "m1", "thread": "T1", "text": "do it", "at": "2026-12-13T19:00:00Z", "state": "running"},
            {"id": "m2", "thread": "T2", "text": "do it", "at": "2026-12-13T19:00:00Z", "state": "answered",
             "answer": "Fixed it.\nLEFT: the docs\nNEEDS YOU: nothing\nGOAL REACHED: no"},
            {"id": "m3", "thread": "T3", "text": "do it", "at": "2026-12-13T19:00:00Z", "state": "answered",
             "answer": "PR open.\nNEEDS YOU: merge the PR?\nGOAL REACHED: no"}],
        "permissions": [dict(CARD), dict(STEP)]}


class Post(web.H):
    def __init__(self, path):
        self.path, self.rfile = path, io.BytesIO(b"{}")
        self.headers = {"Content-Length": "2", "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"}
        self.out = None

    def _agent(self):
        return None

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path):
    r = Post(path)
    r.do_POST()
    return r.out


class NeverRefused(unittest.TestCase):
    def setUp(self):
        self._state = store.state
        store.state = before()
        self.restarts = []
        self.addCleanup(setattr, runs, "restart_board", runs.restart_board)
        runs.restart_board = lambda: self.restarts.append(1)       # never the real one: it ends the process

    def tearDown(self):
        store.state = self._state

    def test_restart_goes_ahead_and_says_what_comes_back(self):
        code, out = post("/api/restart")
        self.assertEqual(code, 200, out)
        self.assertTrue(out["ok"])
        self.assertIn("1 card is waiting; it comes back after the restart", out["note"])
        self.assertIn("1 step is being decided; it is decided again after the restart", out["note"])
        self.assertIn("the orchestrator is deciding T2; it decides again after the restart", out["note"])

    def test_nothing_under_way_says_nothing(self):
        store.state = {"threads": {"T1": {"run": "running", "pid": 42}, "T2": {"run": "idle"}}, "messages": [],
                       "permissions": [dict(CARD, state="allowed")]}
        self.assertEqual(runs.restart_notes(), [])

    def test_two_cards(self):
        store.state["permissions"].append(dict(CARD, id="c3"))
        self.assertIn("2 cards are waiting; they come back after the restart", runs.restart_notes())

    def test_a_card_whose_run_has_ended_is_said_to_close_not_to_come_back(self):
        # store's load closes a card nobody waits for any more: the note doesn't promise it back
        store.state["permissions"].append(dict(CARD, id="c3", thread="T3"))
        notes = runs.restart_notes()
        self.assertIn("1 card is waiting; it comes back after the restart", notes)
        self.assertIn("1 card belongs to a run that has ended; it is closed at the restart", notes)

    def test_a_card_of_a_run_that_cant_be_reattached_is_not_promised_back(self):
        # a process id alone is not enough: no log to read, or no running message, and the next start can't re-attach
        # it (store.reattachable), so the load closes its card
        store.state["threads"]["T1"].pop("log")
        notes = runs.restart_notes()
        self.assertIn("1 card belongs to a run that has ended; it is closed at the restart", notes)
        self.assertFalse(any("comes back" in n and "card" in n for n in notes), notes)

    def test_runs_without_a_process_id_are_named_in_one_sentence_that_fits_them(self):
        store.state["threads"]["T4"] = {"run": "running"}
        self.assertIn("T4 has no process id yet; if it still has none, it waits for you after the restart",
                      runs.restart_notes())
        store.state["threads"]["T5"] = {"run": "running"}
        self.assertIn("T4, T5 have no process id yet; any that still has none waits for you after the restart",
                      runs.restart_notes())

    def test_update_now_goes_ahead_too(self):
        self.addCleanup(setattr, selfupdate, "run_once", selfupdate.run_once)
        selfupdate.run_once = lambda force=False: "restarting"
        code, out = post("/api/update-now")
        self.assertEqual(code, 200, out)
        self.assertIn("1 card is waiting; it comes back after the restart", out["note"])


CHECK_AFTER = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from board import app, decisions, steps, store
out = {"reattach": [r[0] for r in store.REATTACH],
       "permissions": store.state["permissions"],
       "options": {tid: t.get("options") for tid, t in store.state["threads"].items()},
       "needs": {tid: t.get("needs") for tid, t in store.state["threads"].items()},
       "redecideAtStart": sorted(tid for tid, t in store.state["threads"].items() if t.get("redecideAtStart"))}
from board import runs
started = []
runs.start_run = lambda tid, m: started.append(tid)
out["cutOff"] = sorted(tid for tid, t in store.state["threads"].items() if t.get("cutOff"))
out["continued"] = app.continue_cut_off()
out["buttons"] = app.stopped_buttons()        # app.main's own pass over stopped runs
out["T4buttons"] = [o["label"] for o in store.state["threads"]["T4"].get("options") or []]
out["T4"] = {"run": store.state["threads"]["T4"]["run"], "needs": store.state["threads"]["T4"].get("needs"),
             "msg": next(m["state"] for m in store.state["messages"] if m["id"] == "m4")}
resumed, redecided = [], []
steps.decide_async = lambda rid: resumed.append(rid)
decisions.redecide_waiting = lambda why, only=None: redecided.extend(only or []) or list(only or [])
steps.resume()
out["resumed"] = resumed
out["redecided"] = app.redecide_cut_off()
print(json.dumps(out))
'''


class ComesBackAfterTheRestart(unittest.TestCase):
    """The state as saved by the board that restarts, loaded by a fresh board process (as after a real restart)."""
    @classmethod
    def setUpClass(cls):
        data = pathlib.Path(tempfile.mkdtemp(prefix="board-restart-after-"))
        state = before()                 # T4's run still has no process id when the restart goes ahead
        state["threads"]["T4"] = {"id": "T4", "title": "T4", "goal": "g", "cwd": str(TMP), "driver": "board",
                                  "status": "working", "run": "running", "options": []}
        state["messages"].append({"id": "m4", "thread": "T4", "text": "do it", "at": "2026-12-13T19:00:00Z",
                                  "state": "running"})
        # T5's run has a process id but no log: the next start can't re-attach it, so its card closes
        state["threads"]["T5"] = {"id": "T5", "title": "T5", "goal": "g", "cwd": str(TMP), "driver": "board",
                                  "status": "working", "run": "running", "pid": os.getpid(), "options": []}
        state["messages"].append({"id": "m5", "thread": "T5", "text": "do it", "at": "2026-12-13T19:00:00Z",
                                  "state": "running"})
        state["permissions"].append(dict(CARD, id="c5", thread="T5"))
        saved, store.state = store.state, state
        try:
            cls.settled = runs.settle_pidless()      # what restart_board does just before it saves
            cls.notes = runs.restart_notes()         # what the page says with the restart
        finally:
            store.state = saved
        (data / "state.json").write_text(json.dumps(state), encoding="utf-8")
        env = dict(os.environ, BOARD_DATA=str(data), BOARD_SELF_UPDATE="0")
        p = subprocess.run([sys.executable, "-I", "-c", CHECK_AFTER, str(HERE)], capture_output=True, text=True,
                           env=env, cwd=str(data), timeout=120)
        assert p.returncode == 0, p.stderr
        cls.after = json.loads(p.stdout.strip().splitlines()[-1])

    def test_the_waiting_card_is_there_as_it_was(self):
        self.assertEqual(self.after["reattach"], ["T1"], "its run goes on: the agent still waits for the card")
        card = next(p for p in self.after["permissions"] if p["id"] == "c1")
        self.assertEqual(card, CARD)

    def test_a_step_being_decided_is_decided_again(self):
        step = next(p for p in self.after["permissions"] if p["id"] == "c2")
        self.assertEqual(step["state"], "deciding")
        self.assertEqual(self.after["resumed"], ["c2"], "steps.resume decides it again: not lost")

    def test_a_thread_being_decided_is_decided_again_not_put_to_the_user(self):
        self.assertEqual(self.after["redecideAtStart"], ["T2"])
        self.assertEqual(self.after["redecided"], ["T2"])

    def test_a_run_without_a_process_id_waits_for_the_user_and_never_runs_twice(self):
        self.assertEqual(self.settled, ["T4"])
        self.assertNotIn("T4", self.after["cutOff"], "not cut off: app.continue_cut_off would start it again")
        self.assertNotIn("T4", self.after["continued"])
        # a stopped last message on an idle row: app.main gives it "continue" and "where did you stop?"
        self.assertEqual(self.after["T4"], {"run": "idle", "needs": runs.PIDLESS_NOTE, "msg": "stopped"})

    def test_the_pidless_run_gets_continue_and_where_did_you_stop_from_the_start_pass(self):
        self.assertIn("T4", self.after["buttons"])
        self.assertEqual(self.after["T4buttons"][:2], ["continue", "where did you stop?"])

    def test_the_note_promises_back_exactly_the_cards_the_new_board_keeps(self):
        kept = [p["id"] for p in self.after["permissions"] if p["state"] == "waiting"]
        closed = [p["id"] for p in self.after["permissions"] if p["state"] == "expired"]
        self.assertEqual((kept, closed), (["c1"], ["c5"]))
        self.assertIn("1 card is waiting; it comes back after the restart", self.notes)
        self.assertIn("1 card belongs to a run that has ended; it is closed at the restart", self.notes)

    def test_buttons_come_back_as_they_were(self):
        self.assertEqual(self.after["options"]["T3"], BUTTONS)
        self.assertEqual(self.after["needs"]["T3"], "merge the PR?")


class StartingRunGetsItsPid(unittest.TestCase):
    """A run started a moment before the restart has no process id yet: the restart waits for it (a few seconds at
    most), so the new board re-attaches it instead of continuing it as cut off while it still runs."""
    def setUp(self):
        self._state = store.state
        self.addCleanup(setattr, store, "state", self._state)

    def test_waits_for_the_pid_then_goes_on(self):
        import threading
        import time
        store.state = {"threads": {"T1": {"run": "running"}}, "messages": [], "permissions": []}
        threading.Timer(0.3, lambda: store.state["threads"]["T1"].update(pid=42)).start()
        t0 = time.monotonic()
        runs._await_pids(5)
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual(store.state["threads"]["T1"]["pid"], 42)

    def test_never_waits_forever(self):
        import time
        store.state = {"threads": {"T1": {"run": "running"}}, "messages": [], "permissions": []}
        t0 = time.monotonic()
        runs._await_pids(0.5)
        self.assertLess(time.monotonic() - t0, 2)


class RestartBoardWiring(unittest.TestCase):
    """restart_board itself, with the new process and the exit faked: it waits for pids, settles the pidless ones,
    saves and writes the state to disk, and only then starts the new board and exits."""
    def test_the_order_of_a_restart(self):
        import time
        calls = []
        saved = store.state
        self.addCleanup(setattr, store, "state", saved)
        store.state = {"threads": {"T1": {"run": "running"}}, "messages": [{"id": "m", "thread": "T1", "state": "running"}],
                       "permissions": []}
        for mod, name, fake in ((runs, "PID_WAIT", 0.3),
                                (runs, "_await_pids", lambda limit=None, _w=runs._await_pids: calls.append("await") or _w(0.3)),
                                (store, "save_and_push", lambda *a, **k: calls.append(("save", store.state["threads"]["T1"]["run"]))),
                                (store, "flush", lambda *a, **k: calls.append("flush")),
                                (runs.subprocess, "Popen", lambda *a, **k: calls.append("spawn")),
                                (runs.os, "_exit", lambda code: calls.append(("exit", code)))):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        (config.DATA / "logs").mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        runs.restart_board()
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(calls, ["await", ("save", "idle"), "flush", "spawn", ("exit", 0)])


if __name__ == "__main__":
    unittest.main()
