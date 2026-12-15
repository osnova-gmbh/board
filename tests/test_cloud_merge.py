"""A cloud thread's green pull request is merged by the board from this PC (board/cloudmerge.py): allowed, refused
(not the thread's pull request, red checks, stale head, repository without the admin-merge rule, not a cloud thread) and
the text the cloud thread is told. No GitHub is called. Run:  python -I tests\\test_cloud_merge.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-merge-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import cloud, cloudmerge, config, ownbranches, policy, store, threads
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

SHA = "0123456789abcdef0123456789abcdef01234567"
NEW = "f" * 40
COMMIT = "a" * 40


def repo(name, url):
    d = TMP / name
    d.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=d, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", url], cwd=d, check=True, capture_output=True)
    return d


BOARD = repo("board", "https://github.com/osnova-gmbh/board.git")
OTHER = repo("other", "https://github.com/osnova-gmbh/other.git")
own_before_real = ownbranches.of
RULE = {"repo": "osnova-gmbh/board", "allow": ["admin-merge"], "note": "", "added_by": "the user",
        "added_at": "2026-12-11T10:00:00+0100", "id": "r1"}


class Base(unittest.TestCase):
    def setUp(self):
        store.state["threads"] = {"T9": {"id": "T9", "title": "x", "engine": "claude", "cloud": True, "cwd": str(BOARD),
                                         "run": "idle"},
                                  "T8": {"id": "T8", "title": "y", "engine": "claude", "cwd": str(BOARD), "run": "idle"},
                                  "T7": {"id": "T7", "title": "z", "engine": "claude", "cloud": True, "cwd": str(OTHER),
                                         "run": "idle"}}
        store.state["messages"] = []
        self.pol = {**policy.load(), "repo_rules": [RULE]}
        self.patches = [(policy, "load", lambda: self.pol), (ownbranches, "of", lambda tid: self.own.get(tid, frozenset()))]
        self.old = [getattr(m, n) for m, n, _ in self.patches]
        for m, n, v in self.patches:
            setattr(m, n, v)
        self.own = {"T9": frozenset({"feat/mine"}), "T7": frozenset({"feat/mine"})}
        self.pr = {"state": "OPEN", "headRefName": "feat/mine", "headRefOid": SHA, "isCrossRepository": False,
                   "baseRefName": "main", "mergeCommit": {"oid": COMMIT}}
        self.checks = "green"
        self.ran: list[list[str]] = []
        policy.PR_STATE = lambda sel, repo, cwd, head: self.checks
        self.meta = {"default_branch": "main", "protected": True}
        cloudmerge.VIEW = lambda args, cwd: self.meta if args[:1] == ["api"] else self.pr
        cloudmerge.RUN = lambda args, cwd: (self.ran.append(args) or (0, "merged"))

    def tearDown(self):
        for (m, n, _), o in zip(self.patches, self.old, strict=True):
            setattr(m, n, o)
        policy.PR_STATE = None
        cloudmerge.VIEW, cloudmerge.RUN = policy._gh_json, cloudmerge._gh


class Parse(unittest.TestCase):
    def test_the_line_is_read_once_in_lower_case(self):
        a = f"DONE: x\nMERGE REQUEST: osnova-gmbh/board#12 {SHA.upper()}\nMERGE REQUEST: osnova-gmbh/board#12 {SHA}"
        self.assertEqual(cloudmerge.parse(a), [("osnova-gmbh/board", 12, SHA)])

    def test_no_line_a_short_sha_or_a_line_in_the_middle_of_a_sentence(self):
        self.assertEqual(cloudmerge.parse("all green"), [])
        self.assertEqual(cloudmerge.parse("MERGE REQUEST: osnova-gmbh/board#12 0123abc"), [])
        self.assertEqual(cloudmerge.parse(f"I would end with MERGE REQUEST: osnova-gmbh/board#12 {SHA}"), [])


class Allowed(Base):
    def test_ordinary_merge_requires_verified_unprotected_base_and_never_uses_admin(self):
        self.pol["repo_rules"] = []
        self.meta["protected"] = True
        self.assertFalse(cloudmerge.request("T9", "osnova-gmbh/board", 12, SHA)["ok"])
        self.meta["protected"] = False
        self.assertTrue(cloudmerge.request("T9", "osnova-gmbh/board", 12, SHA)["ok"])
        self.assertEqual(self.ran, [["pr", "merge", "12", "-R", "osnova-gmbh/board", "--merge", "--match-head-commit", SHA]])


    def test_a_green_own_pull_request_is_merged_with_the_admin_flags_pinned_to_the_head(self):
        res = cloudmerge.request("T9", "osnova-gmbh/board", 12, SHA)
        self.assertEqual(res, {"ok": True, "reason": "", "commit": COMMIT})
        self.assertEqual(self.ran, [["pr", "merge", "12", "-R", "osnova-gmbh/board", "--admin", "--merge",
                                     "--match-head-commit", SHA]])

    def test_the_thread_is_told_the_merge_commit_and_how_to_watch_main_through_rest(self):
        text = cloudmerge.reply_text("osnova-gmbh/board", 12, SHA, cloudmerge.request("T9", "osnova-gmbh/board", 12, SHA))
        self.assertIn(COMMIT, text)
        self.assertIn("actions/runs?branch=main", text)
        self.assertIn("select(.head_sha==\"" + COMMIT + "\")", text)
        self.assertNotIn("gh run watch", text)          # that one is GraphQL-free too, but REST is what is promised

    def test_an_answer_with_the_line_enqueues_the_outcome_for_the_thread(self):
        sent = []
        old, work = threads.enqueue, cloudmerge._work
        threads.enqueue = lambda tid, text, **kw: sent.append((tid, text, kw))
        started = []
        # handle() does the work on a thread of its own: left running, it merged into the next test's stand-in after
        # this test ended (the next test then saw a merge it never asked for). Here the work runs in the test itself.
        cloudmerge._work = lambda tid, reqs: started.append((tid, reqs))
        try:
            msg = {"state": "answered", "answer": f"green.\nMERGE REQUEST: osnova-gmbh/board#12 {SHA}"}
            self.assertTrue(cloudmerge.handle("T9", msg))
            self.assertFalse(cloudmerge.handle("T9", msg))             # once per message
            for _ in range(50):
                if started:
                    break
                time.sleep(0.02)
            self.assertEqual(started, [("T9", cloudmerge.parse(msg["answer"]))])
            work("T9", cloudmerge.parse(msg["answer"]))
        finally:
            threads.enqueue, cloudmerge._work = old, work
        self.assertEqual(sent[-1][0], "T9")
        self.assertIn(COMMIT, sent[-1][1])


class Refused(Base):
    def no(self, why, repo="osnova-gmbh/board", tid="T9", sha=SHA):
        res = cloudmerge.request(tid, repo, 12, sha)
        self.assertFalse(res["ok"], res)
        self.assertIn(why, res["reason"])
        self.assertEqual(self.ran, [])            # never merged

    def test_not_the_threads_own_pull_request(self):
        self.own["T9"] = frozenset({"feat/other-thread"})
        self.no("not this thread's own")

    def test_missing_native_evidence_gives_an_actionable_fail_closed_remedy(self):
        store.state["threads"]["T9"].update(engine="codex", cloudToolEvents=False, cloudSid="remote-session")
        self.own["T9"] = frozenset()
        self.no("no recorded creation or push command")
        reason = cloudmerge.refusal("T9", "osnova-gmbh/board", 12, SHA)[0]
        for text in ("same thread", "fresh feature branch", "user's choice", "Do not replay commands"):
            self.assertIn(text, reason)

    def test_main_is_nobodys_own_branch_and_a_fork_is_not_either(self):
        self.pr["headRefName"] = "main"
        self.own["T9"] = frozenset({"main"})
        self.no("not this thread's own")
        self.pr.update(headRefName="feat/mine", isCrossRepository=True)
        self.no("not this thread's own")

    def test_all_protected_and_shared_branches_refuse_even_with_a_record(self):
        for branch in ("main", "master", "staging", "production", "prod", "release", "release/1", "release-1"):
            with self.subTest(branch=branch):
                self.pr["headRefName"] = branch
                self.own["T9"] = frozenset({branch})
                self.no("not this thread's own")
        self.pr["headRefName"] = "shared/team"
        self.own["T9"] = frozenset()
        self.own["T7"] = frozenset({"shared/team"})
        self.no("no recorded creation or push command")

    def test_a_pull_request_into_staging_is_not_merged(self):
        self.pr["baseRefName"] = "staging"
        self.no("not into main")

    def test_an_unreadable_default_branch_refuses(self):
        self.meta = None
        self.no("could not read the default branch")

    def test_known_limit_ownbranches_knows_names_not_repositories(self):
        """Pins today's behaviour (the user's decision, 13 Dec): a branch is the thread's own by its name alone, so a
        same-named branch in the thread folder's repository passes. What bounds it: the request must name that
        repository, which must have the admin-merge rule, and the PR must be same-repository, open, green and into the
        default branch. A repository other than the folder's never passes (test_a_rule_for_another_repository...)."""
        res = cloudmerge.request("T9", "osnova-gmbh/board", 12, SHA)       # feat/mine, as any author's PR could be
        self.assertTrue(res["ok"])
        self.assertEqual(ownbranches.of("T9"), frozenset({"feat/mine"}))     # names only: no repository is recorded

    def test_red_checks(self):
        self.checks = "red"
        self.no("a check of this head failed")

    def test_pending_checks(self):
        self.checks = "pending"
        self.no("have not all finished green")

    def test_stale_head_that_moved(self):
        self.pr["headRefOid"] = NEW
        self.no("it moved")

    def test_a_head_behind_main_with_a_file_in_common(self):
        self.checks = "behind"
        self.no("Merge main into your branch")

    def test_a_repository_without_the_rule(self):
        self.pol = {**self.pol, "repo_rules": []}
        self.no("no admin-merge rule")

    def test_a_rule_for_another_repository_does_not_reach_this_one(self):
        self.no("no admin-merge rule", tid="T7", repo="osnova-gmbh/board")       # T7's folder is the other repository

    def test_a_thread_that_runs_on_this_pc_merges_itself(self):
        self.no("only a thread that runs in the cloud", tid="T8")

    def test_an_unknown_thread_and_a_pull_request_github_does_not_show(self):
        self.no("does not know this thread", tid="T404")
        self.pr = None
        self.no("could not read")

    def test_github_refusing_the_merge_is_passed_on(self):
        cloudmerge.RUN = lambda args, cwd: (1, "Pull request is not mergeable")
        res = cloudmerge.request("T9", "osnova-gmbh/board", 12, SHA)
        self.assertFalse(res["ok"])
        self.assertIn("not mergeable", res["reason"])

    def test_the_refusal_text_tells_the_thread_what_to_do(self):
        self.checks = "red"
        res = cloudmerge.request("T9", "osnova-gmbh/board", 12, SHA)
        text = cloudmerge.reply_text("osnova-gmbh/board", 12, SHA, res)
        self.assertIn("did not merge", text)
        self.assertIn("MERGE REQUEST", text)


