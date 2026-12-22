"""Merge authorization with real Git, ownership, policy, persistence and processes; only the GitHub service is a fake `gh` executable."""
import datetime
import json
import os
import subprocess
import stat
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from test_real_http_lifecycle import BoardCase

FAKE_GH = Path(__file__).resolve().parent / "fixtures" / "fake_gh.py"


class CloudMergeCase(BoardCase):
    """The real repositories, policy and fake `gh` of the merge tests, without tests of its own: the files
    test_cloud_merge_repeated_*.py use it too, so their long runs go to workers of their own."""

    def setUp(self):
        super().setUp()
        # Runs before the data folder is removed (cleanups run last-registered first).
        self._threads_before = set(threading.enumerate())
        self.addCleanup(self.join_board_threads)
        from board import cloudmerge, config, ghcalls, measurements, ownbranches
        # Merge telemetry writes to the disposable ledger on a worker thread.
        self.addCleanup(measurements._pending.join)
        self.cm, self.config, self.ghcalls, self.own = cloudmerge, config, ghcalls, ownbranches
        self.repo = self.data / "repo"
        self.repo.mkdir()
        self.remote = self.data / "origin.git"
        self.git(self.data, "init", "--bare", "-b", "main", str(self.remote))
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "file").write_text("base\n", encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "initial")
        self.base = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "remote", "add", "origin", str(self.remote))
        self.git(self.repo, "switch", "-c", "feat/mine")
        (self.repo / "file").write_text("feature\n", encoding="utf-8")
        self.git(self.repo, "commit", "-am", "feature")
        self.sha = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "push", "-u", "origin", "feat/mine")
        self.git(self.repo, "remote", "set-url", "origin", "https://github.com/osnova-gmbh/board.git")
        self.store.state.update(threads={"T9": {"id": "T9", "title": "work", "engine": "claude", "cloud": True,
                                "cwd": str(self.repo), "run": "idle", "status": "working", "waitingProbe": "provider-holder"}},
                                messages=[], permissions=[])
        self.store.state["threads"]["T9"]["reviewOk"] = {"quality": {"verdict": "approve",
            "src": [{"kind": "pr", "repo": "osnova-gmbh/board", "pr": 12, "head": self.sha}]}}
        self.own.record("T9", "git switch -c feat/mine")
        self.own.record_pushed("T9", "git push -u origin feat/mine")
        self.assertEqual(self.git(self.remote, "rev-parse", "feat/mine"), self.sha)
        self.policy_path = self.data / "policy.json"
        os.environ["BOARD_POLICY"] = str(self.policy_path)
        self.write_policy(admin=True)
        self.pr = {"state": "OPEN", "headRefName": "feat/mine", "headRefOid": self.sha, "isCrossRepository": False,
                   "baseRefName": "main", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                   "statusCheckRollup": [{"name": "tests", "conclusion": "SUCCESS"}], "mergeCommit": {"oid": self.sha}, "comments": []}
        self.protection = True
        self.default = "main"
        self.remote_error = ""
        self.state_file, self.log_file = self.data / "gh-state.json", self.data / "gh-calls.jsonl"
        self.log_file.write_text("", encoding="utf-8")
        self.hold = None
        self.visibility = "public"
        self.commits = None                    # the fake lists one plain commit at the pull request's head
        self.commits_error = ""
        cloudmerge._ATTRIBUTION_LOGGED.clear()
        self.install_gh()
        self.publish_github_state()
        self.addCleanup(lambda: self.assertEqual([c for c in self.gh_calls() if isinstance(c, dict)], []))
        self.store.flush()

    # A merge worker's reads and its landing each run under their own 30 s gh deadline (cloudmerge.request and
    # land_verified): it ends by then, however slowly its gh processes start.
    MERGE_WORKER_BOUND_S = 2 * 30.0 + 5

    def join_merge_workers(self, before):
        """Wait until every merge worker started since `before` has ended, within the worker's own deadline."""
        for worker in threading.enumerate():
            if worker not in before and getattr(worker, "_target", None) is self.cm._work:
                worker.join(timeout=self.MERGE_WORKER_BOUND_S)
                self.assertFalse(worker.is_alive(), f"Merge worker still running: {worker.name}")

    def settle_merge_threads(self):
        """Wait until the merge threads this test started have all ended: a worker, and the timer of the board's own
        look again, which starts a worker that may set the next timer. Each ends within the worker's own deadline."""
        while True:
            alive = [t for t in threading.enumerate() if t not in self._threads_before and t.is_alive()
                     and getattr(getattr(t, "function", None) or getattr(t, "_target", None), "__module__", "")
                     == "board.cloudmerge"]
            if not alive:
                return
            for worker in alive:
                worker.join(timeout=self.MERGE_WORKER_BOUND_S)
                self.assertFalse(worker.is_alive(), f"Merge thread still running: {worker.name}")

    def join_board_threads(self):
        """Every merge thread this test started ends before its data goes: a merge worker or the timer of the board's
        own look again keeps saving to board.db after the outcome is in memory, and Windows refuses to remove the open
        file (22 Dec 2026: WinError 32 on board.db in two of these tests)."""
        self.settle_merge_threads()
        # what they left to save is written now, as the board's own writer does (a conflict a test keeps is isolated)
        self.store.flush(isolate_conflicts=True)

    def install_gh(self):
        """Put a real `gh` executable first on PATH; production runs it through its normal subprocess path."""
        bin_dir = self.data / "bin"
        bin_dir.mkdir()
        if os.name == "nt":
            (bin_dir / "gh.cmd").write_text(f'@"{sys.executable}" "{FAKE_GH}" %*\r\n', encoding="utf-8")
        else:
            launcher = bin_dir / "gh"
            launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_GH}" "$@"\n', encoding="utf-8")
            launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
        self.enterContext(patch.dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                                     FAKE_GH_STATE=str(self.state_file), FAKE_GH_LOG=str(self.log_file)))

    def publish_github_state(self):
        self.state_file.write_text(json.dumps({
            "pr": self.pr, "protection": self.protection, "default": self.default, "base": self.base,
            "behind_by": int(self.git(self.repo, "rev-list", "--count", self.sha + "..main")),
            "remote_error": self.remote_error, "hold": self.hold, "visibility": self.visibility,
            "commits": self.commits, "commits_error": self.commits_error,
            "pr_text_error": getattr(self, "pr_text_error", ""),
            "branch_failures": getattr(self, "branch_failures", []),
            "branch_sleep": getattr(self, "branch_sleep", 0),
            "responses": getattr(self, "responses", [])}), encoding="utf-8")

    def gh_calls(self):
        return [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line]

    @property
    def mutations(self):
        return [c for c in self.gh_calls() if isinstance(c, list) and c[:2] == ["pr", "merge"]]

    def git(self, cwd, *args):
        return subprocess.check_output(["git", *self.config.GIT_SAFE, "-c", "user.name=test",
            "-c", "user.email=test@example.invalid", "-C", str(cwd), *args], text=True, stderr=subprocess.DEVNULL).strip()

    def write_policy(self, *, admin):
        self.policy_path.write_text(json.dumps({"preset": "strict", "repo_rules": [
            {"repo": "osnova-gmbh/board", "allow": ["admin-merge"], "note": "test rule", "added_by": "the user"}
        ] if admin else []}), encoding="utf-8")

    def request_merge(self, **kwargs):
        self.publish_github_state()
        return self.cm.request(kwargs.get("tid", "T9"), kwargs.get("repo", "osnova-gmbh/board"), 12, kwargs.get("sha", self.sha))

    def branch_reads(self):
        return [c for c in self.gh_calls() if isinstance(c, list) and c[:2] == ["api", "repos/osnova-gmbh/board/branches/main"]]

    def pending_handoffs(self):
        from board import events
        return [e for e in events.events_box()["pending"] if e["decision"] == "handoff"]


