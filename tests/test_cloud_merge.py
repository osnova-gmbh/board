"""Merge authorization with real Git, ownership, policy and persistence; only GitHub transport is doubled."""
import json
import os
import subprocess
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_real_http_lifecycle import BoardCase


class CloudMerge(BoardCase):
    def setUp(self):
        super().setUp()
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
                   "statusCheckRollup": [{"name": "tests", "conclusion": "SUCCESS"}], "mergeCommit": {"oid": self.sha}}
        self.protection = True
        self.default = "main"
        self.mutations = []
        self.remote_budgets = []
        self.remote_error = ""
        self.read_entered = self.read_release = None
        self.enterContext(patch.object(ghcalls, "RUNNER", self.github))
        self.enterContext(patch.object(cloudmerge, "RUN", self.github_mutation))
        self.store.flush()

    def git(self, cwd, *args):
        return subprocess.check_output(["git", *self.config.GIT_SAFE, "-c", "user.name=test",
            "-c", "user.email=test@example.invalid", "-C", str(cwd), *args], text=True, stderr=subprocess.DEVNULL).strip()

    def write_policy(self, *, admin):
        self.policy_path.write_text(json.dumps({"preset": "strict", "repo_rules": [
            {"repo": "osnova-gmbh/board", "allow": ["admin-merge"], "note": "test rule", "added_by": "the user"}
        ] if admin else []}), encoding="utf-8")

    def github(self, args, cwd, timeout):
        self.remote_budgets.append((args, timeout))
        # External GitHub response transport only. Production policy, Git discovery,
        # ownership, head/check evaluation and all persistence remain real.
        if self.read_entered and args[:2] == ["pr", "view"]:
            self.read_entered.set()
            if not self.read_release.wait(5):
                raise AssertionError("GitHub response was never released")
        if args[:2] == ["pr", "view"]:
            data = self.pr
        elif args[:2] == ["api", "user"]:
            data = {"login": "test-user"}
        elif args[:2] == ["api", "repos/osnova-gmbh/board"]:
            data = {"default_branch": self.default}
        elif args[:2] == ["api", "repos/osnova-gmbh/board/branches/main"]:
            data = {} if self.protection is None else {"protected": self.protection}
        elif args[0] == "api" and "/compare/" in args[1]:
            data = {"behind_by": int(self.git(self.repo, "rev-list", "--count", self.sha + "..main"))}
        elif args[0] == "api" and "/check-runs" in args[1]:
            data = {"check_runs": [{"name": "tests", "head_sha": self.base, "conclusion": "success"}]}
        else:
            raise AssertionError(f"unexpected remote GitHub request: {args}")
        return 0, json.dumps(data), ""

    def github_mutation(self, args, cwd):
        self.mutations.append(args)
        return (1, self.remote_error) if self.remote_error else (0, "merged")

    def request_merge(self, **kwargs):
        return self.cm.request(kwargs.get("tid", "T9"), kwargs.get("repo", "osnova-gmbh/board"), 12, kwargs.get("sha", self.sha))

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

    def test_request_passes_extended_budget_to_real_github_transport_boundary(self):
        self.assertTrue(self.request_merge()["ok"])
        budgets = [timeout for args, timeout in self.remote_budgets if args[:2] == ["pr", "view"]]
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
        self.cm._work("T9", reqs)
        self.cm._work("T9", reqs)
        messages = self.store.state["messages"]
        self.assertEqual(len(messages), 1)
        self.assertIn("Fix that", messages[0]["text"])
        self.pr["statusCheckRollup"][0]["conclusion"] = "SUCCESS"
        self.cm._work("T9", reqs)
        self.assertEqual(len(self.mutations), 1)
        self.assertIn("board merged", messages[-1]["text"])

    def test_actual_worker_enqueues_one_durable_outcome(self):
        msg = {"id": "finished", "thread": "T9", "state": "answered", "text": "work", "at": self.store.now(),
               "answer": f"DONE: work\nMERGE REQUEST: osnova-gmbh/board#12 {self.sha}"}
        self.store.state["messages"].append(msg)
        self.assertTrue(self.cm.handle("T9", msg))
        self.assertFalse(self.cm.handle("T9", msg))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            saved = self.store.load()
            outcomes = [m for m in saved["messages"] if m["id"] != "finished"]
            if outcomes:
                break
            time.sleep(0.02)
        else:
            self.fail("merge outcome was not durably enqueued")
        self.assertEqual(len(outcomes), 1)
        self.assertIn(self.sha, outcomes[0]["text"])
        self.assertIn("actions/runs?branch=main", outcomes[0]["text"])
        self.assertEqual(outcomes[0]["state"], "queued")
        self.assertEqual(len(self.mutations), 1)
        self.assertTrue(saved["messages"][0]["mergeAsked"])

    def test_blocked_remote_read_releases_store_lock_for_real_http(self):
        self.start_server()
        self.read_entered, self.read_release = threading.Event(), threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.request_merge)
            try:
                self.assertTrue(self.read_entered.wait(3))
                self.assertIn("T9", self.api("state")["threads"])
            finally:
                self.read_release.set()
            self.assertTrue(future.result(timeout=5)["ok"])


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
