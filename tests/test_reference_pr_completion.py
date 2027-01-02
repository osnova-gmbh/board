"""Real completion decisions with disposable git, HTTP, SQLite and a PR protocol fixture.

No completion, measurement, storage or HTTP function is replaced. The executable
fixture supplies deterministic external PR responses, including an owned red PR.
"""
import importlib
import json
import os
import stat
import subprocess
import sys

from test_brakes_behavior import StateCase


REPO = "osnova-gmbh/example"
OTHER = "osnova-gmbh/another"
TASK = f"Read-only prep: check {REPO}#17 and draft #18 status. Return a pin report. Do not edit code or merge PRs."
CLOSING = "\nDONE: status report delivered\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
ANSWER = (f"`gh pr view 17 -R {REPO}` -> head abcdef1234.\n"
          f"Finding: PR {REPO}#17 is open; checks are red.\n"
          f"Finding: PR {REPO}#18 is draft and unmerged.\n"
          "Tests, server and browser are not applicable to this read-only report." + CLOSING)
LIVE = "Executed real HTTP and SQLite verification: 8 passed, exit 0."

PR_PROTOCOL = r'''
import json, os, re, sys
args = sys.argv[1:]
data = json.load(open(os.environ["PR_FIXTURES"], encoding="utf-8"))
with open(os.environ["PR_CALLS"], "a", encoding="utf-8") as out:
    out.write(json.dumps(args) + "\n")
if args[:2] == ["api", "rate_limit"]:
    print(json.dumps({"resources": {}})); sys.exit(0)
if args[:1] == ["api"]:
    path = args[2]
    match = re.fullmatch(r"repos/([^/]+/[^/]+)/pulls/(\d+)", path)
    if match:
        item = data.get(match[1] + "#" + match[2])
        value = {"state": "closed" if item["state"] != "OPEN" else "open",
                 "merged": item["state"] == "MERGED", "head": {"sha": item["headRefOid"]}} if item else None
    else:
        match = re.fullmatch(r"repos/([^/]+/[^/]+)/commits/([a-f0-9]+)/(check-runs|status)\?per_page=100", path)
        item = next((p for key, p in data.items() if match and key.startswith(match[1]+"#") and p["headRefOid"] == match[2]), None)
        value = ({"check_runs": item["statusCheckRollup"]} if match[3] == "check-runs" else {"statuses": []}) if item else None
    if value is not None:
        print("HTTP/2.0 200 OK\n\n" + json.dumps(value)); sys.exit(0)
elif args[:1] == ["pr"]:
    repo = args[args.index("-R") + 1] if "-R" in args else os.environ["PR_DEFAULT_REPO"]
    item = data.get(repo + "#" + args[2])
    if item:
        print(json.dumps(item) if args[1] == "view" else "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -0,0 +1 @@\n+x = 1")
        sys.exit(0)
sys.stderr.write("PR evidence unavailable\n")
sys.exit(1)
'''


