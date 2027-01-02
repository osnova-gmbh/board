"""A run whose process ended while no board was there (the PC restarted, the board was stopped) goes on by itself at
the board's start, once; a run the user stopped, one that failed, a finished thread and a probe keep their buttons.
Fake runs only: no agent is ever started.
Run:  python -I tests\\test_continue_after_restart.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-continue-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
GONE = 2 ** 30 + 7                     # no process has this id


def thread(tid, **kw):
    return {"id": tid, "title": tid, "goal": "g", "cwd": str(TMP), "driver": "board", "status": "working", "run": "running",
            "pid": GONE, "pidStarted": 134412983805745649, "log": str(TMP / f"{tid}.jsonl"), "options": [], **kw}


def msg(mid, tid, state, **kw):
    return {"id": mid, "thread": tid, "text": "do it", "at": "2026-12-09T13:00:00Z", "state": state,
            "startedAt": "2026-12-09T13:00:00Z", **kw}


(TMP / "state.json").write_text(json.dumps({
    "threads": {
        "ORCH": thread("ORCH"),                                       # cut off: goes on
        "T1": thread("T1"),                                           # cut off: goes on
        "T2": thread("T2", run="idle", status="need", pid=None),      # the user stopped it: buttons
        "T3": thread("T3", status="done"),                            # cut off, but done
        "T4": thread("T4", kind="probe"),                             # cut off, but a probe answers once
        "T5": thread("T5"),                                           # cut off, and a newer message waits in its queue
        # the engine was deciding when the board stopped: decided again at start, never "pick the next step"
        "T6": thread("T6", run="idle", status="working", pid=None, deciding=True),
        "T7": thread("T7", run="idle", status="working", pid=None, deciding=True, held=True),   # held: keeps its note
        "T8": thread("T8", run="idle", status="working", pid=None,    # its retry timer died with the board
                     needs="the run broke off: the board continues it in 30 s (try 1 of 3)"),
    },
    "messages": [msg("o1", "ORCH", "running"), msg("m1", "T1", "running"), msg("m2", "T2", "stopped"),
                 msg("m3", "T3", "running"), msg("m4", "T4", "running"), msg("m5", "T5", "running"),
                 msg("q5", "T5", "queued"),
                 msg("m6", "T6", "answered", answer="Fixed it.\nLEFT: the docs\nNEEDS YOU: nothing\nGOAL REACHED: no"),
                 msg("m7", "T7", "answered", answer="Fixed it.\nLEFT: the docs\nNEEDS YOU: nothing\nGOAL REACHED: no")],
    "permissions": []}), encoding="utf-8")
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import app, config, decisions, runs, store
assert config.DATA == TMP, "tests must never touch the real data folder"


class ContinueAfterRestart(unittest.TestCase):
    def setUp(self):
        self.started = []
        self.addCleanup(setattr, runs, "start_run", runs.start_run)
        runs.start_run = lambda tid, m: self.started.append((tid, m["text"], m.get("auto")))

    def test_runs_cut_off_while_the_board_was_down_go_on_once(self):
        self.assertEqual(store.REATTACH, [], "no process is left to re-attach to")
        m1 = next(m for m in store.state["messages"] if m["id"] == "m1")
        self.assertEqual(m1["state"], "stopped")
        self.assertEqual(store.state["threads"]["T1"]["run"], "idle")
        self.assertEqual(sorted(app.continue_cut_off()), ["ORCH", "T1"])
        self.assertEqual(sorted(s[0] for s in self.started), ["ORCH", "T1"])
        self.assertTrue(all(text == app.CONTINUE and auto for _tid, text, auto in self.started),
                        "the board's own message: never read as the user's yes")
        self.assertFalse(any(t.get("cutOff") for t in store.state["threads"].values()))
        self.started.clear()
        self.assertEqual(app.continue_cut_off(), [], "once: a second start does not send it again")
        self.assertEqual(self.started, [])

    def test_a_retry_that_died_with_the_board_says_so(self):
        self.assertEqual(store.state["threads"]["T8"]["needs"], "the run broke off: continue it, or ask where it stood")


class RedecideAfterRestart(unittest.TestCase):
    def test_a_decision_cut_off_by_the_restart_is_made_again(self):
        t6 = store.state["threads"]["T6"]
        self.assertNotIn("deciding", t6)
        self.assertTrue(t6["redecideAtStart"])
        self.assertEqual(t6["status"], "need")
        with store.lock:                         # idle, not held, waiting on an answered run: T6 only
            self.assertEqual([tid for tid, _ in decisions.waiting_threads(["T6", "T7"])], ["T6"])
        calls = []
        self.addCleanup(setattr, decisions, "redecide_waiting", decisions.redecide_waiting)
        decisions.redecide_waiting = lambda why, only=None: calls.append((why, sorted(only or []))) or ["T6"]
        self.assertEqual(app.redecide_cut_off(), ["T6"])
        self.assertEqual(calls, [("the board restarted while the engine was deciding", ["T6", "T7"])])
        self.assertFalse(any(t.get("redecideAtStart") for t in store.state["threads"].values()))
        self.assertEqual(app.redecide_cut_off(), [], "once")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()


class RelaunchGently(unittest.TestCase):
    """A restart cuts off every running thread at once: they go on a few per round, rounds apart, never all at once."""

    def setUp(self):
        self.started = []
        self.addCleanup(setattr, runs, "start_run", runs.start_run)
        runs.start_run = lambda tid, m: self.started.append(tid)
        self.saved = {k: dict(v) for k, v in store.state["threads"].items()}
        self.addCleanup(self.restore)
        for t in store.state["threads"].values():   # an earlier test's leftover marker would take this round's slots
            t.pop("cutOff", None)
        for k in ("RELAUNCH_PER_ROUND", "RELAUNCH_GAP", "_relaunched_at"):
            self.addCleanup(setattr, app, k, getattr(app, k))

    def restore(self):
        store.state["threads"].clear()
        store.state["threads"].update(self.saved)

    def test_forty_cut_off_threads_go_on_two_per_round_rounds_apart(self):
        for i in range(40):
            tid = f"TR{i}"
            store.state["threads"][tid] = {"id": tid, "title": "r", "status": "working", "run": "idle", "engine": "claude",
                                           "cloud": True, "driver": "board", "cwd": "."}
            store.state["messages"].append({"id": f"mr{i}", "thread": tid, "text": "go", "state": "stopped", "answer": store.CUT_OFF_ANSWER,
                                            "at": store.now()})
            store.state["threads"][tid]["cutOff"] = f"mr{i}"
        self.addCleanup(lambda: store.state.__setitem__("messages", [m for m in store.state["messages"]
                                                                     if not str(m.get("thread", "")).startswith("TR")]))
        app.RELAUNCH_PER_ROUND, app.RELAUNCH_GAP, app._relaunched_at = 2, 3600, 0.0
        first = [t for t in app.continue_cut_off() if t.startswith("TR")]
        self.assertEqual(len(first), 2)
        self.assertEqual(app.continue_cut_off(), [], "the next round comes only after the gap")
        # a cloud thread's continue says when its cut-off run began: its runner looks at the session before sending
        cont = [m for m in store.state["messages"] if m["thread"] in first and m.get("resumed")]
        self.assertEqual(len(cont), 2)
        self.assertTrue(all(m.get("attachSince") for m in cont))
        app._relaunched_at -= 3601
        second = [t for t in app.continue_cut_off() if t.startswith("TR")]
        self.assertEqual(len(second), 2)
        self.assertFalse(set(first) & set(second))
        left = [tid for tid, t in store.state["threads"].items() if tid.startswith("TR") and t.get("cutOff")]
        self.assertEqual(len(left), 36, "the rest keep their marker and go on in later rounds")


class SecondRestartInARow(unittest.TestCase):
    setUp = RelaunchGently.setUp
    restore = RelaunchGently.restore

    def test_the_second_continue_looks_from_the_first_runs_start(self):
        """The run that only looked at the session was cut off again: its own start is later than an answer that came
        in between, so the next look goes back to where the task began."""
        store.state["threads"]["TS"] = {"id": "TS", "title": "s", "status": "working", "run": "idle", "engine": "claude",
                                        "cloud": True, "driver": "board", "cwd": "."}
        store.state["messages"].append({"id": "ms1", "thread": "TS", "text": "go", "state": "stopped", "at": "2026-12-09T13:00:00Z",
                                        "startedAt": "2026-12-09T13:00:00Z", "answer": store.CUT_OFF_ANSWER})
        self.addCleanup(lambda: store.state.__setitem__("messages", [m for m in store.state["messages"] if m["thread"] != "TS"]))
        store.state["threads"]["TS"]["cutOff"] = "ms1"
        app.RELAUNCH_PER_ROUND, app.RELAUNCH_GAP, app._relaunched_at = 50, 0, 0.0
        self.assertIn("TS", app.continue_cut_off())
        first = next(m for m in store.state["messages"] if m["thread"] == "TS" and m.get("resumed"))
        self.assertEqual(first["attachSince"], "2026-12-09T13:00:00Z")
        # that continue ran at 14:00 and was cut off too
        first.update(state="stopped", startedAt="2026-12-09T14:00:00Z", answer=store.CUT_OFF_ANSWER)
        store.state["threads"]["TS"].update(cutOff=first["id"], run="idle")
        app._relaunched_at = 0.0
        self.assertIn("TS", app.continue_cut_off())
        second = [m for m in store.state["messages"] if m["thread"] == "TS" and m.get("resumed")][-1]
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(second["attachSince"], "2026-12-09T13:00:00Z")
