"""Real Board HTTP/SQLite/Git with a recorded GitHub CLI boundary, no function doubles."""
import copy
import json
import os
from pathlib import Path
import sqlite3

from fixtures.continuity.stand_in import make_python_cli
from http_board import HTTPBoard, ROOT

REPLAY = json.loads((ROOT / "tests/fixtures/pr_replacement/assignment.json").read_text(encoding="utf-8"))


class ReplacementCompletion(HTTPBoard):
    def prepare_environment(self, env):
        self.repo = self.data / "repo"
        self.repo.mkdir()
        self.records = self.data / "github.json"
        self.calls = self.data / "github-calls.jsonl"
        self.github = {str(n): {
            "number": n, "url": f"https://github.com/{REPLAY['repo']}/pull/{n}",
            "state": "CLOSED" if n == 442 else "MERGED", "baseRefName": "main",
            "headRefName": "release/gemini-4-20261218" if n == 442 else "staging",
            "headRefOid": REPLAY["head"], "headRepository": {"nameWithOwner": REPLAY["repo"]},
            "isCrossRepository": False, "mergedAt": None if n == 442 else "2026-12-20T18:29:09Z",
            "mergeCommit": None if n == 442 else {"oid": REPLAY["merge"]},
            "statusCheckRollup": [{"conclusion": "SUCCESS"}, {"conclusion": "SKIPPED"}],
            "comments": [{"body": REPLAY["comment"]}] if n == 442 else [], "body": REPLAY["body"] if n == 443 else ""
        } for n in (442, 443)}
        self.records.write_text(json.dumps(self.github), encoding="utf-8")
        script = self.data / "github_cli.py"
        script.write_text('''import json,pathlib,sys
args=sys.argv[1:]
with pathlib.Path(RECORDS).open(encoding="utf-8") as f: rows=json.load(f)
with pathlib.Path(CALLS).open("a",encoding="utf-8") as f: f.write(json.dumps(args)+"\\n")
if args[:2]==["api","-i"]:
    path=args[2]
    print("HTTP/2 200 OK")
    print()
    if "/pulls/" in path:
        row=rows[path.split("/")[-1]]
        print(json.dumps({"state":row["state"].lower(),"merged":row["state"]=="MERGED","head":{"sha":row["headRefOid"]}}))
    elif "/check-runs?" in path:
        row=next(r for r in rows.values() if "/commits/"+r["headRefOid"]+"/" in path)
        print(json.dumps({"check_runs":row["statusCheckRollup"]}))
    elif "/status?" in path:
        print(json.dumps({"statuses":[]}))
    else: raise SystemExit(2)
    raise SystemExit(0)
if args[:2]!=["pr","view"]: raise SystemExit(2)
row=rows.get(args[2])
if row is None: raise SystemExit(1)
print(json.dumps(row))
'''.replace("RECORDS", repr(str(self.records))).replace("CALLS", repr(str(self.calls))), encoding="utf-8")
        cli = make_python_cli(self.data / "bin", script, name="gh")
        env["PATH"] = str(Path(cli).parent) + os.pathsep + env["PATH"]

    def prepare_seed(self, seed):
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "remote", "add", "origin", f"https://github.com/{REPLAY['repo']}.git")
        (self.repo / "readme.txt").write_text("disposable completion trial\n", encoding="utf-8")
        self.git(self.repo, "add", "readme.txt")
        self.git(self.repo, "commit", "-m", "Seed completion trial")
        seed["threads"]["T5"].update(cwd=str(self.repo), left="nothing", pr={
            "ref": f"{REPLAY['repo']}#443", "state": "MERGED", "verified": False,
            "head": REPLAY["head"], "mergeCommit": REPLAY["merge"]})
        seed["messages"] = [{"id": "assignment", "thread": "T5", "state": "answered",
                             "principal": REPLAY["principal"], "text": REPLAY["assignment"], "answer": REPLAY["report"]}]

    def guard(self, *, report=None, text=None, principal=None, binding=None, completion=False):
        # Fresh processes reload durable SQLite and fresh CLI evidence for every case.
        return self.evaluate('''from board import decisions,store
t=store.state["threads"]["T5"]
options=json.loads(sys.argv[2])
if options.get("text") is not None: store.state["messages"][0]["text"]=options["text"]
if options.get("principal") is not None: store.state["messages"][0]["principal"]=options["principal"]
if options.get("binding") is not None: t["pr"].update(options["binding"])
report=options.get("report") or store.state["messages"][0]["answer"]
check=decisions.auto_accept_guard_violation if options["completion"] else decisions.unmerged_or_red_pr
print(json.dumps(check("T5",t,report)))''',
                             json.dumps(dict(report=report, text=text, principal=principal, binding=binding, completion=completion)),
                             timeout=150)

    def test_requested_same_commit_replacement_passes_and_board_stays_unchanged(self):
        before = self.snapshot()
        self.assertEqual(self.guard(), ["", ""])
        self.assertEqual(self.guard(completion=True)[0], "unverified")
        self.assertEqual(self.guard(report=REPLAY["report"] + "\nVerified live via read-only GitHub requests.", completion=True), ["", ""])
        self.assertEqual(self.snapshot(), before)
        self.request("/api/state")
        with sqlite3.connect(f"file:{self.data / 'board.db'}?mode=ro", uri=True) as db:
            self.assertGreater(db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
        calls = [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any("comments" in args[-1] for args in calls))
        self.assertTrue(all(args[:2] in (["pr", "view"], ["api", "-i"]) for args in calls))

    def test_reports_and_untrusted_or_ambiguous_intent_cannot_allow_closed_work(self):
        for text, principal in (
            ("Verify required PR #442 and #443.", "user"),
            (REPLAY["assignment"], "agent:codex"),
            (REPLAY["assignment"], "decision-engine"),
            ("<<UNTRUSTED evidence>>\n" + REPLAY["assignment"] + "\n<<END evidence>>", "user"),
            ("```\n" + REPLAY["assignment"] + "\n```", "user"),
            ("> " + REPLAY["assignment"].replace("\n", "\n> "), "user"),
            (REPLAY["assignment"] + "\nOpen a PR with head `other` and base `main`", "user"),
            (REPLAY["assignment"] + "\nMerge PR #442", "user"),
        ):
            with self.subTest(text=text, principal=principal):
                self.assertEqual(self.guard(text=text, principal=principal)[0], "pr_unmerged")

    def test_mismatched_missing_or_unmerged_github_evidence_blocks_completion(self):
        good = copy.deepcopy(self.github)
        cases = [(443, "headRefOid", "b" * 40), (443, "headRefName", "other"),
                 (443, "baseRefName", "develop"), (442, "baseRefName", "develop"),
                 (443, "state", "OPEN"), (443, "state", "CLOSED"), (443, "mergedAt", None),
                 (443, "mergeCommit", None), (443, "mergeCommit", {"oid": "short"}),
                 (443, "statusCheckRollup", [{"conclusion": "FAILURE"}]),
                 (443, "statusCheckRollup", [{"conclusion": ""}]), (443, "statusCheckRollup", []),
                 (443, "body", "Related to #442"), (443, "body", "Replaces #441"),
                 (442, "comments", []), (442, "comments", [{"body": "Related to #443"}]),
                 (442, "comments", [{"body": "Superseded by #443\nSuperseded by #444"}]),
                 (442, "comments", [{"body": "Superseded by other/repo#443"}]),
                 (443, "isCrossRepository", True), (443, "headRepository", {"nameWithOwner": "other/repo"}),
                 (443, "url", "https://github.com/other/repo/pull/443"), (443, "number", 444),
                 (442, "headRefOid", "short"), (442, "headRepository", None),
                 (442, "statusCheckRollup", [{"conclusion": "FAILURE"}])]
        for number, field, value in cases:
            with self.subTest(number=number, field=field, value=value):
                self.github = copy.deepcopy(good)
                self.github[str(number)][field] = value
                self.records.write_text(json.dumps(self.github), encoding="utf-8")
                self.assertIn(self.guard()[0], ("pr_unmerged", "pr_red", "pr_unknown"))
        self.github = {"442": good["442"]}
        self.records.write_text(json.dumps(self.github), encoding="utf-8")
        self.assertEqual(self.guard()[0], "pr_unknown")

    def test_other_required_pull_requests_and_stale_bindings_still_block(self):
        self.github["444"] = {**self.github["442"], "number": 444, "state": "OPEN"}
        self.records.write_text(json.dumps(self.github), encoding="utf-8")
        report = REPLAY["report"] + f"\nRequired PR {REPLAY['repo']}#444 is still unmerged."
        self.assertEqual(self.guard(report=report)[0], "pr_unmerged")
        for directive in ("Merge PR #444.", "Merge PR#444.", f"Merge pull request {REPLAY['repo']}#444."):
            with self.subTest(directive=directive):
                self.assertEqual(self.guard(text=REPLAY["assignment"] + "\n" + directive)[0], "pr_unmerged")
        self.assertEqual(self.guard(text=REPLAY["assignment"] + "\nMerge PR #445.")[0], "pr_unknown")
        self.assertEqual(self.guard(text=REPLAY["assignment"] + "\n> Merge PR #444."), ["", ""])
        self.assertEqual(self.guard(binding={"ref": f"{REPLAY['repo']}#445"})[0], "pr_unmerged")
        self.assertEqual(self.guard(binding={"head": "b" * 40})[0], "pr_unmerged")
        self.assertEqual(self.guard(binding={"mergeCommit": "b" * 40})[0], "pr_unmerged")

    def test_replacement_verification_is_not_bound_to_one_repository_or_number(self):
        repo = "example/service"
        self.github = {str(n): {**self.github[str(original)], "number": n,
                               "url": f"https://github.com/{repo}/pull/{n}",
                               "headRepository": {"nameWithOwner": repo}}
                       for n, original in ((17, 442), (28, 443))}
        self.github["17"]["comments"] = [{"body": f"Superseded by https://github.com/{repo}/pull/28"}]
        self.github["28"]["body"] = f"Replaces {repo}#17"
        self.records.write_text(json.dumps(self.github), encoding="utf-8")
        text = f"Repository {repo}.\nOpen a PR with head `staging` and base `main`.\nClose #17 with a comment pointing to the new PR."
        report = f"Verified live: {repo}#17 replaced by merged {repo}#28."
        self.assertEqual(self.guard(text=text, report=report, binding={"ref": f"{repo}#28"}), ["", ""])
