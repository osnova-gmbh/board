"""The page offers "decide again" exactly where the server decides a thread again (decisions.waiting_threads): the
page data marks such a thread (redecidable), worked out with the server's own checks, and the page's row and open chat
follow that mark alone. Here the server's own page data, drawn by the page's own row and chat code, is held against
what the server takes, thread by thread.
Run:  python -I tests/test_decide_again_marks.py
"""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-decide-again-marks-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, decisions, payload, status, store
assert config.DATA == TMP, "tests must never touch the real data folder"

_SPEC = importlib.util.spec_from_file_location("page_ui", HERE / "tests" / "test_index_ui.py")
assert _SPEC is not None and _SPEC.loader is not None
page_ui = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(page_ui)    # the page's own code, run in node (page_ui.page_run)

AT = "2026-11-30T09:00:00Z"
ANSWER = "Built it.\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none"
PARKED = {"parked": {"note": "waits for the supplier", "on": "outside", "at": AT}}
ASKED = {"needs": "Ship it?", "lastDecision": {"kind": "ask-user", "at": "2026-11-30T10:00:00Z"}}
LATER = {"snoozeUntil": "2099-01-01T00:00:00Z"}
HOLD = {"hold": {"by": "user", "why": "later", "at": AT}}
AFTER_T90 = {"text": "T90 is done", "conds": [{"thread": "T90", "is": "done"}]}
# every kind of thread in "needs you": what it is, its own fields, and whether the server decides it again now
CASES = {
    "T1": ("parked", PARKED, True),
    "T2": ("parked, handed to the orchestrator", dict(PARKED, handoff={"at": AT, "why": "the orchestrator reviews it"}), True),
    "T3": ("parked, snoozed", dict(PARKED, **LATER), True),
    "T4": ("a question of its own, none put to you", {"needs": "Which colour?"}, True),
    "T5": ("its decision lost: nothing asked, nothing parked", {}, True),
    "T6": ("asked about an earlier run, answered since", dict(ASKED, lastDecision=dict(ASKED["lastDecision"], run="m0")), True),
    "T7": ("on a review that is gone", dict(PARKED, waitingReview="T99"), True),
    "T8": ("its row says it is being decided, nothing decides it", {"needs": status.DECIDING_NOTE}, True),
    "T9": ("parked, with a question of its own", dict(PARKED, needs="Which design?"), True),
    "T10": ("asked", ASKED, False),
    "T11": ("asked, snoozed", dict(ASKED, **LATER), False),
    "T12": ("a card open", PARKED, False),
    "T13": ("a card being decided", PARKED, False),
    "T14": ("on hold", dict(PARKED, **HOLD), False),
    "T15": ("on hold, snoozed", dict(PARKED, **HOLD, **LATER), False),
    "T16": ("legacy held migrated, snoozed", dict(PARKED, hold={"by": "user", "stop": True, "legacyProposal": True, "why": "proposal"}, **LATER), False),
    "T17": ("waits for a time", dict(PARKED, waitFor={"text": "scheduled", "conds": [{"at": "2099-01-01T00:00:00Z"}]}), False),
    "T18": ("starts once another thread is done", dict(PARKED, startWhen=AFTER_T90), False),
    "T19": ("waits for another thread", dict(PARKED, waitFor=dict(AFTER_T90, then="carry on")), False),
    "T20": ("another driver", dict(PARKED, driver="user"), False),
    "T21": ("its review's verdict last", PARKED, False),
    "T22": ("a message of yours held after its run", PARKED, False),
    "T23": ("a message of yours queued after its run", PARKED, False),
    "T24": ("no run of its own", PARKED, False),
    "T25": ("its run broke off", PARKED, False),
    "T26": ("goal reached", dict(PARKED, complete=True), False),
    "T27": ("done", dict(PARKED, status="done"), False),
    "T28": ("running", dict(PARKED, run="running"), False),
    "T29": ("being decided", dict(PARKED, deciding=True), False),
    "T30": ("its engine busy", PARKED, False),
    "T31": ("in the merge queue", dict(PARKED, trunkQueue={"state": "queued"}), False),
    "T32": ("on its review", dict(PARKED, waitingReview="T90"), False),
    "T33": ("on a probe", dict(PARKED, waitingProbe="T91"), False),
    "T34": ("on Windows verification", dict(PARKED, waitingWinVerify={"branch": "f"}), False),
    "T35": ("a probe still going", dict(PARKED, kind="probe"), False),
    "T36": ("a message of yours running after its run", PARKED, False),
    "T37": ("picked to be decided again, its turn still to come", PARKED, False),
    "T38": ("parked, and asked", dict(PARKED, **ASKED), False),
    "T39": ("asked, nothing run yet", ASKED, False),
}
# the threads whose own buttons the row and the open chat keep, beside "decide again" or without it
OWN_BUTTONS = {"T1", "T3", "T4", "T10", "T11", "T14", "T15", "T16", "T17", "T18", "T19", "T20", "T21", "T37"}