class FromTheRun(Base):
    """The path a real run takes: the cloud log's Bash steps make the branch the thread's own, and the answer's line
    reaches cloudmerge through runs.read_run."""
    def setUp(self):
        super().setUp()
        f = ownbranches._file("T9")
        if f is not None and f.exists():
            f.unlink()                            # nothing recorded by an earlier test

    def run_log(self, answer, command="git push -u origin feat/mine"):
        from unittest import mock
        from board import runs
        store.state["threads"]["T9"]["run"] = "running"
        own_before = ownbranches.of
        ownbranches.of = own_before_real          # the real record, not the test's fixed set
        msg = {"id": "m1", "thread": "T9", "text": "go", "state": "running", "at": store.now()}
        store.state["messages"].append(msg)
        lines = [{"type": "assistant", "message": {"content": [
                     {"type": "tool_use", "name": "Bash", "input": {"command": command}}]}},
                 {"type": "result", "is_error": False, "result": answer, "total_cost_usd": 0.01}]
        try:
            with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)), \
                    mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                    mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(cloudmerge, "_work") as work:
                runs.read_run("T9", msg, 0, TMP / "T9-r.jsonl")
        finally:
            ownbranches.of = own_before
        return work, msg

    def test_an_answer_with_the_line_starts_the_merge_and_the_pushed_branch_is_the_threads_own(self):
        work, msg = self.run_log(f"DONE: x\nMERGE REQUEST: osnova-gmbh/board#12 {SHA}\nLEFT: nothing")
        self.assertTrue(msg["mergeAsked"])
        self.assertIn("feat/mine", own_before_real("T9"))
        work.assert_called_once_with("T9", [("osnova-gmbh/board", 12, SHA)])

    def test_an_answer_without_the_line_starts_nothing(self):
        work, msg = self.run_log("DONE: x")
        self.assertNotIn("mergeAsked", msg)
        work.assert_not_called()

    def test_a_branch_the_thread_never_pushed_is_not_its_own(self):
        self.run_log("DONE: x", command="git status")
        self.assertNotIn("feat/mine", own_before_real("T9"))


