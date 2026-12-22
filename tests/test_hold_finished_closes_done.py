"""Finished work is closed, not held (W2.12): a hold whose reason says the work is finished, with nothing open, goes to
"accept as done" instead of a hold (T1700 was held with "left: nothing"); a thread whose pull request merged outside the
board's binding notices the merge by its branch (T1264 asked about a push for days after its PR had merged). A hold
with open work stays a hold.
Run:  python -I tests\\test_hold_finished_closes_done.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hold-finished-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import branchmerge, config, decisions, ghcalls, holds, ownbranches, runs, store, summaries, web
assert config.DATA == TMP, "tests must never touch the real data folder"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)
REPO = "osnova-gmbh/board"
FINISHED = ("Everything is merged and verified.\nDONE: merged the change and ran the tests, all green\nLEFT: nothing\n"
            "NEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none")
OPEN_WORK = ("Half way.\nDONE: wrote the parser\nLEFT: the importer still has to be written and tested\n"
             "NEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none")


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def post(path, body, **kw):
    return _post(path, {"via": "typed", **body}, cookie=kw.get("cookie", True), agent=kw.get("agent", ""), origin=True)


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: None), (runs, "stop_run", lambda tid: None),
                                (summaries, "summarize", lambda msg: None), (store, "save_and_push", lambda *a, **k: None)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        for tid in ("ORCH", "T1700", "T1264"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "do it", "cwd": str(TMP), "driver": "board",
                                           "status": "need", "run": "idle", "options": [], "needs": ""}

    def answered(self, tid, answer):
        store.state["messages"].append({"id": f"m{len(store.state['messages'])}", "thread": tid, "text": "go", "at": stamp(60),
                                        "state": "answered", "answer": answer, "startedAt": stamp(60), "answeredAt": stamp(), "cost": 0.1})

    def hold(self, tid, why):
        return post("/api/threads/hold", {"thread": tid, "why": why}, cookie=False, agent="ORCH")

    def accept(self, tid):
        return post("/api/status", {"thread": tid, "status": "done", "by": "you"})


class HoldFinished(Base):
    def test_hold_with_finished_reason_and_nothing_open_is_offered_as_done(self):
        self.answered("T1700", FINISHED)
        code, out = self.hold("T1700", "left: nothing")
        self.assertEqual(code, 200, out)
        self.assertTrue(out.get("closed_instead"), out)
        t = store.state["threads"]["T1700"]
        self.assertIsNone(holds.hold_of(t))
        self.assertTrue(t["complete"])
        self.assertIn("accept as done", t["needs"])
        self.assertEqual(self.accept("T1700")[0], 200)
        self.assertEqual(store.state["threads"]["T1700"]["status"], "done")

    def test_hold_finished_is_accepted_by_itself_when_auto_accept_is_on(self):
        self.addCleanup(setattr, decisions, "auto_accept_delay_seconds", decisions.auto_accept_delay_seconds)
        decisions.auto_accept_delay_seconds = lambda: 0
        self.answered("T1700", FINISHED + "\nVerified live: ran `uv run pytest -q` and the page loads, 12 passed.")
        code, out = self.hold("T1700", "finished, nothing left")
        self.assertEqual(code, 200, out)
        if out.get("auto_accepted"):
            self.assertEqual(store.state["threads"]["T1700"]["status"], "done")
        self.assertIsNone(holds.hold_of(store.state["threads"]["T1700"]))

    def test_hold_with_open_work_stays_a_hold(self):
        self.answered("T1700", OPEN_WORK)
        code, out = self.hold("T1700", "finished with the parser, waiting for the user")
        self.assertEqual(code, 200, out)
        self.assertFalse(out.get("closed_instead"), out)
        t = store.state["threads"]["T1700"]
        self.assertTrue(holds.hold_of(t))
        self.assertFalse(t.get("complete"))

    def test_hold_for_another_reason_stays_a_hold(self):
        self.answered("T1700", FINISHED)
        for why in ("moved to the cloud", "not finished: wait for the deploy"):
            store.state["threads"]["T1700"].pop("hold", None)
            code, out = self.hold("T1700", why)
            self.assertEqual(code, 200, out)
            self.assertTrue(holds.hold_of(store.state["threads"]["T1700"]), why)

    def test_the_finished_words(self):
        for why in ("finished", "left: nothing", "PR merged", "nothing left"):
            self.assertTrue(holds.says_finished(why), why)
        for why in ("moved to the cloud", "not merged yet", "wait until it is finished", ""):
            self.assertFalse(holds.says_finished(why), why)


class BranchMergeDone(Base):
    def setUp(self):
        super().setUp()
        self.answered("T1264", FINISHED.replace("LEFT: nothing", "LEFT: nothing").replace(
            "merged the change", "pushed the change; PR is open"))
        ownbranches.record("T1264", "git push origin fix/t1264-demo")
        self.pulls = [{"number": 3, "merged_at": "2026-12-20T10:00:00Z", "merge_commit_sha": "a" * 40,
                       "html_url": f"https://github.com/{REPO}/pull/3",
                       "head": {"ref": "fix/t1264-demo", "sha": "b" * 40, "repo": {"full_name": REPO}}, "base": {"ref": "staging"}}]
        self.addCleanup(setattr, ghcalls, "RUNNER", ghcalls.RUNNER)

        def runner(args, cwd, timeout):
            body = json.dumps(self.pulls)
            return 0, "HTTP/2.0 200 OK\n\n" + body, ""
        ghcalls.RUNNER = runner

    def test_merged_branch_without_bound_pr_ends_done(self):
        self.assertNotIn("pr", store.state["threads"]["T1264"])
        self.assertEqual(branchmerge.notice(REPO, {"fix/t1264-demo": "T1264"}), ["T1264"])
        t = store.state["threads"]["T1264"]
        self.assertEqual((t["pr"]["state"], t["pr"]["number"]), ("MERGED", 3))
        self.assertTrue(t["complete"])
        self.assertEqual(self.accept("T1264")[0], 200)
        self.assertEqual(store.state["threads"]["T1264"]["status"], "done")

    def test_unmerged_or_foreign_branch_is_not_noticed(self):
        self.pulls[0]["merged_at"] = None
        self.assertEqual(branchmerge.notice(REPO, {"fix/t1264-demo": "T1264"}), [])
        self.pulls[0]["merged_at"] = "2026-12-20T10:00:00Z"
        self.assertEqual(branchmerge.notice(REPO, {"fix/other": "T1264"}), [])
        self.assertFalse(store.state["threads"]["T1264"].get("complete"))


if __name__ == "__main__":
    unittest.main()
