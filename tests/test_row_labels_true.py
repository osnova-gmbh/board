"""Row labels say what is true (T499). A thread that waits is not "working"; an expired stop is "needs you"; a run that
ended is not "running". The page is drawn from a state in a headless browser (tests/page_replay.py).
Run:  python -I tests/test_row_labels_true.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-row-labels-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
import page_replay

PAGE = (HERE / "static" / "board.js").read_text(encoding="utf-8")


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def th(tid, **kw):
    t = {"id": tid, "title": "thread " + tid, "status": "working", "run": "idle", "updated": stamp(600), "needs": "",
         "options": [], "cwd": str(TMP)}
    t.update(kw)
    return t


def replay(*threads):
    st = {"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done"}, **{t["id"]: t for t in threads}},
          "messages": [], "permissions": []}
    got = page_replay.run(st, filt="all")
    if not got:
        raise unittest.SkipTest("the browser on this machine gave no page at all")
    return got["rows"]


@unittest.skipUnless(page_replay.BROWSER, "no Chrome or Edge on this machine")
class Rows(unittest.TestCase):
    def test_handoff_says_on_whom(self):
        row = replay(th("T1", handoff={"item": "route the digest", "at": stamp(60)}))["T1"]
        self.assertEqual(row["tab"], "need")
        r = row["line"]
        self.assertIn("waiting on the orchestrator", r)
        self.assertIn("route the digest", r.lower())
        self.assertNotRegex(r, r"\bworking\b(?! now)")

    def test_wait_for_says_on_what(self):
        row = replay(th("T1", waitFor={"text": "CI on PR 12", "set": stamp(60)}))["T1"]
        self.assertEqual(row["tab"], "need")
        r = row["line"]
        self.assertIn("waiting for: ci on pr 12", r.lower())

    def test_parked_outside_says_on_what(self):
        row = replay(th("T1", status="need", parked={"on": "outside", "note": "the vendor's reply", "at": stamp(60)}))["T1"]
        self.assertEqual(row["tab"], "need")
        r = row["line"]
        self.assertIn("waiting for something outside: the vendor's reply", r.lower())

    def test_a_running_thread_still_says_working(self):
        r = replay(th("T1", run="running", effective={"state": "working", "kind": "activity"}))["T1"]
        self.assertEqual(r["tab"], "working")
        self.assertIn("working", r["line"])

    def test_idle_external_wait_with_pending_summary_is_not_working(self):
        state = {"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done"},
                             "T1": th("T1", status="need", parked={"on": "outside", "note": "decision service", "at": stamp(10)})},
                 "messages": [{"id": "m1", "thread": "T1", "text": "go", "state": "answered", "at": stamp(20),
                               "answeredAt": stamp(10), "answer": "Blocked."}], "permissions": []}
        row = page_replay.run(state, filt="all")["rows"]["T1"]
        self.assertEqual(row["tab"], "need")
        self.assertNotRegex(row["line"], r"\bworking\b")
        self.assertIn("decision service", row["line"])
        self.assertIn("decide again", row["line"])

    def test_expired_stop_says_needs_you(self):
        eff = {"state": "needs", "kind": "expired:handoff", "owner": "user", "why": "an item", "until": stamp(60)}
        r = replay(th("T1", handoff={"item": "x", "at": stamp(99999)}, effective=eff))["T1"]
        self.assertEqual(r["tab"], "need")
        self.assertIn("needs you", r["line"])
        self.assertNotIn("waiting on the orchestrator", r["line"])

    def test_ended_run_is_not_running(self):
        # run still says "running" but its only message is answered (T410, 23:44)
        st = {"threads": {"ORCH": {"id": "ORCH", "title": "o", "status": "done"},
                          "T1": th("T1", status="need", run="running", needs="what next?")},
              "messages": [{"id": "m1", "thread": "T1", "text": "go", "state": "answered", "at": stamp(900),
                            "answeredAt": stamp(700), "answer": "ok"}], "permissions": []}
        got = page_replay.run(st, filt="all")
        if not got:
            self.skipTest("no page")
        r = got["rows"]["T1"]
        self.assertEqual(r["tab"], "need")
        self.assertNotIn("working now", r["line"])
        st["messages"][0]["state"] = "running"
        r = page_replay.run(st, filt="all")["rows"]["T1"]
        self.assertEqual(r["tab"], "working")

    def test_source_has_no_blanket_busy(self):
        self.assertNotIn("t.limit||t.handoff||t.waitFor", PAGE)


if __name__ == "__main__":
    unittest.main()
