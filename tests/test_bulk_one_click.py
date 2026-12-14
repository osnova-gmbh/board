"""One click for the many: every thread that only waits for "accept as done" closes together, and every green pull
request that is the only step left merges together (13 Dec: 45 threads waited for the user, almost all for one click).
The board marks those threads (acceptReady, mergeStep) in what the page gets; the routes check each thread again.
Run:  python -I tests\\test_bulk_one_click.py
"""
import atexit
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-bulk-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)       # a standalone run leaves no folder behind
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import bulk, config, ghcalls, grants, orch, payload, policy, runs, store, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"

FIXED = "the goal looks reached: accept as done"


class FakeRequest(web.H):
    def __init__(self, path, body, cookie=True):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self.out = None

    def _agent(self):
        return ""

    def _agent_refused(self, who, what, **facts):
        pass

    def _refuse(self, code, why):
        self.out = (code, {"error": why})

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


def thread(tid, **kw):
    t = {"id": tid, "title": f"work {tid}", "status": "need", "driver": "board", "cwd": str(TMP), "run": "idle",
         "complete": True, "needs": FIXED, "left": "nothing", "options": [], "updated": "2026-12-13T10:00:00Z"}
    t.update(kw)
    return t


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"ORCH": thread("ORCH", status="need", complete=False, needs="", left="")},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.sent = []
        for mod, name in ((store, "save_and_push"), (runs, "start_run"), (threads, "enqueue"), (orch, "user_answered"),
                          (policy, "repo_identity"), (ghcalls, "RUNNER"), (policy, "PR_STATE"), (policy, "_gh_json")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
        store.save_and_push = lambda: None
        runs.start_run = lambda tid, msg: None
        self.flagged = []
        threads.enqueue = lambda tid, text, *a, **k: (self.sent.append((tid, text)), self.flagged.append(k))
        bulk._IDENTITY.clear()
        orch.user_answered = lambda tid, text: None
        policy.repo_identity = lambda cwd: "acme/widget"

    def add(self, tid, **kw):
        store.state["threads"][tid] = thread(tid, **kw)

    def flags(self):
        with store.lock:
            return payload.page_state(store.state)["threads"]


class AcceptReady(Base):
    def test_only_a_finished_quiet_thread_is_marked(self):
        self.add("T1")                                                      # finished, nothing left
        self.add("T2", options=[{"label": "check quality", "text": "q", "review": "quality"}],
                 needs=FIXED + ", or pick an extra below")                  # optional extras next to accept
        self.add("T3", complete=False, needs="pick one", options=[{"label": "a", "text": "a"}])    # a real decision
        self.add("T4", left="restart the board")                            # something is left
        self.add("T5", run="running")                                       # still running
        self.add("T6", snoozeUntil="2999-01-01T00:00:00Z")                  # snoozed on purpose
        self.add("T7", hold={"by": "user", "why": "stopped"})               # held
        self.add("T8", parked={"note": "waits"})                            # parked
        self.add("T9", status="done")                                       # already done
        self.add("T10", waitingReview="T11")                                # its review runs elsewhere
        self.add("T12", needs="the goal looks reached: accept as done, and deploy it to staging")   # more than accept
        store.state["messages"].append({"id": "m1", "thread": "T13", "text": "go on", "state": "queued", "at": "x"})
        self.add("T13")                                                     # a message waits for it
        store.state["permissions"].append({"id": "p1", "thread": "T14", "state": "waiting", "at": "x"})
        self.add("T14")                                                     # a permission card waits for the user
        got = {tid for tid, t in self.flags().items() if t.get("acceptReady")}
        self.assertEqual(got, {"T1", "T2"})

    def test_the_orchestrator_and_probes_never_are(self):
        store.state["threads"]["ORCH"] = thread("ORCH")
        self.add("T1", kind="probe")
        self.assertEqual({t for t, v in self.flags().items() if v.get("acceptReady")}, set())

    def test_accept_all_closes_the_ready_ones_only_and_names_the_rest(self):
        self.add("T1")
        self.add("T2", options=[{"label": "check quality", "text": "q"}])
        self.add("T3", complete=False, needs="pick one")
        self.add("T4", goAheads={"user": {"push-default": {"at": "x"}}})
        out = post("/api/bulk/accept", {"threads": ["T1", "T2", "T3", "T4", "T99"]})
        self.assertEqual(out[0], 200)
        self.assertEqual(out[1]["closed"], ["T1", "T2", "T4"])
        self.assertEqual({s["id"] for s in out[1]["skipped"]}, {"T3", "T99"})
        for tid in ("T1", "T2", "T4"):
            t = store.state["threads"][tid]
            self.assertEqual((t["status"], t["complete"]), ("done", False))
        self.assertEqual(store.state["threads"]["T3"]["status"], "need")      # a decision stays with the user
        self.assertNotIn("goAheads", store.state["threads"]["T4"])   # a go-ahead ends with the thread

    def test_a_thread_that_changed_since_the_page_was_drawn_is_skipped(self):
        self.add("T1")
        store.state["threads"]["T1"]["run"] = "running"                     # its run started meanwhile
        out = post("/api/bulk/accept", {"threads": ["T1"]})
        self.assertEqual(out[1]["closed"], [])
        self.assertEqual(store.state["threads"]["T1"]["status"], "need")

    def test_only_the_user_may_ask(self):
        self.add("T1")
        code, _ = post("/api/bulk/accept", {"threads": ["T1"]}, cookie=False)
        self.assertEqual(code, 403)
        self.assertEqual(store.state["threads"]["T1"]["status"], "need")

    def test_a_bad_list_is_refused(self):
        for bad in ("T1", [1], list("x" * 201)):
            self.assertEqual(post("/api/bulk/accept", {"threads": bad})[0], 400)


class MergeStep(Base):
    def step(self, **kw):
        self.add("T1", complete=False, needs="", left="merge PR #23 (yours)", **kw)
        return self.flags()["T1"].get("mergeStep")

    def test_a_thread_whose_whole_step_is_a_merge_is_marked(self):
        self.assertEqual(self.step(), {"repo": "acme/widget", "pr": 23})

    def test_the_words_may_differ_but_not_add_a_step(self):
        for said, ok in (("Merge pull request #7.", True), ("merge the green PR #7", True),
                         ("merge https://github.com/acme/widget/pull/7", True),
                         ("merge PR #23; then delete the branch", False), ("merge PR #23 and deploy", False),
                         ("merge PR #23 into staging", False), ("check CI, then merge PR #23", False),
                         ("merge https://github.com/other/thing/pull/7", False), ("merge it", False)):
            with self.subTest(said):
                self.add("T1", complete=False, needs="", left=said)
                self.assertEqual(bool(self.flags()["T1"].get("mergeStep")), ok)

    def test_not_when_something_else_is_open_or_it_runs(self):
        self.assertIsNone(self.step(run="running"))
        self.assertIsNone(self.step(options=[{"label": "deploy it", "text": "d"}]))
        self.add("T2", complete=False, needs="pick one", left="merge PR #5")
        self.assertIsNone(self.flags()["T2"].get("mergeStep"))             # a question and a step: two things

    def test_a_merge_runs_only_for_a_green_head_and_tells_the_thread(self):
        self.step()
        calls = []
        policy._gh_json = lambda args, cwd: {"headRefOid": "a" * 40, "baseRefName": "main", "state": "OPEN", "isDraft": False}
        policy.PR_STATE = lambda sel, repo, cwd, head: "green"
        ghcalls.RUNNER = lambda args, cwd, timeout: (calls.append(args) or (0, "", ""))
        prev = bulk.merge_preview(["T1"])
        self.assertEqual([(p["id"], p["ok"]) for p in prev], [("T1", True)])
        self.assertEqual(calls, [])                                         # looking merges nothing
        out = post("/api/bulk/merge", {"threads": ["T1"]})[1]
        self.assertEqual(out["merged"], [{"id": "T1", "pr": 23}])
        self.assertEqual(calls, [["pr", "merge", "23", "-R", "acme/widget", "--merge", "--match-head-commit", "a" * 40]])
        self.assertEqual([tid for tid, _ in self.sent], ["T1"])
        self.assertIn("#23", self.sent[0][1])
        self.assertTrue(self.flagged[0].get("auto"))                        # the board's message: never read as the user's own words
        self.assertFalse(grants._mine(self.flagged[0]))
        self.assertEqual(store.state["threads"]["T1"]["left"], "")

    def test_a_red_behind_or_pending_pull_request_is_left_alone(self):
        self.step()
        policy._gh_json = lambda args, cwd: {"headRefOid": "b" * 40, "baseRefName": "main", "state": "OPEN", "isDraft": False}
        calls = []
        ghcalls.RUNNER = lambda args, cwd, timeout: (calls.append(args) or (0, "", ""))
        for state in ("red", "behind", "pending", "unknown", "moved"):
            with self.subTest(state):
                policy.PR_STATE = lambda sel, repo, cwd, head, s=state: s
                out = bulk.merge_all(["T1"])
                self.assertEqual(out["merged"], [])
                self.assertEqual(len(out["skipped"]), 1)
        self.assertEqual(calls, [])
        self.assertEqual(self.sent, [])

    def test_a_conflicting_pull_request_is_never_promised_as_a_merge(self):
        # the dialog's "green" is the board's merge check read from GitHub's own answers: a head that contains the base
        # but that GitHub calls conflicting is no merge (the real pr_check, not a stand-in)
        self.step()
        policy.PR_STATE = None
        head = "d" * 40
        view = {"headRefOid": head, "baseRefName": "main", "state": "OPEN", "isDraft": False, "mergeStateStatus": "DIRTY",
                "mergeable": "CONFLICTING", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        policy._gh_json = lambda args, cwd: {"behind_by": 0} if args[0] == "api" else dict(view)
        calls = []
        ghcalls.RUNNER = lambda args, cwd, timeout: (calls.append(args) or (0, "", ""))
        prev = bulk.merge_preview(["T1"])
        self.assertEqual([p["ok"] for p in prev], [False])
        self.assertEqual(bulk.merge_all(["T1"])["merged"], [])
        self.assertEqual(calls, [])
        view.update(mergeStateStatus="CLEAN", mergeable="MERGEABLE")          # the same head, clean: it merges
        self.assertEqual([p["ok"] for p in bulk.merge_preview(["T1"])], [True])

    def test_one_question_to_github_per_pull_request_and_the_repository_is_read_once(self):
        # the preview and the merge each ask `gh pr view` once for a pull request (not once for the base and again for the
        # checks), and the folder's repository (a read of its .git config) is remembered, not read on every page build
        self.step()
        policy.PR_STATE = None
        asked, ident = [], []
        view = {"headRefOid": "e" * 40, "baseRefName": "main", "state": "OPEN", "isDraft": False, "mergeStateStatus": "CLEAN",
                "mergeable": "MERGEABLE", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        policy._gh_json = lambda args, cwd: (asked.append(args[:2]), {"behind_by": 0} if args[0] == "api" else dict(view))[1]
        policy.repo_identity = lambda cwd: (ident.append(cwd), "acme/widget")[1]
        bulk._IDENTITY.clear()
        self.assertEqual([p["ok"] for p in bulk.merge_preview(["T1"])], [True])
        self.assertEqual(asked.count(["pr", "view"]), 1)
        for _ in range(3):
            self.flags()
        self.assertEqual(len(ident), 1)

    def test_not_a_draft_not_another_base_branch_and_a_refusal_is_said(self):
        self.step()
        calls = []
        ghcalls.RUNNER = lambda args, cwd, timeout: (calls.append(args) or (1, "", "head branch was modified"))
        policy.PR_STATE = lambda sel, repo, cwd, head: "green"
        for view in ({"baseRefName": "staging"}, {"baseRefName": "main", "isDraft": True}, {"baseRefName": "main", "state": "CLOSED"}):
            with self.subTest(view):
                policy._gh_json = lambda args, cwd, v=view: {"headRefOid": "c" * 40, "state": "OPEN", "isDraft": False, **v}
                self.assertEqual(bulk.merge_all(["T1"])["merged"], [])
        self.assertEqual(calls, [])
        policy._gh_json = lambda args, cwd: {"headRefOid": "c" * 40, "baseRefName": "main", "state": "OPEN", "isDraft": False}
        out = bulk.merge_all(["T1"])                                        # green, but GitHub refuses the merge
        self.assertEqual(out["merged"], [])
        self.assertIn("head branch was modified", out["skipped"][0]["why"])
        self.assertEqual(self.sent, [])

    def test_a_thread_that_is_not_a_merge_step_any_more_is_skipped(self):
        self.add("T1")
        out = bulk.merge_all(["T1"])
        self.assertEqual((out["merged"], len(out["skipped"])), ([], 1))


if __name__ == "__main__":
    unittest.main()
