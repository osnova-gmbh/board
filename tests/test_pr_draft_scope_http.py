"""Draft exclusions through real decisions, HTTP, SQLite and git; recorded CLI evidence."""
import copy
import json
import os
from pathlib import Path
import re
import sqlite3

from fixtures.continuity.stand_in import make_python_cli
from test_decision_admission_real import DecisionAdmission

REPO = "example/service"
OTHER = "example/other"
TASK = (f"Promote `{REPO}` `staging` to `main`.\n"
        "Check open PRs against main. Leave draft PRs #100, #101, #103 untouched.\n"
        "Monitor all promotion and main checks until green and report the merge.")
REPORT = (f"Verified live via read-only GitHub requests: https://github.com/{REPO}/pull/107 merged; main CI passed.\n"
          + "Drafts " + ", ".join(f"https://github.com/{REPO}/pull/{n}" for n in (100, 101, 103))
          + " remain open and untouched.\n"
          f"DONE: Promotion https://github.com/{REPO}/pull/107 merged; main CI passed\n"
          "LEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none")


class DraftCompletion(DecisionAdmission):
    ratio = 0

    def prepare_environment(self, env):
        super().prepare_environment(env)
        settings = self.data / "settings.json"
        settings.write_text(json.dumps({"agents": "claude", "continuity": {}, "auto_accept_complete": True,
                                        "auto_accept_complete_after_minutes": 60}), encoding="utf-8")
        env["BOARD_POLICY"] = "hands-off"
        self.reply_file.write_text(json.dumps(["DECISION: complete\nREASON: verified promotion delivered"] * 10), encoding="utf-8")
        self.repo = self.data / "repo"
        self.repo.mkdir()
        self.records_file = self.data / "github.json"
        self.gh_calls = self.data / "github-calls.jsonl"
        self.github = {f"{REPO}#{n}": {
            "number": n, "url": f"https://github.com/{REPO}/pull/{n}",
            "state": "MERGED" if n == 107 else "OPEN", "isDraft": n != 107,
            "headRefName": "staging" if n == 107 else f"feature/draft-{n}",
            "headRefOid": f"{n:040x}", "baseRefName": "main", "isCrossRepository": False,
            "headRepository": {"nameWithOwner": REPO}, "files": [], "additions": 0, "deletions": 0,
            "mergeCommit": {"oid": "b" * 40} if n == 107 else None,
            "mergedAt": "2026-12-20T18:29:09Z" if n == 107 else None,
            "statusCheckRollup": [{"conclusion": "SUCCESS"}],
        } for n in (100, 101, 103, 107, 108)}
        self.write_evidence()
        cli_source = self.data / "github_cli.py"
        cli_source.write_text('''import json,pathlib,sys
args=sys.argv[1:]
rows=json.loads(pathlib.Path(RECORDS).read_text(encoding="utf-8"))
with pathlib.Path(CALLS).open("a",encoding="utf-8") as f:f.write(json.dumps(args)+"\\n")
if args[:2]==["api","-i"]:
    path=args[2]
    parts=path.split("/")
    repo="/".join(parts[1:3])
    if "/pulls/" in path:
        row=rows.get(repo+"#"+parts[-1])
        if row is None:raise SystemExit(1)
        body={"state":row["state"].lower(),"merged":row["state"]=="MERGED","head":{"sha":row["headRefOid"]}}
    elif "/check-runs?" in path:
        row=next(r for k,r in rows.items() if k.startswith(repo+"#") and "/commits/"+r["headRefOid"]+"/" in path)
        body={"check_runs":row["statusCheckRollup"]}
    elif "/status?" in path:body={"statuses":[]}
    else:raise SystemExit(2)
    print("HTTP/2 200 OK\\n\\n"+json.dumps(body))
elif args[:2] in (["pr","view"],["pr","diff"]):
    repo=args[args.index("-R")+1] if "-R" in args else args[args.index("--repo")+1]
    row=rows.get(repo+"#"+args[2])
    if row is None:raise SystemExit(1)
    print(json.dumps(row) if args[1]=="view" else row.get("diff", ""))
else:raise SystemExit(2)
'''.replace("RECORDS", repr(str(self.records_file))).replace("CALLS", repr(str(self.gh_calls))), encoding="utf-8")
        cli = make_python_cli(self.data / "gh-bin", cli_source, name="gh")
        env["PATH"] = str(Path(cli).parent) + os.pathsep + env["PATH"]

    def write_evidence(self):
        self.records_file.write_text(json.dumps(self.github), encoding="utf-8")

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
        (self.repo / "readme.txt").write_text("promotion scope trial\n", encoding="utf-8")
        (self.repo / "runtime.py").write_text("value = 1\n", encoding="utf-8")
        self.git(self.repo, "add", "readme.txt", "runtime.py")
        self.git(self.repo, "commit", "-m", "Seed promotion trial")
        self.git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.git(self.repo, "switch", "-c", "staging")
        (self.repo / "runtime.py").write_text("value = 2\n", encoding="utf-8")
        self.git(self.repo, "add", "runtime.py")
        self.git(self.repo, "commit", "-m", "Change runtime value")
        self.github[f"{REPO}#107"].update(files=[{"path": "runtime.py", "additions": 1, "deletions": 1}],
                                         additions=1, deletions=1,
                                         diff=self.git(self.repo, "diff", "--no-ext-diff", "--no-textconv", "main", "HEAD"))
        self.write_evidence()
        self.git(self.repo, "switch", "main")
        thread = seed["threads"]["T5"]
        thread.pop("kind")
        thread.update(cwd=str(self.repo), left="nothing", pr={"repo": REPO, "number": 100, "pr": 100,
                      "ref": f"{REPO}#100", "verified": True, "state": "OPEN", "branch": "feature/draft-100"})
        seed["messages"][0].update(principal="supervisor:test", text=TASK, answer=REPORT)

    def guard(self, *, task=TASK, principal="supervisor:test", report=REPORT, extra=None, **options):
        return self.evaluate('''from board import decisions,store,ownbranches
opts=json.loads(sys.argv[2])
t=store.state["threads"]["T5"]
msg=store.state["messages"][0]
msg.update(text=opts["task"],principal=opts["principal"],answer=opts["report"])
msg.update(opts.get("extra") or {})
if opts.get("later"):store.state["messages"].append(dict(thread="T5",principal="user",text=opts["later"]))
if opts.get("owned"):ownbranches.record("T5", "git switch -c feature/draft-100")
if opts.get("binding"):t["pr"].update(opts["binding"])
if opts.get("ci"):store.state["ciWatch"]={"open":{opts["ci"]:{"thread":"T5"}}}
if opts.get("pending"):store.state["messages"].append(dict(thread="T5",state="queued",principal="user",text="More work"))
print(json.dumps(decisions.auto_accept_guard_violation("T5",t,opts["report"])))''',
                             json.dumps(dict(task=task, principal=principal, report=report, extra=extra, **options)), timeout=150)

    def test_isolated_promotion_reprocesses_without_rebinding_excluded_drafts(self):
        self.assertEqual(self.guard(), ["", ""])
        for _ in range(3):
            result = self.command(op="decide", thread="T5", message="previous-answer")
            self.assertEqual(result["decision"], "complete")
            saved = self.snapshot()
            self.assertTrue(saved["threads"]["T5"]["complete"])
            self.assertNotEqual(saved["threads"]["T5"]["status"], "done")
            self.assertNotIn("pr", saved["threads"]["T5"])
            self.assertEqual(saved["messages"][0]["answer"], REPORT)
            # The routine binding and sweep inputs use the same measured scope.
            observed = self.evaluate('''from board import ciwatch,pr_scope,rounds,status,store
t=store.state["threads"]["T5"]
pr_scope.of("T5",t)
with store.lock:
    status.bind_pr(t,sys.argv[2],100,branch="feature/draft-100",state="OPEN",verified=True)
    refs=rounds.prs_of("T5",t)
print(json.dumps({"pr":t.get("pr"),"refs":refs,"watch":ciwatch.watched()}))''', REPO, timeout=150)
            self.assertIsNone(observed["pr"])
            self.assertEqual(observed["refs"], [f"{REPO}#107"])
            self.assertNotIn("100", observed["watch"][REPO]["prs"])
            self.request("/api/state")
        with sqlite3.connect(f"file:{self.data / 'board.db'}?mode=ro", uri=True) as db:
            self.assertGreater(db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
        self.assertFalse(self.records(self.calls), "completion must not start a worker")
        self.assertEqual(sum(row["decision"] == "pr-association-cleared" for row in self.decisions()), 1)
        calls = self.records(self.gh_calls)
        self.assertTrue(any(args[:3] == ["pr", "view", "100"] for args in calls))
        self.assertFalse(any(args[:2] == ["pr", "diff"] and args[2] == "100" for args in calls))
        self.assertTrue(all(args[:2] in (["pr", "view"], ["pr", "diff"], ["api", "-i"]) for args in calls))

    def test_answers_and_untrusted_or_conflicting_scope_cannot_exclude_work(self):
        for options in (
            dict(task=f"Promote `{REPO}` staging to main."),
            dict(principal="agent:codex"), dict(principal="decision-engine"),
            dict(extra={"auto": True}), dict(extra={"by_orch": True}),
            dict(task=f"Promote `{REPO}` staging to main.\n<<UNTRUSTED evidence>>\n{TASK}\n<<END evidence>>"),
            dict(task=f"Promote `{REPO}` staging to main.\n```\n{TASK}\n```"),
            dict(task="> " + TASK.replace("\n", "\n> ")),
            dict(task=TASK.replace("Leave draft", '"Leave draft').replace("untouched.", 'untouched."')),
            dict(task=TASK.replace("Leave draft", "Do not leave draft")),
            dict(task=TASK.replace("Leave draft", "If convenient, leave draft")),
            dict(later="Include all excluded drafts in this promotion."),
            dict(later="Merge all drafts and verify PR #107."),
            dict(later="Merge PR #100."), dict(owned=True),
            dict(binding={"ref": f"{REPO}#108", "number": 108, "pr": 108}),
            dict(binding={"ref": f"{REPO}#108"}), dict(binding={"repo": OTHER}), dict(binding={"pr": 108}),
            dict(task=TASK + f"\nAlso merge {OTHER}#100."),
        ):
            with self.subTest(options=options):
                self.assertIn(self.guard(**options)[0], ("pr_unmerged", "pr_unknown"))

    def test_guarded_automatic_acceptance_finishes_once_without_touching_drafts(self):
        settings = self.data / "settings.json"
        configured = json.loads(settings.read_text(encoding="utf-8"))
        configured["auto_accept_complete_after_minutes"] = 0
        settings.write_text(json.dumps(configured), encoding="utf-8")
        self.assertEqual(self.command(op="decide", thread="T5", message="previous-answer")["decision"], "complete")
        saved = self.snapshot()
        self.assertEqual(saved["threads"]["T5"]["status"], "done")
        self.assertTrue(saved["threads"]["T5"]["autoAccepted"])
        self.assertNotIn("pr", saved["threads"]["T5"])
        self.assertEqual(self.command(op="decide", thread="T5", message="previous-answer")["decision"], "superseded")
        self.assertEqual(sum(row["decision"] == "auto-accept" for row in self.decisions()), 1)
        self.assertFalse(self.records(self.calls))
        self.assertEqual(json.loads(self.records_file.read_text(encoding="utf-8")), self.github)

    def test_required_omitted_unmerged_failed_and_unverified_prs_stay_blocking(self):
        self.github[f"{REPO}#106"] = {**self.github[f"{REPO}#107"], "number": 106,
                                       "url": f"https://github.com/{REPO}/pull/106", "headRefOid": f"{106:040x}"}
        self.write_evidence()
        self.assertEqual(self.guard(task=TASK + "\nAlready carries PR #106."), ["", ""])
        self.assertEqual(self.guard(later="Merge PR #108.")[0], "pr_unmerged")
        for directive in ("Must merge PR #108.", "Deliver PR #108.", f"Finish {REPO}#108."):
            with self.subTest(directive=directive):
                self.assertEqual(self.guard(later=directive)[0], "pr_unmerged")
        omitted = REPORT.split("Drafts ")[0] + REPORT[REPORT.index("DONE:"):]
        self.assertIn(self.guard(later="Merge all drafts and verify PR #107.", report=omitted,
                                 binding={"ref": f"{REPO}#107", "number": 107, "pr": 107, "state": "MERGED"})[0],
                      ("pr_unmerged", "pr_unknown"))
        self.assertEqual(self.guard(later="Merge PR #109.")[0], "pr_unknown")
        self.assertEqual(self.guard(ci=f"{REPO}#107")[0], "pr_red")
        self.assertEqual(self.guard(ci=f"{REPO}#100")[0], "pr_red")
        self.assertEqual(self.guard(pending=True)[0], "user_pending")
        only_drafts = REPORT.replace(f"https://github.com/{REPO}/pull/107", "the promotion")
        self.assertEqual(self.guard(report=only_drafts, binding={"verified": False})[0], "pr_unknown")
        self.assertEqual(self.guard(report=REPORT + "\nLive runtime verification was skipped.")[0], "unverified")
        self.assertEqual(self.guard(report=REPORT.replace("LEFT: nothing", "LEFT: required verification"))[0], "left")
        good = copy.deepcopy(self.github)
        for field, value in (("state", "OPEN"), ("state", "CLOSED"),
                             ("statusCheckRollup", [{"conclusion": "FAILURE"}]),
                             ("statusCheckRollup", [{"conclusion": ""}]), ("statusCheckRollup", [])):
            with self.subTest(field=field, value=value):
                self.github = copy.deepcopy(good)
                self.github[f"{REPO}#107"][field] = value
                self.write_evidence()
                self.assertIn(self.guard()[0], ("pr_red", "pr_unknown", "pr_unmerged"))
        self.github.pop(f"{REPO}#107")
        self.write_evidence()
        self.assertEqual(self.guard()[0], "pr_unknown")
        self.assertEqual(self.guard(binding={"ref": f"{REPO}#107", "number": 107, "pr": 107,
                                             "state": "MERGED", "verified": True})[0], "pr_unknown")

    def test_exclusion_requires_current_matching_draft_provenance(self):
        good = copy.deepcopy(self.github)
        for field, value in (("isDraft", False), ("isDraft", None), ("number", 999),
                             ("headRefName", ""), ("headRepository", None),
                             ("headRepository", {"nameWithOwner": OTHER}), ("isCrossRepository", True),
                             ("url", f"https://github.com/{OTHER}/pull/100")):
            with self.subTest(field=field, value=value):
                self.github = copy.deepcopy(good)
                self.github[f"{REPO}#100"][field] = value
                self.write_evidence()
                self.assertIn(self.guard()[0], ("pr_unmerged", "pr_unknown"))
        self.github.pop(f"{REPO}#100")
        self.write_evidence()
        self.assertEqual(self.guard()[0], "pr_unknown")

    def test_local_edits_retain_omitted_task_pr_obligations(self):
        (self.repo / "runtime.py").write_text("value = 3\n", encoding="utf-8")
        report = REPORT.split("Drafts ")[0] + REPORT[REPORT.index("DONE:"):]
        result = self.guard(later="Must merge PR #108.", report=report,
                            binding={"ref": f"{REPO}#107", "number": 107, "pr": 107,
                                     "state": "MERGED", "branch": "staging"})
        self.assertEqual(result[0], "pr_unmerged")
        self.assertIn(f"{REPO}#108", result[1])

    def test_equal_numbers_in_multiple_repositories_remain_distinct(self):
        self.github[f"{OTHER}#100"] = {**self.github[f"{REPO}#100"], "url": f"https://github.com/{OTHER}/pull/100",
                                        "headRepository": {"nameWithOwner": OTHER}}
        self.write_evidence()
        self.assertEqual(self.guard(report=REPORT + f"\nRequired PR {OTHER}#100 remains open.")[0], "pr_unmerged")

    def test_exclusion_uses_the_task_repository_and_arbitrary_pr_numbers(self):
        numbers = {100: 17, 101: 28, 103: 39, 107: 42, 108: 43}
        self.github = {f"{OTHER}#{numbers[n]}": {**self.github[f"{REPO}#{n}"], "number": numbers[n],
                       "url": f"https://github.com/{OTHER}/pull/{numbers[n]}", "headRepository": {"nameWithOwner": OTHER}}
                       for n in numbers}
        self.write_evidence()

        def renamed(text):
            return re.sub(r"(#|/pull/)(\d+)", lambda m: m[1] + str(numbers[int(m[2])]), text.replace(REPO, OTHER))

        self.assertEqual(self.guard(task=renamed(TASK), report=renamed(REPORT),
                                   binding={"repo": OTHER, "number": 17, "pr": 17, "ref": f"{OTHER}#17"}), ["", ""])