class CloudMerge(CloudMergeCase):
    def test_green_head_needs_its_own_approval_and_resolutions(self):
        t = self.store.state["threads"]["T9"]
        quality = t["reviewOk"]["quality"]
        quality["src"][0]["head"] = self.base
        self.assertFalse(self.request_merge()["ok"])
        quality["src"][0]["head"] = self.sha
        quality["verdict"] = "blocked"
        self.assertFalse(self.request_merge()["ok"])
        quality["verdict"] = "approve"
        t["reviewPending"] = {"T2": ["1"]}
        self.assertIn("T2.1", self.request_merge()["reason"])
        self.assertEqual(self.mutations, [])
        t["reviewPending"].clear()
        self.assertTrue(self.request_merge()["ok"])

    def test_green_owned_head_uses_real_policy_and_pinned_admin_command(self):
        self.assertEqual(self.request_merge(), {"ok": True, "reason": "", "commit": self.sha})
        self.assertIn("feat/mine", self.own.of("T9"))
        self.assertEqual(self.mutations, [["pr", "merge", "12", "-R", "osnova-gmbh/board", "--admin", "--merge",
                                          "--match-head-commit", self.sha]])
        saved = self.store.load()
        self.assertEqual(saved["threads"]["T9"]["cwd"], str(self.repo))
        self.assertTrue(any(e["decision"] == "cloud-merge" and e["head"] == self.sha
                            for e in self.store.recent_decisions("T9")))

    def test_request_passes_extended_budget_to_the_real_gh_process(self):
        # Observe the timeout the production code hands to its real subprocess call, then run the real call.
        budgets = []
        real_run = subprocess.run

        def observing_run(command, *args, **kwargs):
            if command[:3][-2:] == ["pr", "view"]:
                budgets.append(kwargs.get("timeout"))
            return real_run(command, *args, **kwargs)

        with patch("subprocess.run", observing_run):
            self.assertTrue(self.request_merge()["ok"])
        self.assertTrue(budgets)
        self.assertGreater(budgets[0], 20)

    def test_ordinary_merge_requires_verified_unprotected_base(self):
        self.write_policy(admin=False)
        self.assertFalse(self.request_merge()["ok"])
        self.assertEqual(self.mutations, [])
        self.protection = False
        self.assertTrue(self.request_merge()["ok"])
        self.assertNotIn("--admin", self.mutations[-1])

    def test_fail_closed_for_unowned_protected_fork_stale_closed_and_other_base(self):
        original = dict(self.pr)
        for change in ({"headRefName": "feat/other"}, {"headRefName": "main"}, {"isCrossRepository": True},
                       {"headRefOid": self.base}, {"state": "CLOSED"}, {"baseRefName": "staging"},
                       {"statusCheckRollup": [{"name": "tests", "conclusion": "FAILURE"}]},
                       {"statusCheckRollup": [{"name": "tests", "status": "IN_PROGRESS"}]}, {"statusCheckRollup": []}):
            with self.subTest(change=change):
                self.pr = {**original, **change}
                result = self.request_merge()
                self.assertFalse(result["ok"], result)
                self.assertTrue(result["reason"])
                self.assertEqual(self.mutations, [])
        self.pr = original
        self.own.record("T8", "git switch -c feat/mine")
        self.assertFalse(self.request_merge()["ok"])
        self.assertEqual(self.mutations, [])

    def test_real_main_advance_refuses_conflicting_head(self):
        self.git(self.repo, "switch", "main")
        (self.repo / "file").write_text("new main\n", encoding="utf-8")
        self.git(self.repo, "commit", "-am", "advance main")
        self.pr["mergeable"] = "CONFLICTING"
        result = self.request_merge()
        self.assertFalse(result["ok"])
        self.assertIn("does not contain", result["reason"])
        self.assertEqual(self.mutations, [])

    def test_missing_remote_metadata_local_or_unknown_thread_and_wrong_repo_refuse(self):
        self.assertFalse(self.request_merge(tid="unknown")["ok"])
        self.assertFalse(self.request_merge(repo="osnova-gmbh/other")["ok"])
        self.store.state["threads"]["T9"]["cloud"] = False
        self.assertFalse(self.request_merge()["ok"])
        self.store.state["threads"]["T9"]["cloud"] = True
        self.default = ""
        self.assertFalse(self.request_merge()["ok"])
        self.default = "main"
        self.pr = None
        self.assertFalse(self.request_merge()["ok"])
        self.assertEqual(self.mutations, [])

    def test_remote_mutation_refusal_is_returned_without_retry(self):
        self.remote_error = "Pull request is not mergeable"
        result = self.request_merge()
        self.assertFalse(result["ok"])
        self.assertIn(self.remote_error, result["reason"])
        self.assertEqual(len(self.mutations), 1)

    def test_same_refusal_survives_rounds_and_hands_off_once(self):
        self.pr["headRefOid"] = "b" * 40
        self.publish_github_state()
        t = self.store.state["threads"]["T9"]
        for i in range(5):
            msg = {"id": str(i), "thread": "T9", "state": "answered", "at": self.store.now(), "text": "merge"}
            self.store.state["messages"].append(msg)
            self.cm._work("T9", [("osnova-gmbh/board", 12, self.sha)], msg)
            for m in self.store.state["messages"]:
                m["state"] = "answered"
        self.assertFalse(self.mutations)
        self.assertEqual(t["handoff"]["msg"], "3")
        self.assertEqual(t["retry"]["lastFailure"], "merge-refused")
        self.assertEqual(sum(e["decision"] == "handoff" for e in self.store.state["orchEvents"]["pending"]), 1)

    def test_a_repeated_refusal_reaches_the_orchestrator_once_per_head_across_runs_that_clear_the_mark(self):
        """Each new run of the thread takes its handoff mark off and the orchestrator consumes the event; the same
        refusal of the same head still reaches the orchestrator once, however many runs repeat the request."""
        from board import events, limits
        self.pr["headRefOid"] = "b" * 40          # the request names an older head: the same refusal every time
        self.publish_github_state()
        t = self.store.state["threads"]["T9"]
        delivered = []
        for i in range(12):
            msg = {"id": str(i), "thread": "T9", "state": "answered", "at": self.store.now(), "text": "merge"}
            self.store.state["messages"].append(msg)
            self.cm._work("T9", [("osnova-gmbh/board", 12, self.sha)], msg)
            for m in self.store.state["messages"]:
                m["state"] = "answered"
            limits.flush_rest_events()
            delivered += self.pending_handoffs()
            events.events_box()["pending"].clear()   # the orchestrator took them
            t.pop("handoff", None)                   # the next run of the thread: runs.py takes the mark off
        self.assertFalse(self.mutations)
        self.assertEqual(len(delivered), 1, delivered)

    REPO = "osnova-gmbh/board"

    def bind_open_pr(self, number=956, head=None):
        from board import status
        with self.store.lock:
            status.bind_pr(self.store.state["threads"]["T9"], self.REPO, number, branch="feat/mine",
                           head=head or self.sha, state="OPEN", verified=True)

    def test_a_pull_request_that_closed_on_github_is_not_shown_open_on_its_thread(self):
        """Record of #956: closed without a merge two days before the board still showed it open."""
        from board import pr_sweep
        self.bind_open_pr()
        self.pr.update(state="CLOSED", baseRefName="staging", mergeCommit=None)
        self.publish_github_state()
        t = self.store.state["threads"]["T9"]
        self.assertEqual(pr_sweep.refresh_bindings(self.REPO, {12}), 1)     # GitHub's open list has no #956
        self.assertEqual(t["pr"]["state"], "CLOSED")
        self.assertEqual(t["pr"]["number"], 956)
        self.assertTrue(t["pr"]["verified"])
        self.assertEqual(pr_sweep.refresh_bindings(self.REPO, {12}), 0)     # settled: not read again
        self.assertEqual(len([c for c in self.gh_calls() if c[:3] == ["pr", "view", "956"]]), 1)

    def test_a_merged_pull_request_is_saved_as_merged_and_an_open_one_is_left_alone(self):
        from board import pr_sweep
        self.bind_open_pr(956)
        self.bind_open_pr(957)                              # the thread holds one binding: the latest
        t = self.store.state["threads"]["T9"]
        self.pr.update(state="MERGED", mergedAt="2026-12-20T01:30:28Z")
        self.publish_github_state()
        self.assertEqual(pr_sweep.refresh_bindings(self.REPO, set()), 1)
        self.assertEqual((t["pr"]["number"], t["pr"]["state"], t["pr"]["mergeCommit"]), (957, "MERGED", self.sha))
        self.bind_open_pr(958)
        self.pr.update(state="OPEN")
        self.publish_github_state()
        self.assertEqual(pr_sweep.refresh_bindings(self.REPO, set()), 0)    # gh says open: the list was cut short
        self.assertEqual(t["pr"]["state"], "OPEN")
        self.assertEqual(pr_sweep.refresh_bindings(self.REPO, {958}), 0)    # in the open list: no read at all
        self.assertEqual(pr_sweep.refresh_bindings("osnova-gmbh/other", set()), 0)

    def sweep_one(self, number, branch, base, owner="T9"):
        from board import pr_sweep
        raw = {"number": number, "headRefName": branch, "headRefOid": str(number % 10) * 40, "baseRefName": base,
               "isDraft": False, "isCrossRepository": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
               "updatedAt": "2026-12-22T09:00:00Z", "statusCheckRollup": []}
        pr = {"raw": raw, "number": number, "branch": branch, "draft": False, "fork": False, "head": raw["headRefOid"],
              "url": f"https://github.com/{self.REPO}/pull/{number}", "checks": []}
        w = {"threads": [owner] if owner else [], "prs": {}, "branches": {branch: owner} if owner else {},
             "cwd": str(self.repo), "sweep": True}
        policy = json.loads(self.policy_path.read_text(encoding="utf-8"))
        self.policy_path.write_text(json.dumps({**policy, "own_orgs": ["osnova-gmbh"]}), encoding="utf-8")
        pr_sweep.sweep(self.REPO, w, [pr], time.time())

    def test_every_open_pull_request_has_an_owner_and_a_next_step_and_a_stuck_one_is_told_once(self):
        from board import ciwatch, events, pr_sweep
        self.enterContext(patch.dict(os.environ, BOARD_TARGET_BRANCH="staging"))
        pending = events.events_box()["pending"]
        for _ in range(3):                                   # three looks at a pull request into the wrong branch
            self.sweep_one(20, "feat/x", "main")
        steps = pr_sweep.next_steps()
        self.assertEqual(steps[f"{self.REPO}#20"]["owner"], "T9")
        self.assertIn("retarget", steps[f"{self.REPO}#20"]["next"])
        self.assertTrue(steps[f"{self.REPO}#20"]["stuck"])
        self.assertEqual([(e["thread"], e["decision"]) for e in pending], [("T9", "pr-recovery")])
        self.assertIn(f"{self.REPO}#20", [i["key"] for i in ciwatch.open_items()])
        pending.clear()
        self.sweep_one(20, "feat/x", "main")              # nothing changed since it was told
        self.assertFalse(pending)
        self.sweep_one(20, "feat/x", "staging")              # retargeted: it has a next step and no open item
        self.assertFalse(pr_sweep.next_steps()[f"{self.REPO}#20"]["stuck"])
        self.assertNotIn(f"{self.REPO}#20", [i["key"] for i in ciwatch.open_items()])
        self.sweep_one(21, "feat/y", "release", owner="")    # a person's pull request: a step, no owner, no noise
        self.assertEqual(pr_sweep.next_steps()[f"{self.REPO}#21"]["owner"], "")
        self.assertFalse(pending)
        self.assertNotIn(f"{self.REPO}#20", pr_sweep.next_steps())   # not open any more: its step goes

    def test_sweep_admits_one_review_per_pr_head_and_kind(self):
        from board import pr_sweep, quiet, reviewgate
        # Keep admitted messages queued without launching an external agent.
        quiet.RESTARTING.set()
        self.addCleanup(quiet.RESTARTING.clear)
        repo = "osnova-gmbh/board"
        t = self.store.state["threads"]["T9"]
        t.update(cwd="", size="large", reviewOk={})
        messages = self.store.state["messages"]
        messages.append(dict(id="work", thread="T9", state="answered", text="work",
                             answer="Changed board/policy.py", at=self.store.now()))
        self.assertEqual(reviewgate.gate("T9", t)["review"], "quality")
        for head in (self.sha, self.base):
            for _ in range(3):
                self.assertFalse(pr_sweep.queue(repo, str(self.repo), dict(number=12, headRefOid=head), "T9"))
        self.assertEqual([m["recoveryHead"] for m in messages[1:]], [self.sha, self.base])
        messages[1]["state"] = "answered"
        seen = reviewgate.seen_of("work", dict(repo=repo, pr="12", head=self.sha))
        reviewgate.record("T9", t, "quality", "stop", "fix it", seen)
        pr_sweep._queue_review("T9", repo, 12, self.sha, "quality")
        # A newer verdict can replace the parent's snapshot. The child retains the old one.
        self.store.state["threads"]["R"] = dict(reviewSeen=seen, reviewKind="quality", reviewVerdict="stop", reviewDone=True)
        reviewgate.record("T9", t, "quality", "ok", "", dict(seen, head=self.base))
        pr_sweep._queue_review("T9", repo, 12, self.sha, "quality")
        pr_sweep._queue_review("T9", repo, 13, self.sha, "quality")
        pr_sweep._queue_review("T9", repo, 12, self.sha, "security")
        self.assertEqual([(m["recoveryPr"], m["review"]) for m in messages[3:]],
                         [(13, "quality"), (12, "security")])

    def test_merge_and_sweep_share_the_same_review_request(self):
        from board import pr_sweep, quiet
        quiet.RESTARTING.set()
        self.addCleanup(quiet.RESTARTING.clear)
        self.store.state["threads"]["T9"].pop("reviewOk")
        repo = "osnova-gmbh/board"
        for _ in range(2):
            self.cm._work("T9", [(repo, 12, self.sha)])
            pr_sweep._queue_review("T9", repo, 12, self.sha, "quality")
        self.assertEqual([m.get("review") for m in self.store.state["messages"]], ["quality"])
        self.assertFalse(self.mutations)

    def test_unusable_review_pass_hands_off_once_without_landing(self):
        from board import events
        quality = self.store.state["threads"]["T9"]["reviewOk"]["quality"]
        quality["verdict"] = "ok"
        for _ in range(2):
            self.cm._work("T9", [("osnova-gmbh/board", 12, self.sha)])
        self.assertEqual([e["decision"] for e in events.events_box()["pending"]], ["handoff"])
        self.assertFalse(self.store.state["messages"])
        self.assertFalse(self.mutations)

    def test_merge_handoffs_survive_consumption_and_allow_changed_head_or_reason(self):
        from board import events
        repo = "osnova-gmbh/board"
        self.pr["statusCheckRollup"] = []
        pending = events.events_box()["pending"]
        for change in ({}, {"headRefOid": self.base}, {"state": "MERGED"},
                       {"state": "OPEN", "headRefName": "feat/other"}, {"headRefName": "feat/mine"}):
            self.pr.update(change)
            self.publish_github_state()
            if change.get("headRefName") == "feat/mine":
                self.write_policy(admin=False)
            reqs = [(repo, 12, self.pr["headRefOid"])]
            self.cm._work("T9", reqs)
            self.assertEqual(len(pending), 1, change)
            self.assertEqual(pending.pop()["decision"], "handoff")
            self.cm._work("T9", reqs)
            self.assertFalse(pending)
        self.store.flush()
        self.assertEqual(len(self.store.load()["threads"]["T9"]["mergeRefusals"]), 5)
        self.assertFalse(self.store.state["messages"])
        self.assertFalse(self.mutations)

    def test_failed_checks_prompt_once_and_green_can_still_land(self):
        reqs = [("osnova-gmbh/board", 12, self.sha)]
        self.pr["statusCheckRollup"][0]["conclusion"] = "FAILURE"
        self.publish_github_state()
        self.cm._work("T9", reqs)
        self.cm._work("T9", reqs)
        messages = self.store.state["messages"]
        self.assertEqual(len(messages), 1)
        self.assertIn("Fix that", messages[0]["text"])
        self.pr["statusCheckRollup"][0]["conclusion"] = "SUCCESS"
        self.publish_github_state()
        self.cm._work("T9", reqs)
        self.assertEqual(len(self.mutations), 1)
        self.assertIn("board merged", messages[-1]["text"])

    def test_actual_worker_enqueues_one_durable_outcome(self):
        msg = {"id": "finished", "thread": "T9", "state": "answered", "text": "work", "at": self.store.now(),
               "answer": f"DONE: work\nMERGE REQUEST: osnova-gmbh/board#12 {self.sha}"}
        self.store.state["messages"].append(msg)
        before = set(threading.enumerate())
        self.assertTrue(self.cm.handle("T9", msg))
        self.assertFalse(self.cm.handle("T9", msg))
        # The outcome is saved when the worker ends: wait for that, not for a fixed time. Its gh processes took over
        # 5 s on a loaded Windows runner (22 Dec 2026) and the outcome came after the test had given up.
        self.join_merge_workers(before)
        saved = self.store.load()
        outcomes = [m for m in saved["messages"] if m["id"] != "finished"]
        if not outcomes:
            self.fail("merge outcome was not durably enqueued")
        self.assertEqual(len(outcomes), 1)
        self.assertIn(self.sha, outcomes[0]["text"])
        self.assertIn("actions/runs?branch=main", outcomes[0]["text"])
        self.assertEqual(outcomes[0]["state"], "queued")
        self.assertEqual(len(self.mutations), 1)
        self.assertTrue(saved["messages"][0]["mergeAsked"])

    def test_blocked_remote_read_releases_store_lock_for_real_http(self):
        self.start_server()
        entered, release = self.data / "gh-entered", self.data / "gh-release"
        self.hold = {"entered": str(entered), "release": str(release)}
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.request_merge)
            try:
                deadline = time.monotonic() + 5
                while not entered.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(entered.exists(), "the real gh process never started its read")
                self.assertIn("T9", self.api("state")["threads"])
            finally:
                release.touch()
            self.assertTrue(future.result(timeout=10)["ok"])


    def test_a_failed_branch_read_is_retried_and_named_and_never_merges(self):
        for failures, named in ((["HTTP 403: Resource not accessible by integration"] * 3, "no permission (HTTP 403)"),
                                (["HTTP 502: Bad Gateway"] * 3, "HTTP 502"),
                                (["timed out"] * 3, "timed out"),
                                (["malformed"] * 3, "no protected flag")):
            self.log_file.write_text("", encoding="utf-8")
            self.branch_failures = failures
            with patch.object(self.cm, "PROTECTION_WAITS", (0, 0)):
                res = self.request_merge()
            self.assertFalse(res["ok"], named)
            self.assertIn(named, res["reason"])
            self.assertNotIn("could not verify branch protection.", res["reason"])
            self.assertEqual(len(self.branch_reads()), 3)
            self.assertEqual(self.mutations, [])
        # Unprotected is only ever a read answer, also when no admin-merge rule exists.
        self.write_policy(admin=False)
        self.branch_failures = ["HTTP 500: boom"] * 3
        with patch.object(self.cm, "PROTECTION_WAITS", (0, 0)):
            res = self.request_merge()
        self.assertFalse(res["ok"])
        self.assertIn("HTTP 500", res["reason"])
        self.assertEqual(self.mutations, [])

    def test_every_kind_of_failed_branch_read_is_temporary_and_recovers_without_a_stand_in_text(self):
        # 404, 403, 5xx and a malformed body through the real gh subprocess; each is retried to the bound, named,
        # flagged temporary for the board's own re-look, merges nothing, and the same read recovers on its last try.
        for failure, named in (("HTTP 404: Not Found", "HTTP 404"), ("HTTP 403: Resource not accessible", "no permission (HTTP 403)"),
                               ("HTTP 503: Service Unavailable", "HTTP 503"), ("malformed", "no protected flag")):
            with self.subTest(failure=failure):
                self.log_file.write_text("", encoding="utf-8")
                self.branch_failures = [failure] * 3
                info = {}
                with patch.object(self.cm, "PROTECTION_WAITS", (0, 0)):
                    res = self.request_merge()
                    self.publish_github_state()                           # the scripted failures are used up: script them again
                    why, mode = self.cm.landing_gate("osnova-gmbh/board", 12, self.sha, str(self.repo), "main",
                                                     [{"allow": ["admin-merge"]}], self.pr, "direct", info)
                self.assertFalse(res["ok"])
                self.assertIn(named, res["reason"])
                self.assertIn(named, why)
                self.assertTrue(info.get("mergeTemporary"))
                self.assertEqual(mode, "")
                self.assertEqual(len(self.branch_reads()), 6)             # three reads for the request, three for the direct gate call
                self.assertEqual(self.mutations, [])
                self.branch_failures = [failure] * 2                   # recovers on the third read: the merge proceeds
                self.log_file.write_text("", encoding="utf-8")
                with patch.object(self.cm, "PROTECTION_WAITS", (0, 0)):
                    self.assertTrue(self.request_merge()["ok"])
                self.assertEqual(len(self.branch_reads()), 3)
                self.assertEqual(len(self.mutations), 1)

    def test_a_branch_read_that_really_times_out_is_named_and_never_merges(self):
        from board import policy
        self.branch_sleep = 5
        self.publish_github_state()
        with patch.object(self.cm, "PROTECTION_WAITS", (0, 0)), policy.gh_memo(timeout_s=1.5):
            started = time.monotonic()
            value, why = self.cm._read_protection("osnova-gmbh/board", "main", str(self.repo))
        self.assertIsNone(value)
        self.assertIn("timed out", why)
        if os.name != "nt":
            # Bounded by the request's deadline, not the 5 s sleep. On Windows the stand-in is a .cmd launcher whose
            # Python child keeps the output pipe open after the launcher is killed, so only the named reason is checked.
            self.assertLess(time.monotonic() - started, 4)
        self.branch_sleep = 0
        self.assertEqual(self.mutations, [])

    def test_the_branch_read_and_its_wait_hold_no_store_lock(self):
        self.branch_failures = ["HTTP 502: Bad Gateway"] * 3
        self.publish_github_state()
        result = {}
        with patch.object(self.cm, "PROTECTION_WAITS", (0.6, 0.6)):
            worker = threading.Thread(target=lambda: result.update(r=self.cm._read_protection("osnova-gmbh/board", "main", str(self.repo))))
            worker.start()
            try:
                for _ in range(8):                               # across the reads and both waits
                    time.sleep(0.2)
                    self.assertTrue(self.store.lock.acquire(timeout=1), "store.lock was held during the protection read")
                    self.store.lock.release()
            finally:
                worker.join(timeout=15)
        self.assertEqual(result["r"][0], None)
        self.assertIn("HTTP 502", result["r"][1])

    def test_one_failed_branch_read_does_not_refuse_a_finished_pull_request(self):
        self.branch_failures = ["HTTP 502: Bad Gateway"]
        with patch.object(self.cm, "PROTECTION_WAITS", (0, 0)):
            self.assertTrue(self.request_merge()["ok"])
        self.assertEqual(len(self.branch_reads()), 2)
        self.assertEqual(len(self.mutations), 1)

    def test_a_temporary_refusal_goes_to_no_agent_and_the_board_lands_it_on_its_own_look(self):
        from board import limits, quiet
        quiet.RESTARTING.set()
        self.addCleanup(quiet.RESTARTING.clear)
        self.branch_failures = ["HTTP 502: Bad Gateway"] * 3
        self.publish_github_state()
        reqs = [("osnova-gmbh/board", 12, self.sha)]
        with patch.object(self.cm, "PROTECTION_WAITS", (0, 0)), patch.object(limits, "RETRY_SECS_RUN", (0.05, 0.05, 0.05)):
            self.cm._work("T9", reqs)
            self.assertEqual(self.store.state["messages"], [])      # nothing for an agent while the board looks again
            self.assertFalse(self.mutations)
            self.settle_merge_threads()          # the board's look again and its landing, however slow gh starts
        self.assertEqual(len(self.mutations), 1)
        self.assertEqual(len(self.branch_reads()), 4)             # 3 failed reads, then the board's own look
        self.assertEqual(len(self.store.state["messages"]), 1)
        self.assertIn("board merged", self.store.state["messages"][-1]["text"])
        self.assertNotIn("mergeRefusals", self.store.state["threads"]["T9"])
        self.assertFalse(self.pending_handoffs())

    def test_a_branch_read_that_keeps_failing_hands_off_once_after_the_board_looked_again(self):
        from board import limits, quiet
        quiet.RESTARTING.set()
        self.addCleanup(quiet.RESTARTING.clear)
        self.branch_failures = ["HTTP 403: Resource not accessible"] * 60
        self.publish_github_state()
        with patch.object(self.cm, "PROTECTION_WAITS", (0, 0)), patch.object(limits, "RETRY_SECS_RUN", (0.05, 0.05, 0.05)):
            self.cm._work("T9", [("osnova-gmbh/board", 12, self.sha)])
            self.settle_merge_threads()          # every look again, then the one handoff
        self.assertEqual(len(self.pending_handoffs()), 1)
        self.assertIn("no permission (HTTP 403)", str(self.pending_handoffs()[0]))
        self.assertEqual(len(self.branch_reads()), 12)            # the first look and three more, three reads each
        self.assertEqual(self.store.state["messages"], [])
        self.assertEqual(self.mutations, [])

    def commit_reads(self):
        return [c for c in self.gh_calls() if isinstance(c, list) and c[:1] == ["api"]
                and c[1].startswith("repos/osnova-gmbh/board/pulls/12/commits?")]

    def test_a_clean_pull_request_into_a_public_repository_merges_after_its_commits_are_read(self):
        # 120 commits: two pages. A trailer word inside a sentence is no trailer.
        self.commits = [[f"{n:040x}", f"step {n}\n\nExplain why Co-Authored-By: lines stay out"] for n in range(119)]
        self.commits.append([self.sha, "feature"])
        self.assertEqual(self.request_merge(), {"ok": True, "reason": "", "commit": self.sha})
        self.assertEqual([c[1].split("?")[1] for c in self.commit_reads()], ["per_page=100&page=1", "per_page=100&page=2"])
        self.assertEqual(len(self.mutations), 1)

    def test_a_public_pull_request_with_an_attribution_commit_is_refused_with_the_rebuild_instruction(self):
        from board import quiet
        quiet.RESTARTING.set()                 # the refusal stays queued for the thread: no model starts
        self.addCleanup(quiet.RESTARTING.clear)
        for line, named in (("Co-Authored-By: Someone <noreply@example.invalid>", "Co-Authored-By:"),
                            ("co-authored-by: x <x@example.invalid>", "co-authored-by:"),
                            ("Claude-Session: https://example.invalid/s", "Claude-Session:"),
                            ("🤖 Generated with [Claude Code](https://example.invalid)", "a generated-by footer"),
                            ("generated by claude code", "a generated-by footer")):
            with self.subTest(line=line):
                self.commits = [["a" * 40, f"first part\n\n{line}"], [self.sha, "feature"]]
                result = self.request_merge()
                self.assertFalse(result["ok"], result)
                for text in ("is public", "aaaaaaaaaa (" + named + ")", "clean commits", "new branch from the current main",
                             "open a new pull request into main", "close #12", "never force-push"):
                    self.assertIn(text, result["reason"])
                self.assertEqual(self.mutations, [])
        # The board's own sweep shares the gate: refused there too, never merged.
        why, mode = self.cm.landing_gate("osnova-gmbh/board", 12, self.sha, str(self.repo), "main",
                                         [{"allow": ["admin-merge"]}], self.pr, "direct", {}, tid="T9")
        self.assertIn("never force-push", why)
        self.assertEqual(mode, "")
        # One decision of its own kind per head, and one message to the thread for repeated identical refusals.
        refused = [e for e in self.store.recent_decisions("T9") if e["decision"] == "cloud-merge-attribution-refused"]
        self.assertEqual([(e["repo"], e["pr"], e["head"], e["commits"]) for e in refused],
                         [("osnova-gmbh/board", 12, self.sha, ["aaaaaaaaaa"])])
        self.store.state["messages"].clear()
        for _ in range(3):
            self.cm._work("T9", [("osnova-gmbh/board", 12, self.sha)])
        self.assertEqual(len(self.store.state["messages"]), 1)
        self.assertIn("close #12", self.store.state["messages"][0]["text"])
        self.assertFalse(self.pending_handoffs())
        self.assertEqual(self.mutations, [])

    def test_a_private_repository_is_not_refused_for_attribution(self):
        self.commits = [[self.sha, "feature\n\nCo-Authored-By: Someone <noreply@example.invalid>"]]
        for visibility in ("private", "internal"):
            with self.subTest(visibility=visibility):
                self.visibility = visibility
                self.log_file.write_text("", encoding="utf-8")
                self.assertTrue(self.request_merge()["ok"])
                self.assertEqual(self.commit_reads(), [])
                self.assertEqual(len(self.mutations), 1)

    def test_an_unreadable_commit_list_or_visibility_never_merges_and_the_board_looks_again(self):
        for change in ({"commits_error": "HTTP 502: Bad Gateway"}, {"commits_error": "HTTP 403: Resource not accessible"},
                       {"visibility": "unknown"}, {"commits": [["b" * 40, "feature"]]}, {"commits": []}):
            with self.subTest(change=change):
                vars(self).update(change)
                info = {}
                self.publish_github_state()
                result = self.cm.request("T9", "osnova-gmbh/board", 12, self.sha, _info_out=info)
                self.assertFalse(result["ok"])
                self.assertIn("looks again by itself", result["reason"])
                self.assertTrue(info.get("mergeTemporary"))
                self.assertEqual(self.mutations, [])
                self.commits_error, self.visibility, self.commits = "", "public", None
        # Through the worker: nothing goes to the thread while the commits are unreadable, and the board's own
        # later look merges once GitHub lists them again.
        from board import limits, quiet
        quiet.RESTARTING.set()
        self.addCleanup(quiet.RESTARTING.clear)
        self.commits_error = "HTTP 502: Bad Gateway"
        self.publish_github_state()
        with patch.object(limits, "RETRY_SECS_RUN", (0.5, 0.5, 0.5)):
            self.cm._work("T9", [("osnova-gmbh/board", 12, self.sha)])
            self.assertEqual(self.store.state["messages"], [])
            self.assertFalse(self.mutations)
            self.commits_error = ""
            self.publish_github_state()
            deadline = time.monotonic() + 15
            while not self.store.state["messages"] and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertEqual(len(self.mutations), 1)
        self.assertIn("board merged", self.store.state["messages"][-1]["text"])
        self.assertFalse(self.pending_handoffs())

    def queue_requests(self):
        return [c for c in self.gh_calls() if isinstance(c, list) and c[:2] in (["pr", "comment"], ["pr", "merge"])]

    def test_a_description_footer_never_reaches_a_squash_queue_and_lands_once_removed(self):
        # The real case: Trunk squashed a pull request with clean commits and made its description the commit body.
        footer = "Summary of the change.\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_"
        for mode in ("trunk", "trunk-direct", "github", "direct"):
            with self.subTest(mode=mode), patch.dict(os.environ, BOARD_MERGE_QUEUE=mode):
                self.pr["body"] = footer
                result = self.request_merge()
                self.assertFalse(result["ok"], result)
                for text in ("is public", "title or description of pull request #12", "a generated-by footer",
                             "squash merge", "PATCH repos/osnova-gmbh/board/pulls/12", "keep the commits"):
                    self.assertIn(text, result["reason"])
                self.assertEqual(self.queue_requests(), [])
        logged = [e for e in self.store.recent_decisions("T9") if e["decision"] == "cloud-merge-attribution-refused"]
        self.assertEqual([(e["where"], e["head"]) for e in logged], [("description", self.sha)])
        # A title carries it too; a clean title and description land on the Trunk route.
        self.pr.update(body="Summary of the change.", title="Fix it (generated with Claude Code)")
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk"):
            self.assertFalse(self.request_merge()["ok"])
            self.pr["title"] = "Fix it"
            result = self.request_merge()
        self.assertTrue(result["ok"] and result["queued"], result)
        self.assertEqual([c[-1] for c in self.queue_requests()], ["/trunk merge"])

    def test_a_squash_route_refuses_commits_whose_author_would_become_a_co_author_trailer(self):
        # The real case: Trunk's squash added `Co-authored-by: Claude <noreply@anthropic.com>` because the pull
        # request's own clean commit had Claude as its author, not the account that opened the pull request.
        for author in ("claude", None):              # another account, or an e-mail no GitHub account claims
            for mode in ("trunk", "trunk-direct", "github"):
                with self.subTest(author=author, mode=mode), patch.dict(os.environ, BOARD_MERGE_QUEUE=mode):
                    self.commits = [[self.sha, "feature", author]]
                    result = self.request_merge()
                    self.assertFalse(result["ok"], result)
                    for text in ("squash merge", "Co-authored-by:", "not the pull request's author (owner)",
                                 self.sha[:10], "authored as owner's account", "new branch from the current main",
                                 "close #12", "never force-push"):
                        self.assertIn(text, result["reason"])
                    self.assertEqual(self.queue_requests(), [])
        logged = [e for e in self.store.recent_decisions("T9") if e["decision"] == "cloud-merge-attribution-refused"]
        self.assertEqual({e["where"] for e in logged}, {"co-authors"})
        # A direct merge keeps the commits as they are: no trailer is made, so it merges.
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="direct"):
            self.assertTrue(self.request_merge()["ok"])
        # On the Trunk route, commits by the pull request's author queue.
        self.commits = [[self.sha, "feature", "owner"]]
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk"):
            result = self.request_merge()
        self.assertTrue(result["ok"] and result["queued"], result)

    def test_an_agents_own_admin_merge_is_a_merge_commit_and_makes_no_co_author_trailer(self):
        from board import policy
        self.commits = [[self.sha, "feature", "claude"]]
        # Its own admin merge is a merge commit: the commits keep their authors and no trailer is made.
        self.publish_github_state()
        got = policy.command_verdict(f"gh pr merge 12 --admin --merge --match-head-commit {self.sha}", str(self.repo),
                                     own_branches=["feat/mine"])
        self.assertEqual(got.action, "allow")
        self.assertEqual(self.queue_requests(), [])

    def test_an_agents_trunk_comment_is_the_admin_merge_step_and_only_the_board_submits_to_trunk(self):
        """22 Dec: the board held an agent's admin merge, the agent posted `/trunk merge`, and the queue landed it.
        Each of the queue's comments is the admin merge's step (merge-pr and skip-checks), and only the board submits
        to Trunk: an agent's comment is refused, also where its admin merge would wait for the user or go through."""
        from board import policy

        def verdict(command):
            self.publish_github_state()
            return policy.command_verdict(command, str(self.repo), own_branches=["feat/mine"])

        admin = f"gh pr merge 12 --admin --merge --match-head-commit {self.sha}"
        comments = ['gh pr comment 12 --body "/trunk merge"', 'gh pr comment 12 --body "/trunk merge --direct"',
                    "gh pr comment 12 --body 'LGTM\n/trunk merge'",
                    'gh api repos/osnova-gmbh/board/issues/12/comments -f body="/trunk merge"',
                    "gh api -X POST repos/osnova-gmbh/board/issues/12/comments --raw-field 'body=/trunk merge --direct'"]
        for admin_rule, admin_verdict in ((False, "user"), (True, "allow")):
            self.write_policy(admin=admin_rule)
            got = verdict(admin)
            self.assertEqual(got.action, admin_verdict)
            self.assertLessEqual({"merge-pr", "skip-checks"}, set(got.classes))   # the machine's setup may add its own
            for command in comments:
                with self.subTest(command=command, admin_rule=admin_rule):
                    got = verdict(command)
                    self.assertEqual((got.action, set(got.classes)), ("refuse", {"merge-pr", "skip-checks"}))
                    for text in ("only the board submits", "MERGE REQUEST", "there is no other route"):
                        self.assertIn(text, got.why)
        self.assertEqual(verdict('gh pr comment 12 --body "Please do not run /trunk merge yet"').action, "none")
        self.assertEqual(self.queue_requests(), [])

    def test_the_boards_own_trunk_submission_still_queues(self):
        for mode in ("trunk", "trunk-direct"):
            with self.subTest(mode=mode), patch.dict(os.environ, BOARD_MERGE_QUEUE=mode):
                result = self.request_merge()
                self.assertTrue(result["ok"] and result["queued"], result)
        self.assertEqual([c[-1] for c in self.queue_requests()], ["/trunk merge", "/trunk merge --direct"])

    def test_an_unreadable_description_merges_nothing_and_the_board_looks_again(self):
        self.pr_text_error = "HTTP 502: Bad Gateway"
        info = {}
        self.publish_github_state()
        result = self.cm.request("T9", "osnova-gmbh/board", 12, self.sha, _info_out=info)
        self.assertFalse(result["ok"])
        self.assertIn("title, description and author of pull request #12", result["reason"])
        self.assertTrue(info.get("mergeTemporary"))
        self.assertEqual(self.mutations, [])

    def test_an_agents_own_admin_merge_is_refused_for_a_description_footer(self):
        from board import policy
        self.pr["body"] = "Done.\n\nClaude-Session: https://example.invalid/s"

        def verdict(command):
            self.publish_github_state()
            return policy.command_verdict(command, str(self.repo), own_branches=["feat/mine"])

        got = verdict(f"gh pr merge 12 --admin --merge --match-head-commit {self.sha}")
        self.assertEqual(got.action, "refuse")
        self.assertIn("title or description of pull request #12", got.why)
        self.pr["body"] = "Done."
        self.assertEqual(verdict(f"gh pr merge 12 --admin --merge --match-head-commit {self.sha}").action, "allow")
        self.assertEqual(self.queue_requests(), [])

    def test_every_merge_queue_mode_posts_its_real_command_and_records_its_decision(self):
        modes = (("direct", "merge commit", "cloud-merge"), ("trunk", "Trunk Merge Queue", "cloud-merge-queued"),
                 ("trunk-direct", "Trunk Merge Queue", "cloud-merge-queued"), ("github", "GitHub Merge Queue", "cloud-merge-queued"))
        for mode, label, decision in modes:
            with self.subTest(mode=mode), patch.dict(os.environ, BOARD_MERGE_QUEUE=mode):
                result = self.request_merge()
                self.assertTrue(result["ok"], result)
                reply = self.cm.reply_text("osnova-gmbh/board", 12, self.sha, result)
                self.assertIn(label, reply)
                self.assertIn("#12", reply)
                self.assertIn("main's run", reply)
                entry = [e for e in self.store.recent_decisions("T9") if e["decision"].startswith("cloud-merge")][-1]
                self.assertEqual((entry["decision"], entry["queue"]), (decision, mode))
        calls = self.gh_calls()
        self.assertIn(["pr", "comment", "12", "-R", "osnova-gmbh/board", "--body", "/trunk merge --direct"], calls)
        self.assertTrue(any(c[:2] == ["pr", "merge"] and "--auto" in c for c in calls if isinstance(c, list)))

    def test_a_running_trunk_merge_is_not_queued_twice_and_a_failed_check_refuses(self):
        original = dict(self.pr)
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk-direct"):
            self.pr = {**original, "statusCheckRollup": original["statusCheckRollup"] + [{"context": "trunk-merge", "state": "PENDING"}]}
            result = self.request_merge()
            self.assertTrue(result["ok"] and result["already"], result)
            self.assertIn("Trunk Merge Queue", self.cm.reply_text("osnova-gmbh/board", 12, self.sha, result))
            self.assertEqual([c for c in self.gh_calls() if isinstance(c, list) and c[:2] in (["pr", "comment"], ["pr", "merge"])], [])
            self.pr = {**original, "statusCheckRollup": [{"name": "tests", "conclusion": "FAILURE"}]}
            self.assertFalse(self.request_merge()["ok"])
            self.assertEqual([c for c in self.gh_calls() if isinstance(c, list) and c[:2] in (["pr", "comment"], ["pr", "merge"])], [])

    def test_an_agents_trunk_comment_is_refused_whether_its_head_is_green_or_red(self):
        """Only the board submits to Trunk's queue. An agent's `gh pr comment` with a Trunk merge line is refused by the
        real policy on a green head and on a red one; a comment that only mentions the queue is no merge step."""
        from board import policy

        def verdict(command):
            self.publish_github_state()
            return policy.command_verdict(command, str(self.repo), own_branches=["feat/mine"])

        def comment(body):
            return verdict(f'gh pr comment 12 --body "{body}"')

        trunk_variants = ("/trunk merge", "/trunk merge --direct", "  /trunk   merge   --direct  ", "/trunk\tmerge\t--direct",
                          "LGTM\n/trunk merge", "Ready\r\n  /TRUNK   MERGE   --direct\r\nThanks", "/trunk merge --priority high")
        commands = ('gh pr comment 12 --body "hi" --body "/trunk merge --direct"', 'gh pr comment 12 --body="/trunk merge --direct"',
                    'gh pr comment 12 --edit-last --body "/trunk merge"')
        original = dict(self.pr)
        for rollup in (original["statusCheckRollup"], [{"name": "tests", "conclusion": "FAILURE"}]):
            self.pr = {**original, "statusCheckRollup": rollup}
            for body in trunk_variants:
                self.assertEqual(comment(body).action, "refuse", body)
            for command in commands:
                self.assertEqual(verdict(command).action, "refuse", command)
        self.pr = original
        self.assertIn("only the board submits a pull request to Trunk's queue", comment("/trunk merge").why)
        for body in ("ordinary comment", "Please do not run /trunk merge --direct yet", "/trunk cancel"):
            self.assertIn(comment(body).action, ("none", "allow"), body)
        self.assertEqual([c for c in self.gh_calls() if isinstance(c, list) and c[:2] == ["pr", "comment"]], [])

    def test_trunk_direct_queues_once_per_head_and_again_after_a_real_force_push(self):
        comments = lambda: [c[-1] for c in self.gh_calls() if isinstance(c, list) and c[:2] == ["pr", "comment"]]
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk-direct"):
            first = self.request_merge()
            self.assertTrue(first["ok"] and first["queued"], first)
            self.assertEqual(first["queue"], "trunk-direct")
            self.assertEqual(comments(), ["/trunk merge --direct"])
            self.assertIn("Trunk Merge Queue", self.cm.reply_text("osnova-gmbh/board", 12, self.sha, first))
            # The same head is not queued twice: the durable receipt on disk (and the posted comment) deduplicate it.
            self.pr["comments"] = [{"id": "IC_1", "author": {"login": "owner"}, "body": "/trunk merge --direct",
                                    "createdAt": "2026-01-03T00:00:00Z"}]
            second = self.request_merge()
            self.assertTrue(second["ok"] and second["already"], second)
            self.assertEqual(comments(), ["/trunk merge --direct"])
            # A real new commit on the owned branch, pushed, queues again even while the old comment remains.
            (self.repo / "file").write_text("feature, amended\n", encoding="utf-8")
            self.git(self.repo, "commit", "-am", "amend feature")
            new_head = self.git(self.repo, "rev-parse", "HEAD")
            self.git(self.repo, "remote", "set-url", "origin", str(self.remote))
            self.git(self.repo, "push", "origin", "feat/mine")
            self.git(self.repo, "remote", "set-url", "origin", "https://github.com/osnova-gmbh/board.git")
            self.own.record_pushed("T9", "git push origin feat/mine")
            self.pr["headRefOid"] = new_head
            refused = self.request_merge(sha=new_head)   # the approval was for the old head: a new head needs its own
            self.assertFalse(refused["ok"], refused)
            self.assertTrue(refused.get("review"), refused)
            self.assertEqual(comments(), ["/trunk merge --direct"])
            self.store.state["threads"]["T9"]["reviewOk"] = {"quality": {"verdict": "approve", "src": [
                {"kind": "pr", "repo": "osnova-gmbh/board", "pr": 12, "head": new_head}]}}
            third = self.request_merge(sha=new_head)
            self.assertTrue(third["ok"] and third["queued"] and not third.get("already"), third)
            self.assertEqual(comments(), ["/trunk merge --direct", "/trunk merge --direct"])

    def test_pr_sweep_gives_its_real_merge_check_calls_the_extended_memo_budget(self):
        """The sweep's merge-check reads (branch protection, compare) run as real gh processes under a 30 s memo, not
        the 8 s default of an ordinary merge check."""
        from board import pr_sweep
        (self.data / "settings.json").write_text(json.dumps({"review_gate": False}), encoding="utf-8")
        self.policy_path.write_text(json.dumps({"preset": "strict", "own_orgs": ["osnova-gmbh"], "repo_rules": [
            {"repo": "osnova-gmbh/board", "allow": ["admin-merge"], "note": "test rule", "added_by": "the user"}]}), encoding="utf-8")
        self.pr = {**self.pr, "isDraft": False, "autoMergeRequest": None, "reviewDecision": ""}
        self.publish_github_state()
        budgets = []
        real_run = subprocess.run

        def observing_run(command, *args, **kwargs):
            if (Path(command[0]).stem.lower() == "gh" and command[1] == "api"
                    and ("/compare/" in command[2] or "/branches/" in command[2])):
                budgets.append(kwargs.get("timeout"))
            return real_run(command, *args, **kwargs)

        sweep_pr = {"number": 12, "headRefOid": self.sha, "headRefName": "feat/mine", "baseRefName": "main"}
        with patch("subprocess.run", observing_run):
            pr_sweep.queue("osnova-gmbh/board", str(self.repo), sweep_pr, "")
        self.assertTrue(budgets, "the sweep never ran its merge-check reads through gh")
        self.assertGreater(budgets[0], 20.0)

    def test_landing_gate_accepts_a_pending_trunk_merge_queue_check_on_a_green_pr(self):
        info = {**self.pr, "mergeStateStatus": "BLOCKED", "statusCheckRollup": [
            {"name": "tests", "conclusion": "SUCCESS"}, {"name": "Trunk Merge Queue (main)", "status": "IN_PROGRESS"}]}
        self.pr = info
        self.publish_github_state()
        why, mode = self.cm.landing_gate("osnova-gmbh/board", 12, self.sha, str(self.repo), "main",
                                         [{"repo": "osnova-gmbh/board", "allow": ["admin-merge"]}], info, "trunk-direct", {})
        self.assertEqual((why, mode), ("", "trunk-direct"))
        # The same pull request with a failed check is refused, not queued.
        self.pr = {**info, "statusCheckRollup": [{"name": "tests", "conclusion": "FAILURE"},
                                                 {"name": "Trunk Merge Queue (main)", "status": "IN_PROGRESS"}]}
        self.publish_github_state()
        why, _mode = self.cm.landing_gate("osnova-gmbh/board", 12, self.sha, str(self.repo), "main",
                                          [{"repo": "osnova-gmbh/board", "allow": ["admin-merge"]}], self.pr, "trunk-direct", {})
        self.assertTrue(why)

    def test_request_reads_the_pull_request_once_and_pr_check_reuses_given_data(self):
        from board import policy
        with patch.dict(os.environ, BOARD_MERGE_QUEUE="trunk-direct"):
            res = self.request_merge()
        self.assertTrue(res["ok"] and res["queued"], res)
        views = [c for c in self.gh_calls() if isinstance(c, list) and c[:2] == ["pr", "view"]]
        # refusal() reads the pull request once (mergeable, mergeStateStatus) and hands it on, so landing does not read it
        # again for its check state; only the Trunk dedupe read (comments) is a second, different question.
        self.assertEqual(len([v for v in views if "isCrossRepository" in v[-1]]), 1, views)
        self.assertEqual([v for v in views if v[-1] == "statusCheckRollup,state,headRefOid,mergeStateStatus,mergeable,baseRefName"], [], views)
        before = len(self.gh_calls())
        state, base = policy.pr_check("12", "osnova-gmbh/board", str(self.repo), self.sha, pr_data=self.pr)
        self.assertEqual((state, base), ("green", "main"))
        self.assertEqual([c for c in self.gh_calls()[before:] if isinstance(c, list) and c[:2] == ["pr", "view"]], [])

    def persist_native_push_evidence(self, tid="T9", run="run1"):
        """Saved launch row + the same run's log of the real commands, as the board keeps them for a native cloud run."""
        import shlex
        import time
        started = time.time()
        launch = {"ev": "start", "thread": tid, "run": run, "repo": "osnova-gmbh/board", "cwd": str(self.repo),
                  "where": "cloud", "engine": "codex", "at": started - 60}
        ended = {"ev": "end", "run": run, "end": started + 60, "outcome": "answered"}
        (self.config.DATA / "usage.jsonl").write_text(json.dumps(launch) + "\n" + json.dumps(ended) + "\n", encoding="utf-8")
        # GitHub's own record of that push: the signed-in account updated the branch to the PR head during the run.
        pushed = datetime.datetime.fromtimestamp(started, datetime.UTC).isoformat()
        self.store.state["threads"][tid]["created"] = datetime.datetime.fromtimestamp(started - 3600, datetime.UTC).isoformat()
        self.pr.update(createdAt=pushed, author={"login": "test-user"}, commits=[{"oid": self.sha, "committedDate": pushed}])
        self.responses = [{"match": "repos/osnova-gmbh/board/activity -f ref=refs/heads/feat/mine ", "data": [
            {"activity_type": "push", "actor": {"login": "test-user"}, "ref": "refs/heads/feat/mine",
             "after": self.sha, "timestamp": pushed}]}]
        self.publish_github_state()
        events = []
        for n, args in enumerate((["switch", "-c", "feat/mine"], ["push", "-u", "origin", "feat/mine"])):
            command = shlex.join(["git", *self.config.GIT_SAFE, *args])
            events.append({"type": "item.started", "item": {"id": f"cmd{n}", "type": "command_execution",
                                                            "command": command, "cwd": str(self.repo)}})
            events.append({"type": "item.completed", "item": {"id": f"cmd{n}", "type": "command_execution", "command": command,
                                                              "cwd": str(self.repo), "exit_code": 0, "status": "completed",
                                                              "aggregated_output": ""}})
        self.config.LOGS.mkdir(parents=True, exist_ok=True)
        (self.config.LOGS / f"{tid}-{run}.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")

    def test_a_finished_native_cloud_turn_with_a_merge_request_merges_through_the_real_handler(self):
        """cloudobserve applies a finished Codex cloud turn's history; cloudmerge's real worker verifies the persisted
        native push evidence and merges the pinned head through the gh process, while an unrelated finished message
        that changed in memory stays isolated."""
        from board import cloudobserve, cloudturns
        self.persist_native_push_evidence()
        now_iso = self.store.now()
        other_msg = {"id": "m_other", "thread": "T_OTHER", "state": "answered", "answeredAt": now_iso, "answer": "Original answer"}
        # An existing summary keeps this merge test independent of installed summary engines.
        target_msg = {"id": "m_obs", "thread": "T9", "state": "stopped", "answeredAt": now_iso, "answer": self.store.CUT_OFF_ANSWER}
        target_msg["summary"] = "Completed cloud work"
        self.store.state["threads"]["T_OTHER"] = {"id": "T_OTHER", "run": "idle", "status": "need"}
        self.store.state["threads"]["T9"].update(engine="codex", cloudToolEvents=False, cloudSid="remote-session",
                                                 cloudProvider="codex", runId="r_obs", cutOff="m_obs", run="idle", status="need")
        self.store.state["messages"][:] = [other_msg, target_msg]
        self.store.flush()
        other_msg["answer"] = "Corrupted mutation"   # a non-isolated flush would raise FinishedMessageConflict
        guard = cloudturns.guard("T9")
        cloudturns.claim({"thread": "T9", "message": "m_obs", "run": "r_obs", "session": "s_obs", "request_guard": str(guard)})
        cloudturns.receipt(guard, watcher_pid=1073741831, turn="turn_1")
        final_answer = f"Done.\nMERGE REQUEST: osnova-gmbh/board#12 {self.sha}"
        history = {"session": "s_obs", "history": [{"turn": {"id": "turn_1", "status": "completed"}, "items": [{
            "turnId": "turn_1", "item": {"type": "agentMessage", "phase": "final_answer", "text": final_answer}}]}]}
        # The gh process logs its command before the worker saves the result. Keep
        # background saving enabled until the merge worker finishes using BOARD_DATA.
        before = set(threading.enumerate())
        with patch.object(self.store, "background", True):
            cloudobserve._apply_history("T9", cloudturns.request_info("T9"), cloudturns.get_guard("T9"), history)
            self.join_merge_workers(before)
        self.assertFalse(cloudturns.has_guard("T9"))
        outcomes = [m for m in self.store.state["messages"] if m["thread"] == "T9" and m["state"] == "queued"]
        self.assertEqual(len(outcomes), 1)
        self.assertIn(self.sha, outcomes[0]["text"])
        self.assertEqual(self.mutations, [["pr", "merge", "12", "-R", "osnova-gmbh/board", "--admin", "--merge",
                                          "--match-head-commit", self.sha]])
        persisted = self.store.load()
        self.assertTrue(any(m.get("thread") == "T9" and m.get("state") == "answered" and m.get("answer") == final_answer
                            for m in persisted["messages"]))
        self.assertEqual([m.get("answer") for m in persisted["messages"] if m.get("thread") == "T_OTHER"], ["Original answer"])

    def test_missing_native_push_binding_gives_actionable_fail_closed_remedy(self):
        self.store.state['threads']['T9'].update(engine='codex', cloudToolEvents=False, cloudSid='remote-session')
        # A real local push and its generic ownership record cannot substitute
        # for a matching saved native-cloud launch/command-completion binding.
        self.assertIn('feat/mine', self.own.of('T9'))
        result = self.request_merge()
        self.assertFalse(result['ok'])
        self.assertIn("not this thread's own", result['reason'])
        reason = self.cm.refusal('T9', 'osnova-gmbh/board', 12, self.sha)[0]
        for text in ('same thread', 'fresh feature branch', "user's choice", 'do not replay commands'):
            self.assertIn(text, reason)
        self.assertFalse(self.mutations)

    def test_conflicting_claim_takes_priority_over_missing_native_push_evidence(self):
        self.own.record("T7", "git switch -c feat/mine")
        self.own.record_pushed("T7", "git push origin feat/mine")
        records = [self.own._file(tid) for tid in ("T7", "T9")]
        before = [path.read_bytes() for path in records]
        for engine in ("codex", "antigravity"):
            with self.subTest(engine=engine):
                self.store.state["threads"]["T9"].update(engine=engine, cloudToolEvents=False)
                result = self.request_merge()
                self.assertFalse(result["ok"])
                self.assertIn("another thread already claims feat/mine", result["reason"])
                self.assertIn("fresh feature branch", result["reason"])
                self.assertNotIn("no matching saved", result["reason"])
                self.assertEqual([path.read_bytes() for path in records], before)
        self.assertFalse(self.mutations)

    def test_protected_and_shared_branches_refuse_even_with_persisted_claims(self):
        record = self.own._file('T9')
        for branch in ('main', 'master', 'staging', 'production', 'prod', 'release', 'release/1', 'release-1'):
            with self.subTest(branch=branch):
                if branch != 'main':
                    self.git(self.repo, 'branch', branch, self.sha)
                head = self.git(self.repo, 'rev-parse', branch)
                # Real adversarial/stale disk input: the authorization layer must
                # reject protected names even when a persisted claim lists them.
                record.write_text(json.dumps({'branches': [branch], 'pushed': [branch]}), encoding='utf-8')
                self.assertIn(branch, self.own.of('T9'))
                self.pr.update(headRefName=branch, headRefOid=head)
                result = self.request_merge(sha=head)
                self.assertFalse(result['ok'])
                self.assertIn("not this thread's own", result['reason'])
                if branch != 'main':
                    self.git(self.repo, 'branch', '-D', branch)
        self.git(self.repo, 'branch', 'shared/team', self.sha)
        self.git(self.repo, 'remote', 'set-url', 'origin', str(self.remote))
        self.git(self.repo, 'push', 'origin', 'shared/team')
        self.git(self.repo, 'remote', 'set-url', 'origin', 'https://github.com/osnova-gmbh/board.git')
        self.own.record('T7', 'git switch -c shared/team')
        self.own.record_pushed('T7', 'git push origin shared/team')
        self.assertEqual(self.git(self.remote, 'rev-parse', 'shared/team'), self.sha)
        record.write_text(json.dumps({'branches': ['feat/mine', 'shared/team'], 'pushed': ['feat/mine', 'shared/team']}), encoding='utf-8')
        self.assertIn('shared/team', self.own.of('T7'))
        self.assertIn('shared/team', self.own.of('T9'))
        self.pr.update(headRefName='shared/team', headRefOid=self.sha)
        result = self.request_merge()
        self.assertFalse(result['ok'])
        self.assertIn("not this thread's own", result['reason'])
        self.assertFalse(self.mutations)