class ThePrompt(unittest.TestCase):
    def test_every_cloud_message_says_to_use_the_board_and_not_gh_pr_merge_graphql_or_rest(self):
        cfg = cloud.run_config("T9", {"title": "x", "cwd": str(BOARD)}, "do it")
        self.assertIn(cloud.MERGE_RULE, cfg["text"])
        self.assertIn("above your closing lines", cloud.MERGE_RULE)
        for words in ("Never merge with `gh pr merge`", "GraphQL", "PUT /pulls/<n>/merge", "MERGE REQUEST: <owner/repo>#<n>",
                      "full head sha", "through REST"):
            self.assertIn(words, cloud.MERGE_RULE)

    def test_the_handover_no_longer_says_never_merged(self):
        store.state["threads"] = {"T9": {"id": "T9", "title": "x", "cwd": str(BOARD)}}
        store.state["messages"] = []
        self.assertNotIn("never merged", cloud.handover("T9", store.state["threads"]["T9"]))

    def test_the_request_line_the_prompt_teaches_is_one_the_board_reads(self):
        line = "MERGE REQUEST: <owner/repo>#<n> <full head sha>".replace("<owner/repo>", "o/r").replace("<n>", "5") \
            .replace("<full head sha>", SHA)
        self.assertEqual(cloudmerge.parse(line), [("o/r", 5, SHA)])

    def test_request_uses_extended_gh_memo_budget(self):
        store.state["threads"] = {"T9": {"id": "T9", "title": "x", "engine": "codex", "cloud": True, "cwd": str(BOARD)}}
        observed = []

        def fake_view(args, cwd):
            memo = policy._GH_MEMO.get()
            observed.append((memo is not None, (memo["deadline"] - time.monotonic()) if memo else 0.0))
            return None

        before = cloudmerge.VIEW
        try:
            cloudmerge.VIEW = fake_view
            res = cloudmerge.request("T9", "osnova-gmbh/board", 12, SHA)
        finally:
            cloudmerge.VIEW = before
        self.assertFalse(res["ok"])
        self.assertTrue(observed and observed[0][0])
        self.assertGreater(observed[0][1], 20.0)


if __name__ == "__main__":
    unittest.main()