class ReferencePrCompletion(StateCase):
    def setUp(self):
        super().setUp()
        self.gate = importlib.import_module("board.plugins.core.orchestration.reviewgate")
        self.ghcalls = importlib.import_module("board.ghcalls")
        self.db = importlib.import_module("board.db")
        self.status = importlib.import_module("board.status")
        self.own = importlib.import_module("board.ownbranches")
        self.repo = self.data / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("remote", "add", "origin", f"https://github.com/{REPO}.git")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-qm", "base")
        self.git("switch", "-qc", "report")
        self.fixtures = {f"{REPO}#17": self.pr(REPO, 17), f"{REPO}#18": self.pr(REPO, 18)}
        self.fixture_path, self.calls = self.data / "prs.json", self.data / "calls.jsonl"
        self.save_fixtures()
        bin_dir = self.data / "bin"
        bin_dir.mkdir()
        script = bin_dir / "pr_protocol.py"
        script.write_text(PR_PROTOCOL, encoding="utf-8")
        if os.name == "nt":
            (bin_dir / "gh.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        else:
            command = bin_dir / "gh"
            command.write_text(f"#!{sys.executable}\n{PR_PROTOCOL}", encoding="utf-8")
            command.chmod(command.stat().st_mode | stat.S_IXUSR)
        old_env = {key: os.environ.get(key) for key in ("PATH", "PR_FIXTURES", "PR_CALLS", "PR_DEFAULT_REPO")}
        def restore():
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            self.ghcalls.reset()
        self.addCleanup(restore)
        os.environ.update(PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                          PR_FIXTURES=str(self.fixture_path), PR_CALLS=str(self.calls), PR_DEFAULT_REPO=REPO)
        self.start_server()

    def git(self, *args):
        return subprocess.check_output(["git", *self.config.GIT_SAFE, *args], cwd=self.repo, text=True, stderr=subprocess.DEVNULL).strip()

    def pr(self, repo, number, *, branch="other-work", state="OPEN", green=False):
        return dict(number=number, url=f"https://github.com/{repo}/pull/{number}", headRefName=branch,
                    headRepository={"nameWithOwner": repo}, isCrossRepository=False, state=state,
                    headRefOid=f"{number:040x}", files=[dict(path="app.py", additions=1, deletions=0)],
                    additions=1, deletions=0,
                    statusCheckRollup=[dict(name="tests", status="COMPLETED", conclusion="SUCCESS" if green else "FAILURE")])

    def save_fixtures(self):
        self.fixture_path.write_text(json.dumps(self.fixtures), encoding="utf-8")
        self.ghcalls.reset()

    def report(self, answer=ANSWER, task=TASK, **fields):
        t = self.store.state["threads"]["T1"]
        t.update(cwd=str(self.repo), branch="report", complete=True, completedAt=self.store.now(),
                 updated=self.store.now(), waitingWinVerify="isolated-helper", **fields)
        msg = self.answered(answer=answer, text=task, principal="user")
        return t, msg

    def guard(self, t, answer=ANSWER):
        return self.engine_decisions.auto_accept_guard_violation("T1", t, answer)

    def test_reference_status_does_not_become_measured_work_or_a_delivery_blocker(self):
        t, msg = self.report()
        self.status.bind_pr(t, REPO, 18, verified=False)
        self.assertFalse(self.gate.work_of("T1", t).get("files"))
        self.assertEqual(self.guard(t), ("", ""))
        self.assertEqual(set(self.gate.gate("T1", t)), {"assessment"})
        self.assertEqual(msg["answer"], ANSWER)

    def test_live_completion_persists_report_without_closing_red_owner(self):
        t, msg = self.report()
        owner = self.store.state["threads"]["T2"]
        self.status.bind_pr(owner, REPO, 17, branch="other-work", verified=True)
        self.config.SETTINGS_FILE.write_text(json.dumps({"auto_accept_complete": True}))
        result = self.engine_decisions.apply_decision("T1", t, msg, self.textrules.parse_summary(ANSWER),
            self.textrules.parse_decision("DECISION: complete\nREASON: requested status report delivered"), self.store.now())
        self.assertEqual(result, "complete", t.get("lastDecision"))
        self.assertEqual(t["status"], "done")
        self.assertTrue(t["autoAccepted"])
        self.store.flush()
        self.assertEqual(self.api("state")["threads"]["T1"]["status"], "done")
        saved = self.db.SqliteBoardStore(self.data / "board.db").read_state()
        self.assertEqual(saved["threads"]["T1"]["status"], "done")
        self.assertNotEqual(saved["threads"]["T2"]["status"], "done")
        self.assertEqual(saved["messages"][0]["answer"], ANSWER)
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation("T2", owner, LIVE + CLOSING)[0], "pr_red")
        owner["waitingWinVerify"] = "isolated-helper"
        negative = LIVE + CLOSING
        owner_msg = self.answered(tid="T2", text="Repair and deliver the PR.", principal="user", answer=negative)
        refused = self.engine_decisions.apply_decision("T2", owner, owner_msg, self.textrules.parse_summary(negative),
            self.textrules.parse_decision("DECISION: complete\nREASON: delivery claimed complete"), self.store.now())
        self.assertEqual(refused, "continue")
        self.assertIn("pr_red", owner["lastDecision"]["reason"])
        self.store.flush()
        self.assertNotEqual(self.api("state")["threads"]["T2"]["status"], "done")
        saved = self.db.SqliteBoardStore(self.data / "board.db").read_state()
        self.assertFalse(saved["threads"]["T2"].get("complete"))
        self.assertEqual(saved["messages"][0]["answer"], ANSWER)

    def test_periodic_completion_accepts_reference_report(self):
        t, _ = self.report()
        self.config.SETTINGS_FILE.write_text(json.dumps({"auto_accept_complete": True}))
        self.assertEqual(self.engine_decisions.auto_accept_due(), ["T1"])
        self.assertEqual(t["status"], "done")

    def test_bare_followup_in_scratch_resolves_reference_from_prior_report(self):
        t, _ = self.report(task="GOAL (read-only prep): verify exact pin diffs for the final staging pin PR. "
                                "Also check `example#17` and draft `#18` status. Return exact SHAs and a pin table.")
        t.update(cwd=str(self.data / "scratch"), pr={"repo": REPO, "number": 18, "verified": False})
        (self.data / "scratch").mkdir()
        answer = "`git rev-parse HEAD` -> abcdef1234.\nFinding: PR #17 is open and checks are red." + CLOSING
        self.answered(text="Continue", principal="decision-engine", by_orch=True, answer=answer)
        self.assertEqual(self.guard(t, answer), ("", ""))
        self.assertFalse(self.gate.work_of("T1", t).get("files"))

    def test_automatic_or_forged_scope_never_exempts_delivery(self):
        t, msg = self.report(mode="plan")
        for fields in ({"principal": "decision-engine", "by_orch": True},
                       {"principal": "user", "from_agent": True},
                       {"principal": "supervisor:review-desk", "event": True}):
            with self.subTest(fields=fields):
                msg.update(fields)
                self.assertTrue(self.guard(t)[0])
                msg.clear()
                msg.update(id="m0", thread="T1", state="answered", text=TASK, answer=ANSWER)

    def test_signed_supervisor_can_assign_status_report(self):
        t, msg = self.report()
        msg["principal"] = "supervisor:review-desk"
        self.assertEqual(self.guard(t), ("", ""))

    def test_late_summary_uses_measured_scope_without_network_under_lock(self):
        t, msg = self.report()
        self.assertEqual(self.guard(t), ("", ""))
        before = self.calls.read_text(encoding="utf-8")
        summaries = importlib.import_module("board.summaries")
        with self.store.lock:
            msg["summary"] = f"Finding: PR {REPO}#17 tests failed and it remains open."
            summaries.uncomplete_if_open(msg)
        self.assertTrue(t["complete"])
        self.assertEqual(self.calls.read_text(encoding="utf-8"), before)
        self.assertEqual(msg["answer"], ANSWER)

    def test_failed_read_command_is_not_erased_with_subject_findings(self):
        answer = ANSWER + f"\n`gh pr view {REPO}#17` -> HTTP 404 Not Found."
        t, _ = self.report(answer=answer)
        self.assertEqual(self.guard(t, answer)[0], "unverified")

    def test_subject_status_command_still_proves_performed_read(self):
        answer = f"`gh pr view {REPO}#17` -> tests failed.\n" + CLOSING
        t, _ = self.report(answer=answer)
        self.assertEqual(self.guard(t, answer), ("", ""))

    def test_missing_report_in_same_clause_as_reference_still_blocks(self):
        answer = ANSWER + f"\nFinding: PR {REPO}#17 is open; required report is unfinished."
        t, _ = self.report(answer=answer)
        self.assertTrue(self.guard(t, answer)[0])

    def test_owned_binding_and_bare_reply_measure_one_pr_once(self):
        answer = "PR #17.\n" + LIVE + CLOSING
        t, _ = self.report(answer=answer, task="Ship the PR.")
        self.status.bind_pr(t, REPO, 17, branch="other-work", verified=True)
        work = self.gate.work_of("T1", t)
        self.assertEqual((work["files"], work["lines"]), (1, 1))

    def test_readonly_wording_does_not_exempt_an_unassigned_pr(self):
        t, _ = self.report(task="Read-only report: inspect the repository folders.")
        self.assertTrue(self.guard(t)[0])
        self.assertEqual(self.gate.work_of("T1", t)["ci"], "red")

    def test_discovered_reference_requires_verified_foreign_binding(self):
        t, _ = self.report(task="Read-only report: inspect the repository folders.")
        for num in (17, 18):
            other = self.store.state["threads"].setdefault(f"P{num}", {"id": f"P{num}"})
            self.status.bind_pr(other, REPO, num, branch="other-work", verified=True)
        self.assertEqual(self.guard(t), ("", ""))
        self.assertFalse(self.gate.work_of("T1", t).get("files"))

    def test_ambiguous_bare_pr_in_scratch_never_selects_one_repository(self):
        self.fixtures[f"{OTHER}#17"] = self.pr(OTHER, 17)
        self.save_fixtures()
        answer = ANSWER + f"\nFinding: PR {OTHER}#17 is red."
        t, _ = self.report(task="Read-only report: check PR #17 status.", answer=answer)
        t["cwd"] = str(self.data)
        self.assertTrue(self.guard(t, answer)[0])

    def test_verified_owned_pr_is_checked_even_when_omitted_or_called_reference(self):
        t, _ = self.report(answer=LIVE + CLOSING, mode="plan", title="Read-only report")
        self.status.bind_pr(t, REPO, 17, branch="other-work", verified=True)
        self.assertEqual(self.guard(t, LIVE + CLOSING)[0], "pr_red")
        self.assertEqual(self.gate.work_of("T1", t)["ci"], "red")

    def test_owned_branch_cannot_be_relabelled_a_reference(self):
        t, _ = self.report()
        self.own.record("T1", "git switch -c other-work")
        self.assertEqual(self.guard(t)[0], "pr_red")
        self.assertEqual(self.gate.work_of("T1", t)["ci"], "red")

    def test_mode_title_and_reply_do_not_grant_readonly_task_scope(self):
        t, _ = self.report(task="Fix and ship both pull requests.", mode="plan", title="Read-only report")
        self.assertTrue(self.guard(t)[0])
        self.assertEqual(self.gate.work_of("T1", t)["ci"], "red")

    def test_inline_quoted_operational_instruction_still_vetoes_scope(self):
        t, _ = self.report(task=TASK + " Then `merge PR #17`.")
        self.assertTrue(self.guard(t)[0])
        self.assertEqual(self.gate.work_of("T1", t)["ci"], "red")

    def test_mixed_and_later_operational_instructions_preserve_delivery_checks(self):
        for task in (TASK + " Then fix the PR.", TASK + " Run live integration verification before completion."):
            with self.subTest(task=task):
                self.store.state["messages"].clear()
                t, _ = self.report(task=task)
                self.assertTrue(self.guard(t)[0])
                self.assertEqual(self.gate.work_of("T1", t)["ci"], "red")
        self.store.state["messages"].clear()
        t, _ = self.report()
        self.answered(text="Now merge the PR.", principal="user", answer="")
        self.assertTrue(self.guard(t)[0])

    def test_cross_repo_equal_numbers_and_multiple_prs_stay_distinct(self):
        self.fixtures[f"{OTHER}#17"] = self.pr(OTHER, 17, branch="delivery")
        self.save_fixtures()
        answer = ANSWER + f"\nReference: {OTHER}#17.\n" + LIVE
        t, _ = self.report(answer=answer)
        self.status.bind_pr(t, OTHER, 17, branch="delivery", verified=True)
        self.assertEqual(self.guard(t, answer), ("pr_red", f"PR {OTHER}#17 has failing/red checks"))
        self.assertEqual(self.gate.work_of("T1", t)["repo"], OTHER)

    def test_explicit_delivery_repo_overrides_checkout_for_bare_pr_in_same_answer(self):
        self.fixtures[f"{OTHER}#17"] = self.pr(OTHER, 17, branch="delivery", state="MERGED", green=True)
        self.save_fixtures()
        answer = f"Delivered {OTHER}#17. PR #17 merged; checks passed.\n" + LIVE + CLOSING
        t, msg = self.report(task=f"Deliver {OTHER}#17.", answer=answer)
        self.status.bind_pr(t, OTHER, 17, branch="delivery", state="MERGED", verified=True)
        self.assertEqual(self.gate.work_of("T1", t)["repo"], OTHER)
        self.assertEqual(self.guard(t, answer), ("", ""))
        self.config.SETTINGS_FILE.write_text(json.dumps({"auto_accept_complete": True}))
        result = self.engine_decisions.apply_decision("T1", t, msg, self.textrules.parse_summary(answer),
            self.textrules.parse_decision("DECISION: complete\nREASON: verified delivery merged"), self.store.now())
        self.assertEqual(result, "complete", t.get("lastDecision"))
        self.store.flush()
        self.assertEqual(self.api("state")["threads"]["T1"]["status"], "done")
        saved = self.db.SqliteBoardStore(self.data / "board.db").read_state()
        self.assertEqual(saved["threads"]["T1"]["pr"]["ref"], f"{OTHER}#17")
        calls = [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(f"repos/{OTHER}/pulls/17" in call for call in calls))
        self.assertFalse(any(f"repos/{REPO}/pulls/17" in call for call in calls), calls)

    def test_delivery_bare_followup_uses_prior_explicit_repo(self):
        self.fixtures[f"{OTHER}#17"] = self.pr(OTHER, 17, state="MERGED", green=True)
        self.save_fixtures()
        t, _ = self.report(task="Deliver the change.", answer=f"Delivered {OTHER}#17.\n" + LIVE + CLOSING)
        answer = "PR #17 merged; checks passed.\n" + LIVE + CLOSING
        self.answered(text="Continue", principal="decision-engine", by_orch=True, answer=answer)
        self.assertEqual(self.gate.work_of("T1", t)["repo"], OTHER)
        self.assertEqual(self.guard(t, answer), ("", ""))

    def test_delivery_bare_reply_uses_verified_repo_binding(self):
        self.fixtures[f"{OTHER}#17"] = self.pr(OTHER, 17, state="MERGED", green=True)
        self.save_fixtures()
        answer = "PR #17 merged; checks passed.\n" + LIVE + CLOSING
        t, _ = self.report(task="Deliver the change.", answer=f"Historical reference: {REPO}#17.\n" + LIVE + CLOSING)
        self.answered(text="Continue", principal="decision-engine", by_orch=True, answer=answer)
        self.status.bind_pr(t, OTHER, 17, state="MERGED", verified=True)
        work = self.gate.work_of("T1", t)
        self.assertEqual((work["repo"], work["files"], work["ci"]), (OTHER, 1, "green"))
        self.assertEqual(self.guard(t, answer), ("", ""))

    def test_failed_or_unmerged_explicit_delivery_stays_blocked_despite_green_checkout(self):
        self.fixtures[f"{REPO}#17"] = self.pr(REPO, 17, state="MERGED", green=True)
        answer = f"Reference: {OTHER}#17. PR #17 delivered.\n" + LIVE + CLOSING
        t, _ = self.report(task=f"Deliver {OTHER}#17.", answer=answer)
        for state, green, expected in (("MERGED", False, "pr_red"), ("OPEN", True, "pr_unmerged"),
                                       ("CLOSED", True, "pr_unmerged")):
            with self.subTest(state=state, green=green):
                self.fixtures[f"{OTHER}#17"] = self.pr(OTHER, 17, state=state, green=green)
                self.save_fixtures()
                code, why = self.guard(t, answer)
                self.assertEqual(code, expected)
                self.assertIn(f"{OTHER}#17", why)

    def test_equal_qualified_numbers_keep_both_delivery_checks_and_ambiguous_bare_ref(self):
        answer = f"Delivered {REPO}#17 and {OTHER}#17. PR #17 delivered.\n" + LIVE + CLOSING
        t, _ = self.report(task="Deliver both changes.", answer=answer)
        for failed_repo in (REPO, OTHER, ""):
            with self.subTest(failed_repo=failed_repo):
                for repo in (REPO, OTHER):
                    self.fixtures[f"{repo}#17"] = self.pr(repo, 17, state="MERGED", green=repo != failed_repo)
                self.save_fixtures()
                code, why = self.guard(t, answer)
                self.assertEqual(code, "pr_red" if failed_repo else "pr_unknown")
                if failed_repo:
                    self.assertIn(f"{failed_repo}#17", why)
                else:
                    self.assertIn("repository could not be resolved", why)

    def test_cross_repo_readonly_subject_and_bare_alias_do_not_inherit_checkout_pr(self):
        self.fixtures[f"{OTHER}#17"] = self.pr(OTHER, 17)
        self.save_fixtures()
        answer = (f"`gh pr view 17 -R {OTHER}` -> head abcdef1234.\n"
                  f"Finding: {OTHER}#17 is open and checks are red.\n"
                  "Finding: PR #17 is open and checks are red.\n" + CLOSING)
        t, _ = self.report(task=f"Read-only report: check {OTHER}#17 status.", answer=answer)
        self.status.bind_pr(t, REPO, 17, verified=False)
        self.assertFalse(self.gate.work_of("T1", t).get("files"))
        self.assertEqual(self.guard(t, answer), ("", ""))
        self.status.bind_pr(t, REPO, 17, verified=True)
        code, why = self.guard(t, answer)
        self.assertEqual(code, "pr_red")
        self.assertIn(f"{REPO}#17", why)

    def test_unknown_subject_identity_fails_closed(self):
        self.fixtures[f"{REPO}#17"]["url"] = f"https://github.com/{OTHER}/pull/17"
        self.save_fixtures()
        t, _ = self.report()
        self.assertTrue(self.guard(t)[0])

    def test_local_code_and_skipped_trial_remain_blockers(self):
        answer = ANSWER + "\nLive integration trial was not run."
        t, _ = self.report(answer=answer)
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        self.assertEqual(self.guard(t, answer)[0], "unverified")
        self.assertIn("app.py", self.gate.work_of("T1", t)["paths"])

    def test_local_code_with_live_proof_still_checks_red_pr(self):
        answer = LIVE + "\n" + ANSWER
        t, _ = self.report(answer=answer)
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        self.assertEqual(self.guard(t, answer)[0], "pr_red")

    def test_ci_watch_ownership_and_nonempty_left_remain_blockers(self):
        t, _ = self.report()
        self.store.state["ciWatch"] = {"open": {f"{REPO}#17": {"thread": "T1"}}}
        self.assertEqual(self.guard(t)[0], "pr_red")
        self.store.state.pop("ciWatch")
        self.assertEqual(self.guard(t, ANSWER.replace("LEFT: nothing", "LEFT: pin table is unwritten"))[0], "left")