def parked(tid):
    """Handed to the orchestrator and parked: it sits in "waiting", which the live page cuts down to its row."""
    return {"id": tid, "title": tid, "goal": "g", "driver": "board", "status": "need", "run": "idle", "needs": "",
            "handoff": {"at": AT, "why": "the orchestrator reviews it"},
            "parked": {"note": "waits for the supplier", "on": "outside", "at": AT}, "updated": AT}


def need(tid, **kw):
    """A board thread in "needs you", with a button of its own."""
    return {"id": tid, "title": tid, "goal": "g", "driver": "board", "status": "need", "run": "idle", "needs": "",
            "options": [{"label": "Ship it", "text": "Ship it now"}], "updated": AT, **kw}


def ran(i, tid, **kw):
    return {"id": f"m{i}", "thread": tid, "text": "carry on", "at": AT, "answeredAt": AT, "state": "answered",
            "answer": ANSWER, **kw}


def until(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.01)


class PageMarksWhatTheServerDecidesAgain(unittest.TestCase):
    def setUp(self):
        self._save, self._decide = store.save_and_push, decisions.decide_next
        store.save_and_push = lambda *a, **k: None
        store.procs.clear()
        decisions._again.clear()
        store.state["permissions"] = []

    def tearDown(self):
        store.save_and_push, decisions.decide_next = self._save, self._decide
        decisions._again.clear()
        decisions._engine_busy.discard("T30")

    def seen(self, **kw):
        """The page data's threads, and the threads the server would decide again now."""
        with store.lock:
            return payload.page_state(store.state, **kw)["threads"], {tid for tid, _ in decisions.waiting_threads()}

    def test_row_and_chat_offer_it_exactly_where_the_server_takes_it(self):
        # each kind of thread, from the server's own state: the page data marks exactly the threads the server
        # decides again, and the page's own row and open chat, drawing that page data, offer "decide again" there and
        # nowhere else. The server takes a thread asking a question of its own (none the orchestrator put to you),
        # parked or not, one whose decision was lost, one asked about an earlier run, one on a review that is gone
        # and one whose row still says it is being decided while nothing decides it: so does the page
        store.state["threads"] = {tid: need(tid, **fields) for tid, (_, fields, _) in CASES.items()}
        store.state["threads"]["T90"] = need("T90", kind="review", reviewOf="T32")     # the review T32 waits for
        store.state["threads"]["ORCH"] = need("ORCH", **PARKED)
        later = [ran("T21r", "T21", text="quality review", review="quality", reviewThread="T9",
                     answer="quality: nothing to fix."),                               # T21: its review's verdict last
                 {"id": "mT22h", "thread": "T22", "text": "and the docs", "at": AT, "state": "held"},
                 {"id": "mT23q", "thread": "T23", "text": "and the docs", "at": AT, "state": "queued"},
                 {"id": "mT36r", "thread": "T36", "text": "and the docs", "at": AT, "state": "running"}]
        store.state["messages"] = [ran(tid, tid, **({"state": "stopped"} if tid == "T25" else {}))
                                   for tid in [*CASES, "ORCH"] if tid not in ("T24", "T39")] + later
        store.state["permissions"] = [
            {"id": "p1", "thread": "T12", "state": "waiting", "tool": "Bash", "input": {"command": "ls"}, "at": AT},
            {"id": "p2", "thread": "T13", "state": "deciding", "tool": "Bash", "input": {"command": "ls"}, "at": AT}]
        decisions._engine_busy.add("T30")
        decisions._again.add("T37")
        takes = {tid for tid, (_, _, yes) in CASES.items() if yes}
        with store.lock:
            page = payload.page_state(store.state)
            # drawing the page changes nothing: the mark of the review that is gone stays for the board to drop
            self.assertEqual(store.state["threads"]["T7"].get("waitingReview"), "T99")
            taken = {tid for tid, _ in decisions.waiting_threads()}
            lazy = payload.page_state(store.state, lazy=True)["threads"]
        self.assertEqual(taken, takes)
        for threads in (page["threads"], lazy):      # the live page cuts its waiting rows down: the mark stays on them
            self.assertEqual({tid for tid, t in threads.items() if t.get("redecidable")}, takes)
        self.assertTrue(lazy["T2"].get("lazyStub") and lazy["T2"].get("redecidable"))
        drawn = page_ui.page_run(
            f"const P={json.dumps(page)}; S.threads=P.threads; S.messages=P.messages; S.permissions=P.permissions;"
            f" threads=Object.values(S.threads); const out={{}}; for(const id of {json.dumps(list(CASES))}){{"
            " const t=S.threads[id]; sel=id; renderPanel();"
            " const r=rowActs(t,waitingPerms(id),tabOf(t)), chat=$('conv').innerHTML;"
            " out[id]=[r.again.includes('data-redecide'), chat.includes('data-redecide'),"
            " r.acts.includes('data-act-opt'), chat.includes('data-i=\"0\"')]; }"
            " console.log(JSON.stringify(out));")
        for tid, (what, _, yes) in CASES.items():
            self.assertEqual(drawn[tid][:2], [yes, yes], (tid, what))          # "decide again", on the row and in the chat
            if tid in OWN_BUTTONS:
                self.assertEqual(drawn[tid][2:], [True, True], (tid, what))   # its own buttons, on the row and in the chat

    def test_the_latest_message_decides_it_as_on_the_server(self):
        store.state["threads"] = {tid: parked(tid) for tid in ("T1", "T2", "T3", "T4", "T5", "T6")}
        store.state["messages"] = [
            ran(1, "T1"),                                                           # its own finished run
            ran(2, "T2"), ran(3, "T2", text="quality review", review="quality", reviewThread="T9",
                              answer="quality: nothing to fix."),                   # its review's verdict last
            ran(4, "T3"), {"id": "m5", "thread": "T3", "text": "and the docs", "at": AT, "state": "held"},  # yours, held
            ran(6, "T4", state="stopped"),                                          # a run that broke off
            ran(7, "T5", answer=""),                                                # answered with nothing
            ran(8, "T6"), {"id": "m9", "thread": "T6", "text": "x", "at": AT, "state": "deleted"},  # deleted after it
        ]
        for lazy in (False, True):       # the live page cuts its waiting rows down: the mark stays on them
            threads, taken = self.seen(lazy=lazy)
            self.assertEqual(taken, {"T1", "T6"})
            self.assertEqual({tid for tid, t in threads.items() if t.get("redecidable")}, taken, lazy)
            if lazy:
                self.assertTrue(threads["T1"].get("lazyStub") and threads["T2"].get("lazyStub"))

    def test_the_mark_reads_the_whole_history_where_the_page_reads_only_the_latest_messages(self):
        # the page may read only each thread's latest two messages from the database; its mark still reads the whole
        # history, as the server does. T1 was asked about an earlier run, and its own run since sits behind two
        # answers its review sent: the server takes it. T2 was asked about that run of its own: the question is theirs
        # Thread "3" ran, and a message filed under the number 3 (not its id) came after: the server skips that one
        asked = {**PARKED, **ASKED}
        store.state["threads"] = {
            "T1": need("T1", **dict(asked, lastDecision=dict(ASKED["lastDecision"], run="m0"))),
            "T2": need("T2", **dict(asked, lastDecision=dict(ASKED["lastDecision"], run="m4"))),
            "3": need("3", **PARKED)}
        store.state["messages"] = [m for i, tid in ((1, "T1"), (4, "T2")) for m in (
            ran(i, tid), ran(i + 1, tid, reviewThread="T9", answer="quality: nothing to fix."),
            ran(i + 2, tid, reviewThread="T9", answer="quality: nothing to fix."))] + [ran(7, "3")]
        store.flush(cache=False)
        store.state["messages"].append({"id": "m8", "thread": 3, "text": "x", "at": AT, "state": "queued"})
        with store.lock:
            recent = payload._recent_from_db(store.state, store.state["threads"], None)
            assert recent is not None, "the page must read the database here"
            self.assertEqual([m["id"] for m in recent[0]["T1"]], ["m2", "m3"])     # T1's own run is not among them
            taken = {tid for tid, _ in decisions.waiting_threads()}
            marks = [{tid for tid, t in payload.page_state(store.state, **kw)["threads"].items() if t.get("redecidable")}
                     for kw in ({}, {"lazy": True}, {"lazy": True, "use_db": True}, {"tabs": {"all"}, "use_db": True})]
            alone = {tid: bool(payload.page_state(store.state, only_tid=tid, use_db=True)["threads"][tid].get("redecidable"))
                     for tid in ("T1", "T2", "3")}
        self.assertEqual(taken, {"T1", "3"})
        self.assertEqual(marks, [taken] * 4)
        self.assertEqual(alone, {"T1": True, "T2": False, "3": True})

    def test_a_thread_picked_to_be_decided_again_is_not_offered_until_its_turn_ends(self):
        # "decide again" on two threads decides them one after the other. While the first is decided, the second
        # waits its turn: the server refuses to pick it a second time, so the page no longer offers it
        store.state["threads"] = {"T1": parked("T1"), "T2": parked("T2")}
        store.state["messages"] = [ran(1, "T1"), ran(2, "T2")]
        threads, taken = self.seen()
        self.assertEqual(taken, {"T1", "T2"})
        self.assertEqual({tid for tid, t in threads.items() if t.get("redecidable")}, taken)
        started, release = [], threading.Event()

        def decide(tid, last, summary, **kw):     # the engine's call, held until the test lets it go
            started.append(tid)
            release.wait(10)

        before = set(threading.enumerate())
        decisions.decide_next = decide
        try:
            self.assertEqual(decisions.redecide_waiting("decide again", only=["T1", "T2"]), ["T1", "T2"])
            until(lambda: started == ["T1"])
            threads, taken = self.seen()
            self.assertTrue(threads["T1"].get("deciding"))
            self.assertFalse(threads["T2"].get("deciding"))
            self.assertFalse(threads["T1"].get("redecidable") or threads["T2"].get("redecidable"))
            self.assertEqual(taken, set())
            self.assertEqual(decisions.redecide_waiting("decide again", only=["T2"]), [])    # refused meanwhile
            stubs, _ = self.seen(lazy=True)
            self.assertTrue(stubs["T2"].get("lazyStub"))
            self.assertFalse(stubs["T2"].get("redecidable"))
        finally:
            # let both turns end and wait for the worker while the stand-in still decides, also when a check above
            # failed: tearDown puts the real decide_next back, which must never run for these threads
            release.set()
            workers = set(threading.enumerate()) - before
            for worker in workers:
                worker.join(10)
        self.assertFalse([w.name for w in workers if w.is_alive()])
        until(lambda: started == ["T1", "T2"] and not decisions._again
              and not any(t.get("deciding") for t in store.state["threads"].values()))
        threads, taken = self.seen()
        self.assertEqual(taken, {"T1", "T2"})          # each waits as it stood: the server takes it again
        self.assertEqual({tid for tid, t in threads.items() if t.get("redecidable")}, taken)


if __name__ == "__main__":
    unittest.main()