class Parse(unittest.TestCase):
    def test_request_parser_deduplicates_and_rejects_embedded_or_short_heads(self):
        from board import cloudmerge
        sha = "abcdef01" * 5
        line = f"MERGE REQUEST: osnova-gmbh/board#12 {sha}"
        self.assertEqual(cloudmerge.parse(line.upper() + "\n" + line), [("OSNOVA-GMBH/BOARD", 12, sha),
                                                                      ("osnova-gmbh/board", 12, sha)])
        self.assertEqual(cloudmerge.parse(line + "\n" + line), [("osnova-gmbh/board", 12, sha)])
        self.assertEqual(cloudmerge.parse("I would end with " + line), [])
        self.assertEqual(cloudmerge.parse("MERGE REQUEST: osnova-gmbh/board#12 abcdef0"), [])

    def test_a_reply_flattened_onto_one_line_keeps_its_request(self):
        """The condensed cloud session log turns a reply's line breaks into spaces: the request then follows a
        sentence or a GOAL REACHED value on the same line. A mention inside a sentence or in backticks stays one."""
        from board import cloudmerge
        sha = "abcdef01" * 5
        req = f"MERGE REQUEST: osnova-gmbh/board#12 {sha}"
        want = [("osnova-gmbh/board", 12, sha)]
        for text in (f"- **Checks:** `lint` is green. {req} DONE: fixed LEFT: merging GOAL REACHED: no",
                     f"I didn't use `--no-verify`. {req}\nDONE: fixed",
                     f"NEEDS YOU: nothing GOAL REACHED: yes {req}",
                     f"GOAL REACHED: no {req}",
                     f"It only waits for the board (see #11). **{req}**",
                     f"Is it green? {req}"):
            self.assertEqual(cloudmerge.parse(text), want, text)
        for text in (f"Once approved it can be merged as `{req}` from the PC.",
                     f"Done. `{req}`",
                     f"Done. See `the line {req}",
                     f"I would end with {req}",
                     f"GOAL REACHED: not yet {req}"):
            self.assertEqual(cloudmerge.parse(text), [], text)


class Brief(unittest.TestCase):
    def test_the_push_rule_tells_every_pushing_thread_to_keep_attribution_out_of_public_repositories(self):
        from board import cloud
        for text in ("public repository", "Co-Authored-By:", "Claude-Session:", "generated-by footer", "pull request text"):
            self.assertIn(text, cloud.PUSH_RULE)

    def test_a_cloud_thread_hands_its_ci_wait_to_the_board_and_a_local_thread_still_waits_in_the_foreground(self):
        from board import prompts
        cloud_text = prompts.prompt_for("T5", {"engine": "claude", "cloud": True, "cwd": ""})
        self.assertIn("don't keep this cloud session open", cloud_text)
        self.assertIn("LEFT: waiting for the checks of <owner/repo>#<number> at <full head sha>", cloud_text)
        self.assertIn("CI watch", cloud_text)
        for t in ({"engine": "claude", "cwd": ""}, {"engine": "claude", "cloud": True, "kind": "review", "cwd": ""}):
            self.assertNotIn("CI wait (cloud)", prompts.prompt_for("T5", t))
        self.assertIn("gh run watch", prompts.rules())                 # on this PC the wait stays in the foreground
